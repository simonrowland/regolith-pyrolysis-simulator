"""Tests for literature extract store (t-508): validator + extract_merge + fidelity.

Each acceptance claim has a red-under-reversion pin. Null-hypotheses are stated
in the test docstrings where a prior defect is being locked out.

t-510 fidelity gate:
* ENFORCED_FOR_NEW sample presence (pre-policy allowlist is shrink-only)
* parameterized match of every fidelity sample against extract content
* mutation of a pinned value must go RED
"""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import importlib.util
import inspect
import itertools
import json
import math
import os
import re
import sys
import unicodedata
from collections import Counter
from decimal import Decimal, DecimalException
from pathlib import Path

import pytest
import yaml

from simulator.state_types import StateTag
from simulator.yaml_cache import load_cached_safe_yaml
from tests.helpers.corpus_paths import (
    regolith_corpus_root,
    require_fidelity_corpus_root,
)
from tests.literature_extract_test_helpers import iter_locators
from tests.helpers.regression import assert_regression_raises_assertion_without_skip

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / "tools"
EXTRACTS = REPO_ROOT / "data" / "literature" / "extracts"
FIDELITY_POLICY = EXTRACTS / "_fidelity_pre_policy_allowlist.yaml"
FIDELITY_GRADUATION_LEDGER = EXTRACTS / "_fidelity_graduation_ledger.yaml"
RETIRED_DUPLICATE_OBSERVATION_ALIASES = {
    "costa-jacobson-2015::costa_jacobson_2015_fe_olivine_kems": (
        "kems-007-costa-2015::costa_2015_fe_vaporization_coefficient_alpha_digitized"
    ),
}
RETIRED_DUPLICATE_SOURCE_IDS = {
    "fedkin-grossman-ghiorso-2006",
    "sossi-et-al-2019",
    "pound-1972-cr-langmuir-knudsen",
    "pound-1972-mccabe-cr",
    "ref-016-sio-kems-1700-2000k",
    "safarian-engh-2013-si-pure-langmuir",
}
RETIRED_DUPLICATE_RESIDUAL_KEY_ALIASES = {
    "fedkin_2006_table3_mg_hashimoto_langmuir:T=1973":
        "fedkin_2006_mg_hashimoto_langmuir_table3:T=1973",
}

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import extract_merge as em  # noqa: E402
import migrate_pilot_extracts as mig  # noqa: E402
import validate_literature_extracts as vle  # noqa: E402
from simulator.chemistry.formula_text import (  # noqa: E402
    UNICODE_MINUS_SIGNS,
    UNICODE_PLUS_SIGNS,
    is_superscripted,
)
from tools.mineru_table_draft import (  # noqa: E402
    parse_table_html,
    printed_formula as draft_printed_formula,
)
from simulator.battery import migrate as battery_migrate  # noqa: E402
from simulator.battery.waypoints import oxygen_condition  # noqa: E402
from tests.battery import factories as battery_factories  # noqa: E402


class _DuplicateRejectingLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


# Independent full-matrix literals transcribed from Table 1's page image,
# published p. 1063. Each tuple is sample number, material, then printed
# −log fO2 (atm) at 1000, 1050, 1100, 1150 and 1200 °C.
_SATO_1973_TABLE_PINS = {
    "sato73_12009_35_bulk_rock": (
        "12009,35", "bulk rock", ("15.6", "14.8", "14.0", "13.4", "12.8")
    ),
    "sato73_12009_35_olivine": (
        "12009,35", "olivine", ("15.5", "14.6", "13.9", "13.2", "12.4")
    ),
    "sato73_12009_35_groundmass": (
        "12009,35", "groundmass", ("16.0", "15.0", "14.3", "13.6", "12.8")
    ),
    "sato73_12009_35_bulk_plus_fe": (
        "12009,35", "bulk + Fe", ("16.0", "15.2", "14.4", "13.7", "13.0")
    ),
    "sato73_12022_36_bulk_plus_fe": (
        "12022,36", "bulk + Fe", ("15.7", "14.8", "14.0", "13.4", "12.7")
    ),
    "sato73_12053_89_bulk_rock": (
        "12053,89", "bulk rock", ("15.4", "14.6", "13.8", "13.0", "12.3")
    ),
    "sato73_12053_89_pyroxenes": (
        "12053,89", "pyroxenes", ("15.3", "14.4", "13.6", "12.8", "12.1")
    ),
    "sato73_12053_89_bulk_plus_fe": (
        "12053,89", "bulk + Fe", ("16.0", "15.2", "14.5", "13.8", "13.1")
    ),
    "sato73_14310_195_bulk_rock": (
        "14310,195", "bulk rock", ("15.4", "14.5", "13.8", "13.3", "11.5")
    ),
    "sato73_14310_207_bulk_rock": (
        "14310,207", "bulk rock", ("15.3", "14.5", "13.9", "13.2", "10.9")
    ),
    "sato73_14321_105_bulk_rock": (
        "14321,105", "bulk rock", ("15.6", "14.6", "13.9", "13.0", "12.3")
    ),
    "sato73_15058_81_bulk_rock": (
        "15058,81", "bulk rock", ("15.7", "14.9", "14.0", "13.3", "12.6")
    ),
    "sato73_15058_88_bulk_rock": (
        "15058,88", "bulk rock", ("15.7", "14.9", "14.0", "13.3", "12.5")
    ),
    "sato73_15595_25_bulk_rock": (
        "15595,25", "bulk rock", ("15.7", "14.9", "14.1", "13.2", "12.4")
    ),
    "sato73_15595_25_bulk_plus_fe": (
        "15595,25", "bulk + Fe", ("16.0", "15.1", "14.2", "13.4", "12.7")
    ),
}
_SATO_1973_TABLE_TEMPERATURES_C = ("1000", "1050", "1100", "1150", "1200")
_SATO_1973_SAMPLE_FORMS = {
    observation_id: (
        f"Lunar sample {sample}; bulk rock plus iron foil"
        if material == "bulk + Fe"
        else f"Lunar sample {sample}; {material}"
    )
    for observation_id, (sample, material, _logs) in _SATO_1973_TABLE_PINS.items()
}

_OHTA_SUITO_1995_TABLE_II_ATTRIBUTIONS = {
    **{
        observation_id: "Table II, reference [4] (Rein and Chipman, 1965)"
        for observation_id in (
            "ohta_suito_1995_table2_ac_alumina_activity",
            "ohta_suito_1995_table2_ca_alumina_activity",
            "ohta_suito_1995_table2_acs2_alumina_activity",
            "ohta_suito_1995_table2_acs4_alumina_activity",
            "ohta_suito_1995_table2_acs5_alumina_activity",
            "ohta_suito_1995_table2_cas5_alumina_activity",
            "ohta_suito_1995_table2_cas9_alumina_activity",
            "ohta_suito_1995_table2_cas10_alumina_activity",
            "ohta_suito_1995_table2_cas11_alumina_activity",
            "ohta_suito_1995_table2_acs2_silica_activity",
            "ohta_suito_1995_table2_acs4_silica_activity",
            "ohta_suito_1995_table2_acs5_silica_activity",
            "ohta_suito_1995_table2_cas5_silica_activity",
            "ohta_suito_1995_table2_cas8_silica_activity",
            "ohta_suito_1995_table2_cas9_silica_activity",
            "ohta_suito_1995_table2_cas10_silica_activity",
            "ohta_suito_1995_table2_cas11_silica_activity",
        )
    },
    "ohta_suito_1995_table2_cas8_alumina_activity": (
        "Table II, reference [1] (Lee and Suito, 1994)"
    ),
    "ohta_suito_1995_table2_cs_silica_activity": (
        "Table II, reference [7] (Inoue and Suito, 1992)"
    ),
}
_OHTA_SUITO_1995_TABLE_III = """i | j | e_i^j (r_i^j)
Al | Al | 0.045 (-0.001)
Al | Si | 0.056
Al | O | -6.6
Si | Al | 0.058
Si | Si | 0.11 (-0.0021)
Si | O | -0.23
Si | Mn | 0.002
O | Al | -3.9 (1.7)
O | Si | -0.131
O | O | -0.20
O | Mn | -0.021
Mn | Si | 0
Mn | O | -0.083
Mn | Mn | 0"""


def _assert_ohta_suito_1995_review_pins(extract: dict) -> None:
    rows = {
        row["observation_id"]: row
        for species in ("Al2O3", "SiO2")
        for row in extract["species"][species]["observations"]
    }
    assert set(rows) == set(_OHTA_SUITO_1995_TABLE_II_ATTRIBUTIONS)
    for observation_id, attribution in _OHTA_SUITO_1995_TABLE_II_ATTRIBUTIONS.items():
        row = rows[observation_id]
        assert "regime" not in row
        assert row["values"]["attribution"] == attribution

    procedure = next(
        row for row in extract["species"]["MnO"]["context"]
        if row["observation_id"] == "ohta_suito_1995_experimental_conditions"
    )
    assert procedure["values"]["quench_method_as_printed"] == (
        "the crucible was pulled out of the furnace and quenched rapidly in a He "
        "gas stream, followed by water quenching"
    )

    table_iii_observation_id = "ohta_suito_1995_table3_interaction_parameters"
    expected_table_iii_locator = {
        "page": 4, "published_page": 298, "pdf_page_index": 3, "table": "III"
    }
    table_iii_locators = [
        row["locator"]
        for species in extract["species"].values()
        for row in species.get("context", [])
        if row.get("locator", {}).get("table") == "III"
    ]
    table_iii_locators.extend(
        sample["locator"]
        for sample in extract["fidelity_samples"]
        if sample.get("observation_id") == table_iii_observation_id
    )
    assert table_iii_locators
    assert all(locator == expected_table_iii_locator for locator in table_iii_locators)
    table_iii = next(
        row for row in extract["species"]["MnO"]["context"]
        if row["observation_id"] == table_iii_observation_id
    )
    assert table_iii["values"]["table_transcription"] == _OHTA_SUITO_1995_TABLE_III

    table_i = next(
        row for row in extract["species"]["MnO"]["context"]
        if row["observation_id"] == "ohta_suito_1995_table1_compositions_and_equilibrium_analyses"
    )
    assert table_i["units"] == (
        "mass percent except soluble Al, insoluble Al, and O (mass ppm); "
        "dash as printed means blank/not reported"
    )


def test_ohta_suito_1995_source_pins_reject_each_review_regression() -> None:
    source = EXTRACTS / "ohta-suito-1995-mno-activity-slags.yaml"
    extract = yaml.load(source.read_text(), Loader=_DuplicateRejectingLoader)
    _assert_ohta_suito_1995_review_pins(extract)
    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT,
        source,
        index={source.stem: dict(extract["source"], source_id=source.stem)},
        aliases={},
    )
    migrator.finalize()
    assert len(migrator.result.experiments) == 11
    assert all(
        experiment.method.tag.value == "unknown"
        and experiment.method.reason == "source does not state method"
        for experiment in migrator.result.experiments.values()
    )

    mutations = (
        "quoted_method",
        "cas8_alumina_reference",
        "table_iii_indices",
        "table_iii_temperature_fidelity_locator",
        "table_i_units",
    )
    for mutation in mutations:
        extract = yaml.load(source.read_text(), Loader=_DuplicateRejectingLoader)
        context = extract["species"]["MnO"]["context"]
        if mutation == "quoted_method":
            extract["species"]["Al2O3"]["observations"][0]["regime"] = (
                "quench_equilibration"
            )
        elif mutation == "cas8_alumina_reference":
            extract["species"]["Al2O3"]["observations"][6]["values"][
                "attribution"
            ] = "Table II, reference [4] (Rein and Chipman, 1965)"
        elif mutation == "table_iii_indices":
            table = next(
                row for row in context
                if row["observation_id"] == "ohta_suito_1995_table3_interaction_parameters"
            )
            table["values"]["table_transcription"] = table[
                "values"
            ]["table_transcription"].replace("e_i^j (r_i^j)", "e_j^i")
        elif mutation == "table_iii_temperature_fidelity_locator":
            sample = next(
                sample for sample in extract["fidelity_samples"]
                if sample["observation_id"] == "ohta_suito_1995_table3_interaction_parameters"
                and sample["field"] == "temperature_K"
            )
            sample["locator"] = {
                "page": 297, "published_page": 297, "pdf_page_index": 2, "table": "III"
            }
        else:
            table = next(
                row for row in context
                if row["observation_id"] == "ohta_suito_1995_table1_compositions_and_equilibrium_analyses"
            )
            table["units"] = (
                "mass percent except metal oxygen (mass ppm); "
                "dash as printed means blank/not reported"
            )
        with pytest.raises(AssertionError):
            _assert_ohta_suito_1995_review_pins(extract)


def test_kume_2000_solid_reference_does_not_infer_unprinted_polymorph() -> None:
    from simulator.battery.enums import Phase

    source = EXTRACTS / "kume-2000-cao-activities.yaml"
    extract = yaml.load(source.read_text(), Loader=_DuplicateRejectingLoader)
    targets = [
        row
        for formula in ("CaO", "MgO")
        for row in extract["species"][formula]["observations"]
        if row.get("type") == "activity_coefficient"
        and "activity" in (row.get("values") or {})
        and row["values"].get("method_class") == "measured_reduced"
        and row["values"]["activity"] > 0
    ]
    # Includes 18 Table 4 kume_2000_table4_sample_* rows reclassified from
    # quoted_attributed to measured_reduced with a derivation.
    assert len(targets) == 144
    for row in targets:
        endmember = row["standard_state"]["state"]["value"]["endmember"]
        assert endmember["phase"] == {"tag": "value", "value": "cr"}
        assert endmember["polymorph"] == {
            "tag": "unknown",
            "reason": "polymorph_not_stated_in_paper",
        }
        assert "(s)" in row["locator"]["note"]

    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT,
        source,
        index={
            source.stem: {
                **extract["source"],
                "source_id": source.stem,
            }
        },
        aliases={},
    )
    migrator.finalize()
    assert migrator.result.validation is not None
    assert not migrator.result.validation.hard_issues
    migrated = {
        row.observation_id.rsplit("::", 1)[-1]: row
        for row in migrator.result.observations.values()
    }
    for row in targets:
        reference_state = migrated[row["observation_id"]].identity.reference_state
        assert reference_state is not None and reference_state.is_value
        endmember = reference_state.value.endmember
        assert endmember.phase.is_value
        assert endmember.phase.value is Phase.CR
        assert endmember.polymorph.is_unknown
        assert endmember.polymorph.reason == "polymorph_not_stated_in_paper"


def _assert_sato_1973_table_pins(extract: dict) -> None:
    bench = extract["benches"][0]
    assert bench["temperature_measurement"]["increments"]["state"]["value"] == (
        "About 20 °C during heating and about 40 °C during cooling, "
        "after equilibration periods of about 1 h"
    )
    context = extract["species"]["O2"]["context"][0]["values"]
    assert context["measurement_atmosphere_as_printed"] == (
        "Furnace atmosphere was N2 diluent with about 1% CO2 and variable H2, "
        "servo-controlled to keep its fO2 within about 0.1 log fO2 unit of the sample."
    )
    assert context["iron_wustite_buffer_relation_as_printed"] == (
        "log fO2 = 6.824 − 27470/T"
    )
    assert context["iron_wustite_buffer_temperature_range_as_printed"] == "850–1300 °C"
    assert context["iron_wustite_buffer_temperature_unit"] == "T in K (absolute temperature)"

    rows = {
        row["observation_id"]: row
        for row in extract["species"]["O2"]["observations"]
    }
    assert set(rows) == set(_SATO_1973_TABLE_PINS)
    for observation_id, (sample, material, printed_logs) in _SATO_1973_TABLE_PINS.items():
        row = rows[observation_id]
        assert row["values"]["sample_no_as_printed"] == sample
        assert row["values"]["material_as_printed"] == material
        points = row["values"]["points"]
        assert tuple(point["temperature_C_as_printed"] for point in points) == (
            _SATO_1973_TABLE_TEMPERATURES_C
        )
        assert tuple(point["neg_log_fO2_as_printed"] for point in points) == printed_logs
        for point, printed_log in zip(points, printed_logs, strict=True):
            temperature = point["temperature_C_as_printed"]
            expected_pa = Decimal("101325") * (Decimal(10) ** -Decimal(printed_log))
            relative_error = abs(
                Decimal(point["fugacity_Pa"]) / expected_pa - Decimal(1)
            )
            assert relative_error <= Decimal("1e-6"), (observation_id, temperature)


def test_sato_1973_independently_pins_all_table_1_cells_and_equation() -> None:
    source = EXTRACTS / "sato-hickling-mclane-1973-lunar-fo2.yaml"
    extract = yaml.load(source.read_text(), Loader=_DuplicateRejectingLoader)
    _assert_sato_1973_table_pins(extract)


def test_kems_023_table1_crown_columns_full_cell_count_and_render_pins():
    """Pin the four requested species to Table I, PDF p. 2 / published p. 176."""
    path = EXTRACTS / "kems-023-demaria-1973.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))

    cells = {}
    species_counts = Counter()
    table_rows = set()
    for species, block in doc["species"].items():
        for observation in block.get("observations", []):
            if (
                observation.get("type") != "psat_series"
                or observation.get("locator", {}).get("table") != "1"
            ):
                continue
            values = observation.get("values", {})
            for point in values.get("series", []):
                if point.get("p_atm") is None:
                    continue
                sample = point.get("run") or values.get("sample")
                key = (species, int(point["T_K"]), str(sample))
                assert key not in cells
                cells[key] = Decimal(str(point["p_atm"]))
                species_counts[species] += 1
                table_rows.add((species, int(point["T_K"])))

    assert len(cells) == 61
    assert len(table_rows) == 17
    assert species_counts == Counter(
        {"Na": 9, "Fe": 12, "Mg": 10, "SiO": 12, "Ca": 8, "TiO": 7, "Al": 3}
    )
    expected_temperatures = {
        "Mg": {1700, 1800, 1900},
        "SiO": {1800, 1900, 2000},
        "Ca": {1900, 2000},
        "Al": {2100},
    }
    actual_temperatures = {
        species: {
            temperature
            for row_species, temperature, _sample in cells
            if row_species == species
        }
        for species in expected_temperatures
    }
    assert actual_temperatures == expected_temperatures

    expected = {
        ("Mg", 1700, "10017"): Decimal("5.6e-8"),
        ("SiO", 1800, "10017"): Decimal("3.5e-6"),
        ("Ca", 1900, "10017"): Decimal("6.2e-8"),
        ("Al", 2100, "10017"): Decimal("2.3e-7"),
    }
    assert {key: cells[key] for key in expected} == expected

    expected_pin_paths = {
        (
            "species.Mg.observations[demaria_1973_mg_psat_table1_this_work]"
            ".values.series[0].p_atm"
        ): expected[("Mg", 1700, "10017")],
        (
            "species.SiO.observations[demaria_1973_sio_psat_table1_this_work]"
            ".values.series[0].p_atm"
        ): expected[("SiO", 1800, "10017")],
        (
            "species.Ca.observations[demaria_1973_ca_psat_table1_this_work]"
            ".values.series[0].p_atm"
        ): expected[("Ca", 1900, "10017")],
        (
            "species.Al.observations[demaria_1973_al_psat_table1_this_work]"
            ".values.series[0].p_atm"
        ): expected[("Al", 2100, "10017")],
    }
    pins = {sample["path"]: sample for sample in doc["fidelity_samples"]}
    for sample_path, expected_value in expected_pin_paths.items():
        sample = pins[sample_path]
        assert Decimal(str(sample["value"])) == expected_value
        assert sample["locator"]["table"] == "1"
        assert sample["locator"]["published_page"] == 176
        assert sample["locator"]["pdf_page_index"] == 2
        assert vle.check_fidelity_sample_matches(doc, sample) == []

    mutated = copy.deepcopy(doc)
    mg_pin_path = next(path for path in expected_pin_paths if "species.Mg." in path)
    mutated_pin = next(
        sample
        for sample in mutated["fidelity_samples"]
        if sample["path"] == mg_pin_path
    )
    mutated_observation = next(
        observation
        for observation in mutated["species"]["Mg"]["observations"]
        if observation["observation_id"] == "demaria_1973_mg_psat_table1_this_work"
    )
    mutated_observation["values"]["series"][0]["p_atm"] = 5.7e-08
    assert vle.check_fidelity_sample_matches(mutated, mutated_pin)


@pytest.mark.parametrize(
    "mutation",
    [
        "pressure_x10",
        "printed_log_plus_001",
        "coordinated_interior_log",
        "coordinated_interior_temperature",
        "coordinated_sample_identity",
        "eq5_coefficient",
        "eq5_range",
    ],
)
def test_sato_1973_source_pins_reject_mutations(mutation: str) -> None:
    source = EXTRACTS / "sato-hickling-mclane-1973-lunar-fo2.yaml"
    extract = yaml.load(source.read_text(), Loader=_DuplicateRejectingLoader)
    rows = extract["species"]["O2"]["observations"]
    row = rows[6]
    point = row["values"]["points"][0]
    if mutation == "pressure_x10":
        point["fugacity_Pa"] = str(Decimal(point["fugacity_Pa"]) * 10)
    elif mutation == "printed_log_plus_001":
        point["neg_log_fO2_as_printed"] = str(
            Decimal(point["neg_log_fO2_as_printed"]) + Decimal("0.01")
        )
    elif mutation == "coordinated_interior_log":
        point = rows[6]["values"]["points"][1]
        point["neg_log_fO2_as_printed"] = "14.5"
        point["log_fO2_as_signed"] = "-14.5"
        point["point_conditions"]["fO2_log"]["state"]["value"] = "-14.5"
        point["fugacity_Pa"] = str(Decimal("101325") * Decimal(10) ** Decimal("-14.5"))
    elif mutation == "coordinated_interior_temperature":
        point = rows[6]["values"]["points"][1]
        point["temperature_C_as_printed"] = "1060"
        point["temperature_K"] = "1333.15"
        point["point_conditions"]["temperature_K"]["state"]["value"] = "1333.15"
    elif mutation == "coordinated_sample_identity":
        row["values"]["sample_no_as_printed"] = "12053,98"
        experiment = next(
            item for item in extract["experiments"]
            if item["experiment_id"] == row["observation_id"]
        )
        experiment["sample"]["form"]["state"]["value"] = "Lunar sample 12053,98; pyroxenes"
    elif mutation == "eq5_coefficient":
        extract["species"]["O2"]["context"][0]["values"][
            "iron_wustite_buffer_relation_as_printed"
        ] = "log fO2 = 6.824 − 27471/T"
    else:
        extract["species"]["O2"]["context"][0]["values"][
            "iron_wustite_buffer_temperature_range_as_printed"
        ] = "850–1400 °C"
    with pytest.raises(AssertionError):
        _assert_sato_1973_table_pins(extract)


def test_sato_1973_all_75_conversions_and_migration_consistency() -> None:
    source = EXTRACTS / "sato-hickling-mclane-1973-lunar-fo2.yaml"
    extract = battery_migrate.load_yaml(source)
    rows = extract["species"]["O2"]["observations"]
    assert len(rows) == 15
    assert sum(len(row["values"]["points"]) for row in rows) == 75
    _assert_sato_1973_table_pins(extract)

    migrator = battery_factories.migrate_one_extract(REPO_ROOT, source)
    migrator.finalize()
    result = migrator.result
    observations = [
        obs for obs in result.observations.values()
        if "sato73_" in obs.observation_id
    ]
    assert len(observations) == 75
    assert len([obs for obs in observations if obs.value.kind.value == "point"]) == 75
    assert not result.validation.hard_issues
    assert len(result.experiments) == 15

    migrated = {obs.observation_id: obs for obs in observations}
    assert all(obs.uncertainty.kind.value == "printed" for obs in observations)
    assert all(
        "Basis: log10(fO2/atm)" in obs.uncertainty.verbatim
        for obs in observations
    )
    assert all(
        "Apollo 12" in obs.uncertainty.verbatim
        and "excepted from the reported within-0.2-log-unit scatter" in obs.uncertainty.verbatim
        and "anomalously high initial first-heating readings were omitted from the fitted curves"
        in obs.uncertainty.verbatim
        for obs in observations
        if any(sample in obs.observation_id for sample in ("12009", "12022", "12053"))
    )
    assert all(
        result.experiments[obs.experiment_id].method.value.value == "emf_cell"
        for obs in observations
    )
    extract_experiments = {
        item["experiment_id"]: item for item in extract["experiments"]
    }
    for observation_id, (sample_no, _material, _logs) in _SATO_1973_TABLE_PINS.items():
        method = extract_experiments[observation_id]["thermal_schedule"]["method"]
        history_state = method["state"]
        assert history_state["tag"] == "value"
        history = history_state["value"]
        locator_page = method["locator"]["published_page"]
        if sample_no.startswith(("12009", "12022", "12053")):
            assert "initial first-heating readings" in history
            assert "omitted from the visually fitted curves" in history
            assert locator_page == 1063
        elif sample_no.startswith("14310"):
            assert "Table 1 values for the two 14310 chips are from the first heating cycle" in history
            assert "irreversible, reproducible abrupt rise" in history
            assert locator_page == 1067
        elif sample_no.startswith("14321"):
            assert "irregular fO2 values" in history
            assert locator_page == 1067
        elif sample_no.startswith("15058"):
            assert "almost identical results" in history
            assert locator_page == 1063
        else:
            assert "heating and cooling results" in history
            assert "first heating cycle" not in history.casefold()
            assert locator_page == 1063
    resolved_count = 0
    for row in rows:
        observation_id = row["observation_id"]
        _sample_no, _material, expected_logs = _SATO_1973_TABLE_PINS[observation_id]
        assert row["measurement_basis_as_printed"] == (
            "measured_tabulated is the nearest existing method_class; no class distinguishes author-smoothed or curve-fitted measured values. Each Table 1 value is read from the authors' visually drawn best-fit curve through their measured points, not an individual reading (published p. 1063)."
        )
        assert row["values"]["method_class"] == "measured_tabulated"
        expected_count = 0
        for point, expected_log, expected_temperature in zip(
            row["values"]["points"],
            expected_logs,
            _SATO_1973_TABLE_TEMPERATURES_C,
            strict=True,
        ):
            assert point["neg_log_fO2_as_printed"] == expected_log
            assert point["temperature_C_as_printed"] == expected_temperature
            assert Decimal(point["temperature_K"]) == (
                Decimal(expected_temperature) + Decimal("273.15")
            )
            expected_pa = Decimal("101325") * (
                Decimal(10) ** -Decimal(point["neg_log_fO2_as_printed"])
            )
            consumed_pa = Decimal(point["fugacity_Pa"])
            relative_error = abs(consumed_pa / expected_pa - Decimal(1))
            assert relative_error <= Decimal("1e-6"), (
                row["observation_id"], point["temperature_C_as_printed"]
            )
            matches = [
                obs for observation_id, obs in migrated.items()
                if row["observation_id"] in observation_id
                and obs.point_conditions.get("temperature_K") is not None
                and obs.point_conditions["temperature_K"].state.value
                == Decimal(point["temperature_K"])
            ]
            assert len(matches) == 1, (
                row["observation_id"], point["temperature_C_as_printed"]
            )
            observation = matches[0]
            assert observation.value.point == consumed_pa
            experiment = result.experiments[observation.experiment_id]
            assert experiment.sample.form.state.value == _SATO_1973_SAMPLE_FORMS[observation_id]
            assert experiment.sample.characterization.state.value
            bench = result.benches[experiment.bench_id]
            resolved = oxygen_condition(experiment, bench, observation)
            assert resolved.selected is not None
            assert resolved.selected.value.point == Decimal(
                point["log_fO2_as_signed"]
            )
            resolved_count += 1
            expected_count += 1
        assert expected_count == 5
        sample_form = experiment.sample.form.state.value
        sample_description = experiment.sample.characterization.state.value
        assert sample_form == _SATO_1973_SAMPLE_FORMS[row["observation_id"]]
        sample_number = _SATO_1973_TABLE_PINS[row["observation_id"]][0]
        if sample_number.startswith("14310"):
            assert "“Igneous” rock" in sample_description
            assert "irreversible, reproducible abrupt rise" in experiment.thermal_schedule.method.state.value
        elif sample_number.startswith("14321"):
            assert "Microbreccia" in sample_description
        else:
            assert "Basaltic igneous rock" in sample_description
    assert resolved_count == 75


def test_norris_starting_composition_is_pinned_to_online_extended_table() -> None:
    doc = yaml.safe_load(
        (EXTRACTS / "norris-2017-earth-volatiles-nature.yaml").read_text()
    )
    assert doc["source"]["url"] == "https://pmc.ncbi.nlm.nih.gov/articles/PMC6485635/"
    expected = {
        "SiO2": "50.66",
        "TiO2": "0.96",
        "Al2O3": "15.11",
        "FeO": "9.69",
        "MnO": "0.20",
        "MgO": "8.90",
        "CaO": "12.28",
        "Na2O": "1.96",
        "K2O": "0.07",
    }
    for experiment in doc["experiments"]:
        composition = experiment["sample"]["printed_composition"]
        assert composition["state"] == {"tag": "value", "value": expected}
        assert composition["locator"]["table"] == "Extended Data Table 1"
        assert composition["locator"].get("pdf_page_index") is None
        assert "PMC6485635 online" in composition["locator"]["note"]


def test_okazaki_container_helium_ratio_uncertainty_is_pinned() -> None:
    doc = yaml.safe_load(
        (EXTRACTS / "okazaki-2022-ryugu-gas-treasure-box.yaml").read_text()
    )
    observation = next(
        item
        for item in doc["species"]["He"]["observations"]
        if item["observation_id"] == "okazaki_2022_container_helium_isotope_ratio"
    )

    # Source article p. 3, Fig. 2A (also cited to Table S1) prints ±0.010 × 10−4.
    printed_uncertainty = "+/- 0.010 x 10^-4 (1 sigma)"
    assert observation["uncertainty"]["ratio_3He_4He"] == printed_uncertainty
    assert "(1 sigma)" in printed_uncertainty


def test_banya_watanabe_1977_row_conditions_and_feto_reference_migrate() -> None:
    from simulator.battery.enums import Quantity
    from simulator.battery.migrate import wt_pct_to_mole_fraction

    path = EXTRACTS / "banya-watanabe-1977-feto-p2o5-solid-iron.yaml"
    source = yaml.safe_load(path.read_text(encoding="utf-8"))
    source_table4 = next(
        row
        for row in source["species"]["Fe_tO"]["observations"]
        if row["observation_id"].endswith("xp2o5_0_00")
    )
    assert source_table4["values"]["X_P2O5_as_printed"] == 0.00
    assert (
        source_table4["point_conditions"]["X_P2O5_as_printed"]["state"]["value"]["point"]
        == "0.00"
    )

    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT, path, index={}, aliases={}
    )
    migrator.finalize()
    result = migrator.result

    assert len(result.observations) == 87
    assert not result.validation.hard_issues
    table3 = [
        row
        for row in result.observations.values()
        if "banya77_t3_run_" in row.observation_id
    ]
    table4 = [
        row
        for row in result.observations.values()
        if "banya77_t4_xp2o5_" in row.observation_id
    ]
    assert len(table3) == 75
    assert len(table4) == 12
    assert all(
        row.point_conditions["temperature_K"].state.is_value for row in table3 + table4
    )
    # Green kept this presence check. The loop adds the typed datum_state checks.
    assert all(
        row.point_conditions["composition"].state.is_value for row in table3
    )
    source_table3 = {
        row["observation_id"]: row
        for row in source["species"]["FeO"]["observations"]
        if "banya77_t3_run_" in row.get("observation_id", "")
    }
    for row in table3:
        printed = row.point_conditions["printed_composition"]
        assert printed.state.is_value
        source_id = row.observation_id.rsplit("::", 1)[-1]
        source_row = source_table3[source_id]
        source_values = source_row["values"]["composition_wt_pct"]
        assert dict(printed.state.value) == {
            oxide: format(Decimal(str(value)).normalize(), "f")
            for oxide, value in source_values.items()
        }
        # Table 3 declares datum_state (published p.1813): the measured slag
        # composition at the datum, on the point and not the starting charge.
        # Green already expected a point composition here. This test restores
        # that expectation after 76e0f428e and adds the role, proxy, conversion
        # and no-initial checks.
        assert source_row["values"]["composition_role"]["value"] == "datum_state"
        composition = row.point_conditions["composition"]
        assert composition.state.is_value
        assert composition.state.value.proxy_flag is None
        assert composition.state.value.components == wt_pct_to_mole_fraction(
            {oxide: Decimal(str(value)) for oxide, value in source_values.items()}
        ).components
        assert (
            result.experiments[row.experiment_id].sample.initial_composition is None
        )

    first_activity = next(
        row for row in table4 if row.observation_id.endswith("xp2o5_0_00")
    )
    assert first_activity.identity.quantity.value == Quantity.ACTIVITY
    assert first_activity.identity.species.formula == "Fe_tO"
    reference = first_activity.identity.reference_state
    assert reference is not None and reference.is_value
    assert reference.value.convention.value == "raoultian_pure_endmember"
    assert reference.value.endmember.formula == "Fe_tO"
    assert first_activity.evidence.class_.value.value == "model_derived"


def test_norris_split_runs_retain_shared_sample_and_quench_facts() -> None:
    doc = yaml.safe_load(
        (EXTRACTS / "norris-2017-earth-volatiles-nature.yaml").read_text()
    )
    experiments = doc["experiments"]
    baseline = experiments[0]
    for experiment in experiments[1:]:
        for field in ("mass_kg", "form", "pretreatment"):
            assert experiment["sample"][field] == baseline["sample"][field]
        assert (
            experiment["thermal_schedule"]["cooling_or_quench"]
            == baseline["thermal_schedule"]["cooling_or_quench"]
        )


def test_sato_1976_migrates_all_numeric_table_cells() -> None:
    """Every printed numeric cell in the three tables becomes a numeric observation."""
    source = EXTRACTS / "sato-1976-lunar-fo2-apollo-17.yaml"
    extract = yaml.safe_load(source.read_text())
    table1 = extract["species"]["O2"]["observations"]
    assert len(table1) == 11
    assert all("condition_as_published" in row["values"] for row in table1)

    migrator = battery_factories.migrate_one_extract(REPO_ROOT, source)
    migrator.finalize()
    observations = list(migrator.result.observations.values())
    counts = {}
    for table in ("table1", "table2", "table3"):
        table_observations = [obs for obs in observations if table in obs.observation_id]
        counts[table] = sum(obs.value.kind.value == "point" for obs in table_observations)
    assert counts == {"table1": 55, "table2": 25, "table3": 29}
    assert sum(counts.values()) == 109
    assert len([obs for obs in observations if "table3" in obs.observation_id]) == 35
    activity_rows = (
        extract["species"]["FeO"]["observations"]
        + extract["species"]["Fe"]["observations"]
    )
    assert len(activity_rows) == 10
    assert all("phase" not in row for row in activity_rows)
    activity_observations = [
        obs
        for obs in observations
        if "table2" in obs.observation_id or "table3" in obs.observation_id
    ]
    assert all(
        obs.identity.species.phase.is_unknown
        and obs.identity.species.phase.reason == "source does not state phase"
        for obs in activity_observations
    )
    table2_70017 = next(
        row for row in extract["species"]["FeO"]["observations"]
        if row["observation_id"] == "sato_1976_table2_70017"
    )
    assert "subsolidus" in table2_70017["phase_context_as_published"]
    assert "phase_context_locator" in table2_70017

    natural = next(
        obs for obs in observations if "table1_70017_31::T=1273.15" in obs.observation_id
    )
    added_fe = next(
        obs for obs in observations if "table1_added_fe_70017_31::T=1273.15" in obs.observation_id
    )
    assert natural.identity.temperature_K == added_fe.identity.temperature_K
    assert "row=70017,31" in natural.locator.note
    assert "row=70017,31" in added_fe.locator.note
    assert natural.experiment_id != added_fe.experiment_id
    assert migrator.result.experiments[natural.experiment_id].method.value.value == "emf_cell"
    assert migrator.result.experiments[added_fe.experiment_id].method.value.value == "emf_cell"

    from decimal import Decimal

    from simulator.battery.waypoints import oxygen_condition
    from tests.battery.test_waypoints import _bench

    source_cells = {}
    bench = _bench()
    for row in table1:
        condition = "added_Fe" if "added_fe" in row["observation_id"] else "natural"
        printed_key = (
            "minus_log_fO2_atm_with_added_Fe"
            if condition == "added_Fe"
            else "minus_log_fO2_atm"
        )
        sample = row["values"]["sample_number_as_printed"]
        for point in row["values"]["series"]:
            printed_minus_log = Decimal(point[printed_key])
            expected_log = -printed_minus_log
            assert point["log_fO2"] == {
                "value": str(expected_log),
                "units": "log10(atm)",
            }
            key = (
                sample,
                Decimal(str(point["T_C"])) + Decimal("273.15"),
                condition,
            )
            assert key not in source_cells
            source_cells[key] = (row, point, expected_log)

    assert len(source_cells) == 55
    for key, (row, point, expected_log) in source_cells.items():
        sample, temperature, condition = key
        fugacity_pa = Decimal(point["fugacity_Pa"])
        expected_pa = Decimal("101325") * (Decimal(10) ** expected_log)
        relative_error = abs(fugacity_pa / expected_pa - Decimal(1))
        assert relative_error <= Decimal("1e-6"), (sample, temperature, condition)
        matches = [
            obs
            for obs in observations
            if row["observation_id"] in obs.observation_id
            and obs.identity.temperature_K.value == temperature
        ]
        assert len(matches) == 1, (sample, temperature, condition)
        observation = matches[0]
        assert observation.experiment_id.endswith(f"::{row['experiment']}")
        assert f"row={sample}" in observation.locator.note
        experiment = migrator.result.experiments[observation.experiment_id]
        assert experiment.sample.form is not None
        assert experiment.sample.form.state.value == "bulk rock"
        phase = observation.identity.species.phase
        assert phase.is_unknown
        assert phase.reason == "source does not state phase"
        assert observation.value.point == fugacity_pa
        located_log = observation.point_conditions["fO2_log"]
        assert located_log.state.value == expected_log
        route = oxygen_condition(
            experiment, bench, observation
        )
        assert route.selected is not None
        assert route.selected.route == "observation_fO2_log"
        assert route.selected.value.point == expected_log


def test_van_limpt_k2o_series_uses_section_and_figure_provenance() -> None:
    doc = yaml.safe_load((EXTRACTS / "kems-046-van-limpt-2007.yaml").read_text())
    observation = next(
        item
        for item in doc["species"]["K"]["observations"]
        if item["observation_id"]
        == "van_limpt_2007_table42_potassium_bearing_glasses"
    )
    assert observation["locator"]["section"] == "4.4.2"
    assert observation["locator"]["figure"] == "4.15"
    assert "table" not in observation["locator"]
    assert observation["values"]["K2O_mass_pct_range"] == [4.8, 7.8]
    assert observation["values"]["source_locators"] == {
        "4.8": {"page": 172, "section": "4.4.2", "figure": "4.15"},
        "7.8": {"page": 172, "section": "4.4.2", "figure": "4.15"},
    }


def test_van_limpt_fig46_keeps_measured_markers_separate_from_model() -> None:
    doc = yaml.safe_load((EXTRACTS / "kems-046-van-limpt-2007.yaml").read_text())
    observations = {
        item["observation_id"]: item
        for item in doc["species"]["Na"]["observations"]
    }
    measured = observations["van_limpt_2007_fig46_elemental_sodium_measured"]
    model = observations["van_limpt_2007_fig46_elemental_sodium_model_output"]
    assert [
        row["p_Na_Pa_approx"]
        for row in measured["values"]["rows"]
        if row["temperature_C"] == 1462
    ] == [2.2, 3.0, 3.5]
    assert model["values"]["rows"] == [
        {"temperature_C": 1462, "p_Na_Pa_approx": 2.6}
    ]
    assert model["values"]["measurement_status"] == "model_output_not_measurement"
    assert model["admission_status"] == "rejected_model_output_not_measurement"


def test_plante_split_registry_foreign_keys_resolve() -> None:
    """One loaded charge keeps its eight analysis series under one experiment."""

    doc = yaml.safe_load((EXTRACTS / "kems-042-plante-1979.yaml").read_text())
    bench_ids = {bench["id"] for bench in doc["benches"]}
    kems_bench = next(bench for bench in doc["benches"] if bench["id"] == "kems-system")
    experiments = {item["experiment_id"]: item for item in doc["experiments"]}

    assert kems_bench["cell_material_and_liner"]["state"] == {
        "tag": "value",
        "value": "Platinum effusion cell",
    }
    assert kems_bench["cell_material_and_liner"]["locator"] == {
        "page": 268,
        "section": "2. Description of Mass Spectrometric System",
    }
    assert set(experiments) == {"k2o-sio2-effusion-series"}
    assert all(item["bench_id"] in bench_ids for item in experiments.values())

    rows = [
        row
        for block in doc["species"].values()
        for section in ("observations", "context")
        for row in block.get(section, [])
        if "experiment" in row
    ]
    experiment_refs = Counter(row["experiment"] for row in rows)
    assert experiment_refs == Counter({"k2o-sio2-effusion-series": 383})

    series_refs = Counter(
        f"k2o-sio2-s{row['values']['series']}"
        for row in rows
        if row.get("values", {}).get("series") is not None
    )
    assert series_refs == Counter(
        {
            "k2o-sio2-s1104": 56,
            "k2o-sio2-s1110": 76,
            "k2o-sio2-s1115": 52,
            "k2o-sio2-s1122": 36,
            "k2o-sio2-s1123": 60,
            "k2o-sio2-s1126": 38,
            "k2o-sio2-s1129": 28,
            "k2o-sio2-s1214": 37,
        }
    )


@pytest.mark.parametrize(
    ("extract", "bench_id", "expected_material", "expected_codes", "expected_class"),
    (
        (
            "kems-020-hastie-1981-nbsir.yaml",
            "hastie-1981-kms",
            "platinum KMS cell",
            ("Pt",),
            "inert",
        ),
        ("kems-023-demaria-1973.yaml", "demaria-1973-kems", None, None, "unknown"),
        (
            "kems-025-markova-1983.yaml",
            "markova-1983-kems",
            "Tungsten (W) cell",
            None,
            "unknown",
        ),
        ("kems-026-markova-1984.yaml", "markova-1984-kems", None, None, "unknown"),
        ("kems-028-yakovlev-1984.yaml", "yakovlev-1984-kems", None, None, "unknown"),
        ("kems-051-allibert-1981.yaml", "allibert-1981-kems", "molybdenum", ("Mo",), "reactive"),
        ("kems-114-nichols-1995.yaml", "nichols-1995-kems", None, None, "unknown"),
        ("kems-201-ichise-1986.yaml", "ichise-1986-kems", None, None, "unknown"),
        (
            "bencze-yazhenskikh-2016.yaml",
            "bencze-2016-supplement-kems",
            "iridium cell with graphite-coated lid; later graphite disc",
            ("Ir", "C_graphite"),
            "reactive",
        ),
        (
            "metsoc-2019-6005.yaml",
            "shornikov-yakovlev-2019-kems",
            "Knudsen molybdenum effusion cell",
            ("Mo",),
            "reactive",
        ),
        (
            "kems-021-plante-1992-feo.yaml",
            "tungsten-iridium-kems",
            "tungsten cell with iridium inner cup",
            ("W", "Ir"),
            "reactive",
        ),
        (
            "kems-027-plante-hastie-1983.yaml",
            "kms",
            "Welded platinum cell; 0.025 cm Pt sheet",
            ("Pt",),
            "inert",
        ),
        (
            "kems-029-yakovlev-shornikov-2011.yaml",
            "yakovlev-ms1301-kems",
            "Tungsten effusion cell with rhenium boat",
            ("W", "Re"),
            "reactive",
        ),
        (
            "kems-031-halwax-2024.yaml",
            "julich-ir-kems",
            "Iridium Knudsen cell in a molybdenum container with tantalum radiation shields",
            ("Ir", "Mo", "Ta"),
            "reactive",
        ),
        ("kems-042-plante-1979.yaml", "kems-system", "Platinum effusion cell", ("Pt",), "inert"),
        ("kems-053-stolyarova-1991.yaml", "stolyarova-kems", "tungsten", ("W",), "reactive"),
        (
            "kems-057-kambayashi-1985.yaml",
            "rm6e",
            "High-purity alumina SSA-S cell; tantalum susceptor",
            ("Al2O3", "Ta"),
            "reactive",
        ),
        (
            "kems-058-ohara-1987.yaml",
            "ohara-kems",
            "Alumina Knudsen cell with electrolytic-iron inner crucible",
            ("Al2O3", "Fe"),
            "not_inert",
        ),
        (
            "kems-066-ichise-1977.yaml",
            "rm6k",
            "Alumina Knudsen cell; tantalum cell holder",
            ("Al2O3", "Ta"),
            "reactive",
        ),
        (
            "kems-067-yamada-1980.yaml",
            "rm6k",
            "homemade thoria (ThO2) Knudsen cell",
            ("ThO2",),
            "not_inert",
        ),
        (
            "kems-069-furukawa-1976.yaml",
            "thoria-kems",
            "Laboratory-made thoria Knudsen cell",
            ("ThO2",),
            "not_inert",
        ),
        (
            "kems-087-yamada-kato-1980.yaml",
            "yamada-kato-rm6k",
            "High-purity alumina Knudsen cell with tantalum susceptor and radiation shields",
            ("Al2O3", "Ta"),
            "reactive",
        ),
        (
            "kems-088-ichise-1975.yaml",
            "ichise-rm6k",
            "Alumina Knudsen cell and tantalum cell holder",
            ("Al2O3", "Ta"),
            "reactive",
        ),
        ("kems-095-ueda-1986.yaml", "ueda-kems", "Y2O3", ("Y2O3",), "not_inert"),
        (
            "kems-105-yamada-1983.yaml",
            "yamada-kato-rm6k",
            "Beryllia Knudsen cells for Fe-P-Al and Fe-P-Ti; alumina "
            "Knudsen cells for other Fe-P-i systems",
            ("BeO", "Al2O3"),
            "not_inert",
        ),
        (
            "kems-111-ichise-1982.yaml",
            "rm6k",
            "Sintered alumina crucible",
            ("Al2O3",),
            "not_inert",
        ),
        (
            "kems-112-ichise-1989.yaml",
            "ichise-kems",
            "sintered alumina crucible and tantalum holder",
            ("Al2O3", "Ta"),
            "reactive",
        ),
        (
            "kems-116-nunoue-1987.yaml",
            "rm6e",
            "High-purity alumina SSA-S Knudsen cell",
            ("Al2O3",),
            "not_inert",
        ),
        (
            "kems-118-yamamoto-1983.yaml",
            "rm-6e",
            "High-purity alumina SSA-S Knudsen-cell crucible",
            ("Al2O3",),
            "not_inert",
        ),
        (
            "kems-119-furukawa-1975.yaml",
            "rm6k",
            "High-purity alumina SSA-S; tantalum susceptor",
            ("Al2O3", "Ta"),
            "reactive",
        ),
        ("kems-120-ueshima-1984.yaml", "rm6k", "Alumina Knudsen cell", ("Al2O3",), "not_inert"),
        (
            "kems-137-bischof-2023.yaml",
            "finnigan-mat-271-ir",
            "Iridium Knudsen cell in tungsten housing with three nested tantalum heat shields",
            ("Ir", "W", "Ta"),
            "reactive",
        ),
        (
            "kems-138-bischof-2023.yaml",
            "finnigan-mat-271-ir",
            "Iridium Knudsen cell in tungsten container with three tantalum heat shields",
            ("Ir", "W", "Ta"),
            "reactive",
        ),
        (
            "kems-169-nakazawa-1976.yaml",
            "nag-530",
            "Molybdenum lid, container, and orifice plate; alumina inner crucible",
            ("Mo", "Al2O3"),
            "reactive",
        ),
        (
            "kems-184-behrens-1979.yaml",
            "elfs-quadrupole",
            "graphite",
            ("C_graphite",),
            "reactive",
        ),
        ("kems-188-nanjo-1976.yaml", "nanjo-kems", "Quartz Knudsen cell", ("SiO2",), "not_inert"),
        (
            "kems-ms2000-044.yaml",
            "alkali-silicate-kems",
            "Nb, Ta, Mo, or Ni cell material; aluminium powder sometimes mixed with test substance",
            ("Nb", "Ta", "Mo", "Ni"),
            "reactive",
        ),
        (
            "ueshima-1982-fe-mo-thermal.yaml",
            "ueshima-rm6k",
            "Gas-tight high-purity Al2O3 crucible (Nippon Kagaku Togyo SSA-S) in a Ta container",
            ("Al2O3", "Ta"),
            "reactive",
        ),
    ),
)
def test_kems_cell_material_state_survives_migration(
    tmp_path: Path,
    extract: str,
    bench_id: str,
    expected_material: str | None,
    expected_codes: tuple[str, ...] | None,
    expected_class: str,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract
    from simulator.battery.migrate import bench_from_plain, to_plain
    from simulator.battery.score import _cell_material_class

    result = _migrate_real_extract(tmp_path, extract)
    bench = next(
        bench for bench in result.benches.values()
        if bench.id.endswith(f"::bench::{bench_id}")
    )
    cell = bench.cell_material_and_liner
    assert cell is not None and cell.locator is not None
    if expected_material is None:
        assert cell.state.is_unknown
        assert cell.state.reason == "not_published"
    else:
        assert cell.state.is_value
        assert cell.state.value == expected_material

    if expected_codes is None:
        assert bench.cell_materials is None
    else:
        assert bench.cell_materials is not None
        assert tuple(item.state.value.value for item in bench.cell_materials) == expected_codes
        assert all(item.locator == cell.locator for item in bench.cell_materials)
    assert bench_from_plain(to_plain(bench)) == bench
    assert _cell_material_class(bench.cell_materials) == expected_class
    if extract == "kems-025-markova-1983.yaml":
        experiment = next(
            experiment
            for experiment in result.experiments.values()
            if experiment.experiment_id.endswith("::kems-025-markova-1983")
        )
        assert experiment.apparatus is not None
        located_material = experiment.apparatus.cell_material_and_liner
        assert located_material is not None
        assert located_material.locator is not None
        assert located_material.locator.published_page == 869


def test_plante_cell_materials_round_trip_through_work_store(tmp_path: Path) -> None:
    from tests.battery.test_migrate import _migrate_real_extract
    from simulator.battery.migrate import load_migrated_benches, write_outputs

    root = tmp_path / "tree"
    result = _migrate_real_extract(tmp_path, "kems-042-plante-1979.yaml")
    source_bench = next(
        bench
        for bench in result.benches.values()
        if bench.id.endswith("::bench::kems-system")
    )
    assert source_bench.cell_materials is not None
    assert [item.state.value.value for item in source_bench.cell_materials] == ["Pt"]
    assert all(item.locator is not None for item in source_bench.cell_materials)

    write_outputs(result, root)
    stored_bench = load_migrated_benches(root)[source_bench.id]

    assert stored_bench.cell_materials == source_bench.cell_materials
    assert [item.locator for item in stored_bench.cell_materials or ()] == [
        item.locator for item in source_bench.cell_materials
    ]


def test_tsukihashi_split_temperature_locators_use_figure7() -> None:
    doc = yaml.safe_load((EXTRACTS / "ts1985.yaml").read_text())
    experiments = [
        item
        for item in doc["experiments"]
        if item["experiment_id"].startswith("na2o-sio2-xna2o-")
    ]
    assert len(experiments) == 12
    for experiment in experiments:
        locator = experiment["conditions"]["temperature_K"]["locator"]
        assert locator["figure"] == "7"
        assert "table" not in locator
        assert locator["note"].startswith("Figure 7 isotherm at ")
        assert (locator["published_page"], locator["pdf_page_index"]) == (820, 5)


def test_tsukihashi_locator_pages_follow_the_cited_evidence() -> None:
    doc = yaml.safe_load((EXTRACTS / "ts1985.yaml").read_text())
    observations = {
        row["observation_id"]: row
        for species in doc["species"].values()
        for row in species.get("observations", [])
    }

    synopsis = observations["ts1985_na2o_prose_1200C_range"]["locator"]
    assert (synopsis["page"], synopsis["published_page"], synopsis["pdf_page_index"]) == (
        1, 815, 0
    )
    assert synopsis["paragraph"] == "English Synopsis"

    table1 = observations["ts1985_gamma_Na_in_Pb_table1"]["locator"]
    assert (table1["page"], table1["published_page"], table1["pdf_page_index"]) == (
        3, 817, 2
    )
    assert table1["table"] == "1"

    experiments = [
        item for item in doc["experiments"]
        if item["experiment_id"].startswith("na2o-sio2-xna2o-")
    ]
    assert len(experiments) == 12
    for experiment in experiments:
        method_locators = (
            experiment["thermal_schedule"]["total_duration_s"]["locator"],
            experiment["sample"]["mass_kg"]["locator"],
            experiment["sample"]["form"]["locator"],
        )
        for locator in method_locators:
            assert (locator["published_page"], locator["pdf_page_index"]) == (818, 3)
            assert locator["section"] == "4.1 Experimental method"


def test_run_split_observations_keep_source_species_bucket() -> None:
    split_extracts = (
        "kems-200-ueshima-1983.yaml",
        "wimpenny-2019-zn-isotope-evaporation-extreme-t.yaml",
        "sossi-2020-cu-zn-isotope-evap-formalism.yaml",
        "mendybaev-2017-fun-cai-lab-evaporation.yaml",
        "ntrs-19650014783.yaml",
        "kems-015-hashimoto-1983.yaml",
        "kems-012-sossi-2019.yaml",
    )
    removed_sources = {
        "wimpenny_2019_table1_experimental_zn_rows": "Zn",
        "sossi_2020_cu_table1_measured_runs": "Cu",
        "sossi_2020_zn_table1_measured_runs": "Zn",
        "mendybaev_2017_func_table1_mass_loss": "FUNC",
        "bowles_rosenblum_1965_na_table1_static_capsule": "Na",
    }
    checked = 0
    for filename in split_extracts:
        doc = yaml.safe_load((EXTRACTS / filename).read_text())
        species_by_id = {
            observation["observation_id"]: species
            for species, block in doc["species"].items()
            for observation in (
                (block.get("observations") or []) + (block.get("context") or [])
            )
            if observation.get("observation_id")
        }
        for observation_id, species in species_by_id.items():
            delimiter = "__run_" if "__run_" in observation_id else "::"
            if delimiter not in observation_id:
                continue
            source_id = observation_id.split(delimiter, 1)[0]
            expected = species_by_id.get(source_id, removed_sources.get(source_id))
            assert expected is not None, (filename, observation_id, source_id)
            assert species == expected, (filename, observation_id, species, expected)
            checked += 1
    assert checked == 389


def test_sossi_split_compositions_point_to_table1_page() -> None:
    doc = yaml.safe_load((EXTRACTS / "kems-012-sossi-2019.yaml").read_text())
    assert len(doc["experiments"]) == 43
    for experiment in doc["experiments"]:
        locator = experiment["sample"]["printed_composition"]["locator"]
        assert locator["table"] == "1"
        assert locator["pdf_page_index"] == 52


def test_split_aggregate_locator_notes_preserve_commas() -> None:
    cases = {
        "kems-035-sauerborn-2005.yaml": (
            "jsc1-solar-series",
            "JSC-1 MS1/MS2/MS4/MS5 series; table preserves run-specific mass, "
            "peak temperature, and high-temperature duration",
        ),
        "kems-137-bischof-2023.yaml": (
            "an-di-series",
            "Runs 1_low, 2_low, and 3_high; a measurement series, not one physical charge",
        ),
    }
    for filename, (experiment_id, expected_note) in cases.items():
        doc = yaml.safe_load((EXTRACTS / filename).read_text())
        experiment = next(
            item for item in doc["experiments"]
            if item["experiment_id"] == experiment_id
        )
        assert experiment["locator"] == {
            "page": experiment["locator"]["page"],
            "table": experiment["locator"]["table"],
            "note": expected_note,
        }

# Frozen closed-set hash at t-510 policy adoption (sorted source_ids joined by \n).
# Null-hypothesis: an extract can be ADDED to the allowlist later → closed set
# grows → this hash drifts and the shrink-only test goes RED.
CLOSED_SET_SHA256 = (
    "7784107b6656e0ab1c1e2ef9c33fe95a6108b6585a91e4e8ca1b5021960c8e9b"
)
# Canonical append-only graduation history hash (sorted ids joined by \n).
# Updating this pin is an explicit review event; removing a prior tombstone
# must never be bundled into a policy rewrite.
GRADUATION_LEDGER_SHA256 = (
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _minimal_extract(**overrides):
    doc = {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {"citation": "Fixture et al. (2026), Test Journal 1:1"},
        "extraction": {
            "method": "unit_test",
            "date": "2026-08-01",
            "worker": "pytest",
        },
        "review_status": "draft",
        "fidelity_samples": [
            {
                "path": "species.Fe.observations[fe_alpha_1].values.alpha",
                "value": 0.24,
                "note": "fixture fidelity sample",
                "locator": {"page": 2, "table": "1"},
            }
        ],
        "species": {
            "Fe": {
                "observations": [
                    {
                        "observation_id": "fe_alpha_1",
                        "type": "alpha",
                        "locator": {"table": "1", "page": 2},
                        "T_range_K": [1700.0, 1800.0],
                        "phase": "silicate_melt",
                        "regime": "langmuir_free_evaporation",
                        "units": "dimensionless",
                        "uncertainty": {"note": "fixture ±10% band", "relative": 0.1},
                        "values": {"alpha": 0.24},
                    }
                ]
            }
        },
    }
    doc.update(overrides)
    return doc


@pytest.fixture
def tmp_extracts(tmp_path: Path):
    d = tmp_path / "extracts"
    d.mkdir()
    (d / "_source_priority.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_extract_source_priority.v1",
                "source_priority": {
                    # Non-lexical order: other-source must win over fixture-source
                    # so a pure lexical sort would pick the wrong winner.
                    "alpha": ["other-source", "fixture-source"],
                    "psat_series": ["fixture-source", "other-source"],
                    # 2026-08-05 carrier merge 1a1ab47 removed the non-schema
                    # partial_pressure_series family; custom-priority coverage
                    # must use the same closed family set as production data.
                    "gibbs_table": ["fixture-source", "other-source"],
                    "activity_coefficient": ["fixture-source"],
                    "rate_series": ["fixture-source"],
                    "transition_point": ["fixture-source", "other-source"],
                    # d-032 (2026-09-21): physics types admitted from the
                    # invented-type cleanup; fixture tracks the closed set.
                    "partial_pressure": ["fixture-source"],
                    "mass_loss": ["fixture-source"],
                    "heat_capacity_and_heat_content_series": ["fixture-source"],
                    "interaction_parameter": ["fixture-source"],
                    "concentration_series": ["fixture-source"],
                    "volatility_series": ["fixture-source"],
                    "phase_transition": ["fixture-source"],
                    "gas_speciation": ["fixture-source"],
                    "sulfur_solubility_and_sulfate_capacity_series": ["fixture-source"],
                    "chloride_capacity": ["fixture-source"],
                    "composition_series": ["fixture-source"],
                    "equilibrium_phase_composition": ["fixture-source"],
                    "distribution_ratio": ["fixture-source"],
                },
            }
        ),
        encoding="utf-8",
    )
    return d


def _write_extract(directory: Path, doc: dict) -> Path:
    path = directory / f"{doc['source_id']}.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _write_companion_table(
    tmp_path: Path,
    *,
    filename: str = "fixture-source-table-s1.yaml",
    parent_exists: bool = True,
    parent_links: bool = True,
) -> Path:
    directory = tmp_path / "data" / "literature" / "extracts"
    directory.mkdir(parents=True, exist_ok=True)
    table_path = directory / filename
    table_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_extract_table.v1",
                "source_id": "fixture-source",
                "rows": [{"value": 1}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    if parent_exists:
        parent_doc = _minimal_extract()
        if parent_links:
            parent_doc["species"]["Fe"]["observations"][0]["values"][
                "table_transcription"
            ] = table_path.relative_to(tmp_path).as_posix()
        (directory / "fixture-source.yaml").write_text(
            yaml.safe_dump(parent_doc, sort_keys=False), encoding="utf-8"
        )
    return table_path


# ---------------------------------------------------------------------------
# Validator unit tests
# ---------------------------------------------------------------------------


def test_minimal_extract_valid():
    errs = vle.validate_extract_document(
        _minimal_extract(), expected_source_id="fixture-source"
    )
    assert errs == []


def test_itoh_yokokawa_1984_absolute_activity_render_pins_and_migrates(
    tmp_path: Path,
) -> None:
    """Eq. (5)'s printed log activity is reduced to linear activity."""
    from tests.battery.test_migrate import _migrate_real_extract
    from simulator.battery.migrate import to_plain

    name = "itoh-yokokawa-1984-sodium-activity-nas.yaml"
    source = EXTRACTS / name
    doc = yaml.safe_load(source.read_text(encoding="utf-8"))
    observations = doc["species"]["Na2O"]["observations"]
    assert len(observations) == 2
    row = next(
        item
        for item in observations
        if item["observation_id"] == "itoh_yokokawa_1984_eq5_absolute_activity"
    )
    printed_log = next(
        item
        for item in observations
        if item["observation_id"] == "itoh_yokokawa_1984_eq5_printed_log_input"
    )
    assert row["values"]["log10_activity_as_published"] == "-9.0"
    assert row["values"]["value_as_printed"] == "-9.0"
    assert row["values"]["activity"] == "1e-9"
    assert row["locator"]["page"] == 4
    assert row["locator"]["published_page"] == 882
    assert row["locator"]["equation"] == "5"
    assert row["values"]["method_class"] == "measured_reduced"
    assert row["values"]["evidence_class"] == "measured_reduced"
    assert row["derivation"]["relation"] == "a(Na2O) = 10^(log10 a(Na2O))"
    assert row["derived_from"] == ["itoh_yokokawa_1984_eq5_printed_log_input"]
    assert printed_log["values"]["admission_status"] == "typed_refusal"
    assert printed_log["values"]["value_as_printed"] == "-9.0"
    assert printed_log["locator"]["page"] == 4
    assert printed_log["locator"]["published_page"] == 882
    assert printed_log["locator"]["equation"] == "5"
    assert row["uncertainty"]["value"] == "1.1512925465e-10"
    assert row["values"]["T_K"] == "1300"
    assert row["values"]["point_conditions"]["temperature_K"]["locator"][
        "page"
    ] == 4
    assert row["values"]["point_conditions"]["composition"]["state"]["value"][
        "components"
    ] == [["Na2O", "0.33"], ["SiO2", "0.67"]]
    assert row["values"]["point_conditions"]["composition"]["locator"]["page"] == 3
    assert row["standard_state"]["state"]["value"]["endmember"]["formula"] == "Na2O"
    assert row["standard_state"]["state"]["value"]["endmember"]["phase"]["value"] == "cr"
    assert row["regime"] == "emf_cell"
    assert doc["experiments"][0]["method"] == "emf_cell"
    assert doc["experiments"][0]["method_as_printed"]
    assert row["values"]["admission_status"] == "admitted"
    assert row["values"]["point_conditions"]["total_pressure_Pa"]["state"]["tag"] == "unknown"
    assert row["values"]["point_conditions"]["fO2_log"]["state"]["tag"] == "unknown"
    assert row["values"]["point_conditions"]["total_pressure_Pa"]["locator"] == {
        "page": 1,
        "published_page": 879,
        "section": "Experimental",
    }
    assert row["values"]["point_conditions"]["fO2_log"]["locator"] == {
        "page": 1,
        "published_page": 879,
        "section": "Experimental",
    }
    sample = doc["fidelity_samples"][0]
    assert not vle.check_fidelity_sample_matches(doc, sample)
    mutated = copy.deepcopy(doc)
    mutated["species"]["Na2O"]["observations"][0]["values"][
        "log10_activity_as_published"
    ] = "-9.1"
    assert "mismatch" in " ".join(vle.check_fidelity_sample_matches(mutated, sample))

    result = _migrate_real_extract(tmp_path, name, extract_doc=doc)
    assert len(result.observations) == 2
    migrated_rows = {
        observation_id.rsplit("::", 1)[-1]: to_plain(observation)
        for observation_id, observation in result.observations.items()
    }
    migrated = migrated_rows["itoh_yokokawa_1984_eq5_absolute_activity"]
    assert migrated["identity"]["quantity"]["value"] == "activity"
    assert migrated["admission"]["status"] == "admitted"
    assert migrated["value"]["kind"] == "point"
    assert Decimal(str(migrated["value"]["point"])) == Decimal("1e-9")
    assert len(result.experiments) == 1
    assert next(iter(result.experiments.values())).method.value.value == "emf_cell"
    assert migrated["derivation"]["relation"] == "a(Na2O) = 10^(log10 a(Na2O))"
    parent_id = migrated["derived_from"][0].rsplit("::", 1)[-1]
    assert parent_id == "itoh_yokokawa_1984_eq5_printed_log_input"
    assert migrated_rows[parent_id]["admission"]["status"] == "rejected"
    assert migrated_rows[parent_id]["value"]["kind"] == "unavailable"
    assert migrated["uncertainty"]["verbatim"]["value"] == "1.1512925465e-10"
    assert migrated["identity"]["temperature_K"]["value"] == "1300"
    assert migrated["identity"]["composition"]["tag"] == "value"
    assert dict(migrated["identity"]["composition"]["value"]["components"]) == {
        "Na2O": "0.33",
        "SiO2": "0.67",
    }
    reference_state = migrated["identity"]["reference_state"]
    assert reference_state["tag"] == "value"
    assert reference_state["value"]["convention"] == "raoultian_pure_endmember"
    assert reference_state["value"]["endmember"]["formula"] == "Na2O"
    assert migrated["identity"]["total_pressure_Pa"]["tag"] == "unknown"
    assert migrated["identity"]["fO2_Pa"]["tag"] == "unknown"
    assert result.validation is not None
    assert not result.validation.hard_issues
    assert sum(
        observation.admission.status.value == "admitted"
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value.value == "activity"
        for observation in result.observations.values()
    ) == 1
    assert sum(
        observation.value.kind.value == "unavailable"
        for observation in result.observations.values()
    ) == 1


@pytest.mark.parametrize(
    ("numerator", "denominator", "basis"),
    [
        ("CO2", "CO", "unknown"),
        ("CO", "CO", "mole"),
        ("", "CO", "volume"),
    ],
)
def test_gas_ratio_validation_rejects_invalid_basis_or_species(
    numerator: str, denominator: str, basis: str
) -> None:
    doc = _minimal_extract()
    doc["experiments"] = [
        {
            "experiment_id": "run-1",
            "fO2_control": {
                "channel": {"tag": "value", "value": "gas_mix"},
                "gas_ratio": {
                    "numerator_species": numerator,
                    "denominator_species": denominator,
                    "basis": basis,
                    "value": {
                        "state": {"tag": "value", "value": 0.5},
                        "locator": {"page": 1},
                    },
                },
            },
        }
    ]

    errors = vle.validate_extract_document(doc, expected_source_id="fixture-source")

    assert any("invalid gas ratio" in error for error in errors), errors


def test_docs_private_reference_in_nested_prose_and_provenance_path_is_refused():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["locator"]["note"] = (
        "See docs-private/research/hidden.md"
    )
    doc["extraction"]["provenance_path"] = "docs-private/research/source.md"

    errors = vle.validate_extract_document(
        doc, path=Path("fixture-source.yaml"), expected_source_id="fixture-source"
    )

    assert any(
        "fixture-source.yaml:species.Fe.observations[0].locator.note" in error
        and "[docs-private-prose]" in error
        for error in errors
    )
    assert any(
        "fixture-source.yaml: extraction.provenance_path" in error
        and "repository-portable" in error
        and "docs-private path refused for provenance_path" in error
        for error in errors
    )


def test_clean_extract_citation_renders_without_private_path_in_index():
    spec = importlib.util.spec_from_file_location(
        "literature_build_index", REPO_ROOT / "data/literature/build_index.py"
    )
    assert spec is not None and spec.loader is not None
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)

    citation = _minimal_extract()["source"]["citation"]
    counts = dict.fromkeys(
        (
            "sources",
            "extracts",
            "pdfs_present_in_worktree",
            "pdfs_tracked_99_kems_langmuir",
            "pdfs_without_extract",
            "extracts_without_pdf",
            "alias_groups_needing_resolution",
            "extracts_with_private_locators",
        ),
        0,
    )
    counts.update(sources=1, extracts=1, extracts_without_pdf=1)
    gap_names = (
        "pdfs_without_extract",
        "extracts_without_pdf",
        "extracts_with_private_locators",
        "untracked_files",
        "sidecars_missing_fields",
        "source_id_collisions",
    )
    index = {
        "counts": counts,
        "scan": {
            "root": ".",
            "corpus_root": ".",
            "private_roots_scanned": [],
            "private_roots_not_scanned": [],
            "hunt_json": None,
        },
        "sources": [
            {
                "source_id": "fixture-source",
                "citation": citation,
                "pdf_status": "ABSENT",
                "pdf_last_seen": [],
                "extracts": [],
                "corpus_status": "unavailable",
                "corpus": {},
            }
        ],
        "gaps": {name: [] for name in gap_names},
    }

    rendered = builder.render_md(index)

    assert "docs-private" not in rendered
    assert citation in rendered


def test_refuses_context_container_outside_species_block():
    doc = _minimal_extract()
    row = {
        "observation_id": "apparatus_note",
        "type": "apparatus",
        "locator": {"page": 1},
        "values": {"apparatus": "fixture"},
        "units": "text",
    }
    doc["context"] = [row]

    errors = vle.validate_extract_document(
        doc,
        path=Path("fixture-source.yaml"),
        expected_source_id="fixture-source",
    )

    assert any(
        "fixture-source.yaml:context" in error
        and "species.<formula>.context" in error
        and "not lifted by the migrator" in error
        for error in errors
    )


def test_validator_help_works_without_pythonpath():
    import os
    import subprocess

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, str(TOOLS / "validate_literature_extracts.py"), "--help"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout.lower()


def test_accepts_scalar_context_description_inside_row():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["values"]["context"] = (
        "validation comparison with another source"
    )

    errors = vle.validate_extract_document(
        doc, expected_source_id="fixture-source"
    )

    assert not any("context container is not lifted" in error for error in errors)


def test_species_context_validates_and_migrator_lifts_context_id(tmp_path: Path):
    from simulator.battery.migrate import migrate

    doc = _minimal_extract()
    row = {
        "observation_id": "apparatus_note",
        "type": "apparatus",
        "locator": {"page": 1},
        "values": {"apparatus": "fixture"},
        "units": "text",
    }
    doc["species"]["Fe"]["context"] = [row]
    assert vle.validate_extract_document(
        doc, expected_source_id="fixture-source"
    ) == []

    literature = tmp_path / "data" / "literature"
    extracts = literature / "extracts"
    extracts.mkdir(parents=True)
    (literature / "compilations").mkdir()
    (literature / "INDEX.yaml").write_text(
        "schema_version: literature_index.v1\nsources: []\n", encoding="utf-8"
    )
    _write_extract(extracts, doc)
    result = migrate(tmp_path, write=False)

    lifted = [
        context
        for rows in result.context_by_work.values()
        for context in rows
    ]
    assert [context["context_id"] for context in lifted] == [
        "fixture-source::context::apparatus_note"
    ]


def test_refuses_bad_schema_version():
    doc = _minimal_extract(schema_version="v0")
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("schema_version" in e for e in errs)


def test_refuses_source_id_filename_mismatch(tmp_extracts: Path):
    doc = _minimal_extract()
    path = tmp_extracts / "wrong-name.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    errs = vle.validate_extract_file(path)
    assert any("does not match filename stem" in e for e in errs)


def test_accepts_linked_companion_table(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(vle, "ROOT", tmp_path)
    path = _write_companion_table(tmp_path)

    assert vle.validate_extract_file(path) == []


def test_refuses_absolute_locator_path_on_companion(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(vle, "ROOT", tmp_path)
    path = _write_companion_table(tmp_path)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["rows"][0]["locator"] = {"source_path": "/private/tmp/not-portable.pdf"}
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    errors = vle.validate_extract_file(path)

    assert any(
        "locator.source_path must be repository-relative" in error
        and "/private/tmp/not-portable.pdf" in error
        for error in errors
    )


@pytest.mark.parametrize(
    "companion_yaml",
    [
        """schema_version: literature_extract_table.v1
source_id: fixture-source
rows:
- locator:
    source_path: docs-private/research/repair.md
""",
        """schema_version: literature_extract_table.v1
source_id: fixture-source
rows:
- locator:
    source_path: [docs-private/research/repair.md]
""",
        """schema_version: literature_extract_table.v1
source_id: fixture-source
rows:
- locator:
    source_path: &private_path docs-private/research/repair.md
- provenance:
    source_path: *private_path
""",
    ],
    ids=("nested", "list", "alias"),
)
def test_refuses_private_path_on_companion(tmp_path: Path, monkeypatch, companion_yaml):
    monkeypatch.setattr(vle, "ROOT", tmp_path)
    path = _write_companion_table(tmp_path)
    path.write_text(companion_yaml, encoding="utf-8")

    errors = vle.validate_extract_file(path)

    assert any("docs-private path refused" in error for error in errors)


def test_refuses_companion_table_with_unprefixed_filename(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(vle, "ROOT", tmp_path)
    path = _write_companion_table(tmp_path, filename="other-table-s1.yaml")

    errs = vle.validate_extract_file(path)

    assert any("filename stem must start with source_id" in error for error in errs)
    assert not any("parent extract does not link" in error for error in errs)


def test_refuses_companion_table_without_parent_extract(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(vle, "ROOT", tmp_path)
    path = _write_companion_table(tmp_path, parent_exists=False)

    errs = vle.validate_extract_file(path)

    assert any("companion parent extract does not exist" in error for error in errs)


def test_refuses_companion_table_not_linked_by_parent(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(vle, "ROOT", tmp_path)
    path = _write_companion_table(tmp_path, parent_links=False)

    errs = vle.validate_extract_file(path)

    assert any(
        "parent extract does not link companion table" in error for error in errs
    )


def test_main_reports_all_source_id_filename_mismatches(tmp_path: Path, capsys):
    first = tmp_path / "wrong-one.yaml"
    second = tmp_path / "wrong-two.yaml"
    text = yaml.safe_dump(_minimal_extract(), sort_keys=False)
    first.write_text(text, encoding="utf-8")
    second.write_text(text, encoding="utf-8")

    status = vle.main(
        [
            "--skip-priority",
            "--skip-fidelity-policy",
            str(first),
            str(second),
        ]
    )
    stderr = capsys.readouterr().err

    assert status == 1
    assert f"{first}: source_id" in stderr
    assert f"{second}: source_id" in stderr
    assert stderr.count("does not match filename stem") == 2


def test_refuses_unknown_observation_type():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["type"] = "antoine_fit"
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("type must be one of" in e for e in errs)


def test_refuses_observation_without_locator():
    doc = _minimal_extract()
    del doc["species"]["Fe"]["observations"][0]["locator"]
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("locator is required" in e for e in errs)


def test_refuses_equipment_without_locator():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["equipment"] = {
        "orifice_area": {"value": 1.0e-7, "units": "m2"}  # no locator
    }
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("missing locator" in e for e in errs)
    assert any("equipment" in e for e in errs)


def test_refuses_equipment_without_value():
    """Null-hypothesis (P2): locator-only equipment used to validate green."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["equipment"] = {
        "orifice_area": {"locator": {"page": 1}}  # no value
    }
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("missing value" in e for e in errs)


def test_refuses_equipment_null_value():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["equipment"] = {
        "orifice_area": {"value": None, "locator": {"page": 1}}
    }
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("must not be null" in e for e in errs)


def test_refuses_bare_scalar_equipment():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["equipment"] = {
        "cell_material": "Mo"  # bare scalar
    }
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("bare" in e or "object with value+locator" in e for e in errs)


def test_refuses_misplaced_equipment_field():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["orifice_area"] = 1.0e-7
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("must live under observation.equipment" in e for e in errs)


def test_accepts_equipment_with_per_field_locator():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["equipment"] = {
        "orifice_area": {
            "value": 3.14e-7,
            "units": "m2",
            "locator": {"figure": "1b", "page": 4},
        },
        "sample_surface_area": {
            "value": 1.0e-4,
            "units": "m2",
            "inferred": True,
            "inference": "π(d/2)^2 from stated crucible ID 10 mm",
            "locator": {"paragraph": "experimental section", "page": 4},
        },
        "cell_material": {
            "value": "Mo",
            "locator": {"paragraph": "Knudsen cell machined from Mo", "page": 3},
        },
        "multi_orifice_series": {
            "value": False,
            "locator": {"note": "single orifice stated in apparatus"},
        },
    }
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert errs == []


def test_heck_atmospheric_pressure_remains_inferred():
    """Atmospheric air supports inference, not a printed 101325 Pa point."""
    doc = yaml.safe_load((EXTRACTS / "kems-140-heck-2025.yaml").read_text())
    pressure = doc["experiments"][0]["pressure_environment"]["total_pressure_Pa"]
    assert pressure["state"]["value"]["point"] == "101325"
    assert pressure["inferred"] is True


def test_muan_total_pressure_remains_inferred():
    """Muan reports air; 1 atm is inferred for all 57 typed rows."""
    doc = yaml.safe_load((EXTRACTS / "muan-1959-manganese-silica-air.yaml").read_text())
    pressures = [
        observation["values"]["point_conditions"]["total_pressure_Pa"]
        for species in doc["species"].values()
        for observation in species.get("observations", [])
        if "total_pressure_Pa"
        in observation.get("values", {}).get("point_conditions", {})
    ]
    assert len(pressures) == 57
    assert all(pressure["state"]["value"] == "101325" for pressure in pressures)
    assert all(pressure["inferred"] is True for pressure in pressures)
    assert all(
        pressure["derivation"]
        == "in air at the laboratory, 1 atm = 101325 Pa assumed from the text 'in air'"
        for pressure in pressures
    )
    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT, EXTRACTS / "muan-1959-manganese-silica-air.yaml"
    )
    migrator.finalize()
    assert len(migrator.result.observations) == 57
    assert not migrator.result.validation.hard_issues


def test_r16_extract_ids_resolve_and_preserve_unavailable_queue_links():
    """Rewritten observation IDs must retain experiment and queue ownership."""
    root = REPO_ROOT / "data" / "literature"
    pairs = (
        ("kems-140-heck-2025", "10.1016_j.gca.2025.05.007"),
        ("holzheid-1997-feo-nio-coo-activity-metal-saturated", "10.1016_s0009-2541(97)00030-2"),
        ("thomas-2022-chlorine-bonding-silicate-melts", "10.1016_j.chemgeo.2022.121269"),
        ("sossi-2020-cu-zn-isotope-evap-formalism", "10.1016_j.gca.2020.08.011"),
    )
    queue = (root.parent / "battery" / "migration-queue.yaml").read_text()
    for name, work_id in pairs:
        extract = yaml.safe_load((root / "extracts-v2" / f"{name}.yaml").read_text())
        work = yaml.safe_load((root / "works" / f"{work_id}.yaml").read_text())
        experiment_ids = {row["experiment_id"] for row in work["experiments"]}
        assert all(row["experiment_id"] in experiment_ids for row in extract["observations"])
        assert all(
            row["observation_id"] in queue
            for row in extract["observations"]
            if row["value"]["kind"] == "unavailable"
        )
def test_inferred_equipment_requires_derivation_note():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["equipment"] = {
        "orifice_area": {
            "value": 1e-7,
            "units": "m2",
            "inferred": True,
            "locator": {"page": 1},
            # missing inference/note
        }
    }
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("inferred" in e for e in errs)


def test_inferred_truthy_string_requires_note():
    """Null-hypothesis (P3): identity `is True` let truthy strings bypass the rule."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["equipment"] = {
        "orifice_area": {
            "value": 1e-7,
            "units": "m2",
            "inferred": "yes",
            "locator": {"page": 1},
        }
    }
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("inferred" in e for e in errs)


def test_values_require_units():
    doc = _minimal_extract()
    del doc["species"]["Fe"]["observations"][0]["units"]
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("units required" in e for e in errs)


def test_refuses_empty_values_payload():
    """Null-hypothesis (P1 empty winners): values:{} validated green and could win."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["values"] = {}
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("empty" in e or "null-only" in e for e in errs)


def test_duplicate_observation_id_refused():
    doc = _minimal_extract()
    obs = copy.deepcopy(doc["species"]["Fe"]["observations"][0])
    doc["species"]["Fe"]["observations"].append(obs)
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("duplicate observation_id" in e for e in errs)


def test_duplicate_observation_id_cross_species_refused():
    """Null-hypothesis (P2): seen-id set was per-species, so Fe/Na shared ids passed."""
    doc = _minimal_extract()
    doc["species"]["Na"] = {
        "observations": [
            {
                "observation_id": "fe_alpha_1",  # same as Fe
                "type": "alpha",
                "locator": {"page": 1},
                "units": "dimensionless",
                "values": {"alpha": 0.1},
            }
        ]
    }
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("duplicate observation_id" in e for e in errs)


def test_refuses_missing_fidelity_samples():
    """Null-hypothesis (t-510): new extracts without samples used to validate green."""
    doc = _minimal_extract()
    del doc["fidelity_samples"]
    # pre_policy_ids=None → samples required (non-allowlisted fixture)
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("fidelity_samples" in e for e in errs)


# ---------------------------------------------------------------------------
# d-032: context sibling container + admitted physics types (owner ruling)
# ---------------------------------------------------------------------------


def _context_row(**overrides):
    row = {
        "observation_id": "fe_bench_note",
        "type": "apparatus",
        "locator": {"page": 3, "section": "experimental"},
        "units": "as printed",
        "values": {"quantity": "apparatus_note", "method_class": "method_only", "furnace": "muffle"},
    }
    row.update(overrides)
    return row


def test_context_container_rows_validate():
    doc = _minimal_extract()
    doc["species"]["Fe"]["context"] = [_context_row()]
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert errs == []


def test_context_row_requires_locator_and_values():
    doc = _minimal_extract()
    bad = _context_row()
    del bad["locator"]
    doc["species"]["Fe"]["context"] = [bad]
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("locator is required" in e for e in errs)


def test_refuses_scored_type_parked_in_context():
    """Null-hypothesis (d-032 boundary): context must not shadow the scored container."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["context"] = [_context_row(type="alpha")]
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("must live under observations" in e for e in errs)


def test_context_and_observations_share_id_namespace():
    doc = _minimal_extract()
    doc["species"]["Fe"]["context"] = [_context_row(observation_id="fe_alpha_1")]
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("duplicate observation_id" in e for e in errs)


def test_structured_fidelity_sample_resolves_context_row():
    """Structured pins resolve rows in the sibling context[] container (d-032)."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["context"] = [_context_row()]
    sample = {
        "species": "Fe",
        "observation_id": "fe_bench_note",
        "observable": "apparatus",
        "field": "furnace",
        "value": "muffle",
        "locator": {"page": 3, "section": "experimental"},
    }
    assert vle.resolve_fidelity_sample(doc, sample) == "muffle"
    assert vle.check_fidelity_sample_matches(doc, sample) == []
    # Observable-only addressing resolves a context row the same way.
    obs_only = {
        "species": "Fe",
        "observable": "apparatus",
        "field": "furnace",
        "value": "muffle",
        "locator": {"page": 3, "section": "experimental"},
    }
    assert vle.check_fidelity_sample_matches(doc, obs_only) == []
    doc["fidelity_samples"].extend([sample, obs_only])
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert errs == [], errs


def test_structured_fidelity_sample_survives_d032_move():
    """Null-hypothesis (b-562): before the fix, moving a pinned row from
    observations[] to context[] broke the structured pin ('not found')."""
    row = {
        "observation_id": "fe_bench_note",
        "type": "apparatus",
        "locator": {"page": 3, "section": "experimental"},
        "units": "as printed",
        "values": {"quantity": "apparatus_note", "furnace": "muffle"},
    }
    sample = {
        "species": "Fe",
        "observation_id": "fe_bench_note",
        "observable": "apparatus",
        "field": "furnace",
        "value": "muffle",
        "locator": {"page": 3, "section": "experimental"},
    }
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"].append(row)
    assert vle.check_fidelity_sample_matches(doc, sample) == []
    # d-032 move: same row, same pin — the match must survive the relocation.
    doc["species"]["Fe"]["observations"].remove(row)
    doc["species"]["Fe"]["context"] = [row]
    assert vle.check_fidelity_sample_matches(doc, sample) == []


def test_structured_fidelity_sample_ambiguous_id_is_typed_error():
    """An id matching rows in BOTH containers is a typed ambiguity error,
    never a silent pick of the observation over the context row."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"].append(
        {
            "observation_id": "shared_id",
            "type": "alpha",
            "locator": {"table": "9"},
            "units": "dimensionless",
            "values": {"alpha": 0.99},
        }
    )
    doc["species"]["Fe"]["context"] = [
        _context_row(
            observation_id="shared_id",
            values={"quantity": "apparatus_note", "alpha": 0.11},
        )
    ]
    sample = {
        "species": "Fe",
        "observation_id": "shared_id",
        "field": "alpha",
        "value": 0.99,
        "locator": {"page": 3},
    }
    with pytest.raises(KeyError, match="ambiguous observation_id"):
        vle.resolve_fidelity_sample(doc, sample)
    errs = vle.check_fidelity_sample_matches(doc, sample)
    assert errs and any("ambiguous observation_id" in e for e in errs), errs
    # The duplicate id is itself refused, and the pin reports the typed
    # ambiguity instead of resolving either row's value.
    doc["fidelity_samples"].append(sample)
    doc_errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("duplicate observation_id" in e for e in doc_errs)
    assert any("ambiguous observation_id" in e for e in doc_errs), doc_errs


@pytest.mark.parametrize(
    "new_type",
    [
        "partial_pressure",
        "mass_loss",
        "heat_capacity_and_heat_content_series",
        "interaction_parameter",
        "concentration_series",
        "volatility_series",
        "phase_transition",
        "gas_speciation",
        "sulfur_solubility_and_sulfate_capacity_series",
        "composition_series",
    ],
)
def test_d032_admitted_physics_types_accepted(new_type):
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["type"] = new_type
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert not any("type must be one of" in e for e in errs)


@pytest.mark.parametrize(
    "d_type", ["model_derived", "model_comparison", "quoted_comparator"]
)
def test_d032_boundary_class_types_still_refused(d_type):
    """The engine-reference vs validation-evidence boundary is an OPEN owner
    question: these stay refused until ruled."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["type"] = d_type
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("type must be one of" in e for e in errs)


def test_t1413_chloride_capacity_type_is_accepted():
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["type"] = "chloride_capacity"
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert not any("type must be one of" in e for e in errs)


def test_pre_policy_allowlist_exempts_missing_samples():
    """Grandfathering: pilot source_ids may omit samples under ENFORCED_FOR_NEW."""
    doc = _minimal_extract()
    doc["source_id"] = "costa-jacobson-2015"
    del doc["fidelity_samples"]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="costa-jacobson-2015",
        pre_policy_ids={"costa-jacobson-2015"},
    )
    assert errs == [], errs


def test_non_allowlisted_still_refuses_missing_samples():
    """Null-hypothesis: allowlist exemption must not leak to new source_ids."""
    doc = _minimal_extract()
    doc["source_id"] = "brand-new-ocr-source-2026"
    del doc["fidelity_samples"]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="brand-new-ocr-source-2026",
        pre_policy_ids={"costa-jacobson-2015"},  # not this one
    )
    assert any("fidelity_samples" in e for e in errs)


def test_structured_fidelity_sample_accepted():
    """OCR-style structured samples (species/observable/value/locator) validate."""
    doc = _minimal_extract()
    doc["fidelity_samples"] = [
        {
            "species": "Fe",
            "observable": "alpha",
            "observation_id": "fe_alpha_1",
            "field": "alpha",
            "value": 0.24,
            "locator": {"page": 2, "table": "1"},
        }
    ]
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert errs == []
    match_errs = vle.check_all_fidelity_samples_match(doc, label="fixture")
    assert match_errs == []


def test_fresh_unattested_extract_warns_and_refuses_certification():
    """A new unattested extract warns at the chokepoint and cannot be certified.

    Schema validation still accepts the document. Certification refuses while
    an observation is uncovered, a sample lacks reviewer/date/locator, or a
    sample is an auto-migrated pilot pin. This fails at green, which has
    neither the typed warnings nor a certification refusal.
    """
    doc = _minimal_extract()
    doc["fidelity_samples"][0]["note"] = (
        "auto fidelity sample from first observation payload (pilot migration)"
    )
    extra = copy.deepcopy(doc["species"]["Fe"]["observations"][0])
    extra["observation_id"] = "fe_alpha_2"
    extra["values"] = {"alpha": 0.31}
    doc["species"]["Fe"]["observations"].append(extra)

    collected: list = []
    errors = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        fidelity_warnings=collected,
    )
    assert errors == [], errors
    warnings = collected
    assert warnings == vle.fidelity_source_warnings(doc)
    by_kind = {warning.kind: warning for warning in warnings}
    assert set(by_kind) == {
        "uncovered_observation",
        "unattested_sample",
        "auto_migrated_pilot_pin",
    }
    # The pilot pin covers values.alpha only. The fixture T_range_K is a
    # second measured leaf, so the pinned row is uncovered too.
    assert by_kind["uncovered_observation"].count == 2
    assert by_kind["unattested_sample"].count == 1
    assert by_kind["auto_migrated_pilot_pin"].count == 1
    rendered = " ".join(warning.render() for warning in warnings)
    assert "uncovered_observation count=2" in rendered
    assert "reviewed_by is required for source attestation" in rendered
    assert "auto-migrated pilot sample cannot be source-attested" in rendered
    refusals = vle.certify_extract_source_fidelity(doc, warnings=warnings)
    assert refusals
    assert all("source certification refused" in line for line in refusals)
    assert any("uncovered_observation" in line for line in refusals)
    assert any("unattested_sample" in line for line in refusals)
    assert any("auto_migrated_pilot_pin" in line for line in refusals)


def test_corpus_fidelity_gate_rejects_copied_unattested_values():
    """A pin copied into the extract cannot attest itself through the corpus gate."""
    doc = _minimal_extract()
    doc["fidelity_samples"][0]["value"] = 0.9
    doc["species"]["Fe"]["observations"][0]["values"]["alpha"] = 0.9

    errors = vle.certify_extract_source_fidelity(doc, label="copied-pin")

    assert any("reviewed_by is required" in error for error in errors), errors


def test_barin_1995_aluminate_tables_are_pinned_and_migrate_conditions(
    tmp_path: Path,
) -> None:
    source_name = "barin-1995.yaml"
    doc = yaml.safe_load((EXTRACTS / source_name).read_text(encoding="utf-8"))
    pending = [doc]
    locators = []
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            locator = item.get("locator")
            if isinstance(locator, dict):
                locators.append(locator)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    corpus_table = "tables/barin-1995-aluminates/barin-1995-aluminate-tables.md"
    table_locators = [locator for locator in locators if locator.get("source_path")]
    assert len(table_locators) == 124
    assert {locator["source_path"] for locator in table_locators} == {corpus_table}
    assert {locator["source_sha256"] for locator in table_locators} == {
        "cbebc0379da5867e227e843674fec34a34afd2a24b13497d6bbb60cd4bc18c55"
    }
    assert not any(
        str(locator.get("source_path", "")).startswith("docs/references/")
        and not str(locator.get("source_path", "")).startswith(
            "docs/references/pdfs/"
        )
        for locator in locators
    )
    expected_tables = {
        "CaAl2O4": (17, 557, 442, 556, "barin95_caal2o4_sol_cp", "120.791"),
        "CaAl4O7": (19, 558, 443, 557, "barin95_caal4o7_sol_cp", "198.174"),
        "Ca3Al2O6": (17, 560, 445, 559, "barin95_c3a_sol_cp", "209.697"),
        "Ca12Al14O33": (16, 560, 445, 559, "barin95_c12a7_sol_cp", "1084.825"),
        "NaAlO2": (20, 1248, 1132, 1247, "barin95_naalo2_sol_a_cp", "73.535"),
        "MgAl2O4": (26, 1131, 1015, 1130, "barin95_mgal2o4_sol_cp", "116.191"),
    }
    for species_id, (row_count, page, folio, pdf_index, cp_id, cp_value) in (
        expected_tables.items()
    ):
        observations = doc["species"][species_id]["observations"]
        cp_observations = [
            observation
            for observation in observations
            if observation["observation_id"].endswith("_cp")
        ]
        assert sum(len(item["values"]["points"]) for item in cp_observations) == row_count
        pin = next(
            observation
            for observation in cp_observations
            if observation["observation_id"] == cp_id
        )
        first_point = pin["values"]["points"][0]
        assert first_point["T_K"] == "298.15"
        assert first_point["value"] == cp_value
        assert first_point["locator"]["page"] == page
        assert first_point["locator"]["published_page"] == folio
        assert first_point["locator"]["pdf_page_index"] == pdf_index
        assert first_point["locator"]["row"] == f"{pin['phase_label_as_printed']} 298.15"
        samples = [
            sample
            for sample in doc["fidelity_samples"]
            if sample.get("path", "").startswith(
                f"species.{species_id}.observations[{cp_id}]"
            )
        ]
        assert any(
            sample["value"]["points"][0]["value"] == cp_value
            for sample in samples
            if sample["path"].endswith(".values")
        )
        assert any(
            sample.get("locator", {}).get("pdf_page_index") == pdf_index
            for sample in samples
        )
        for observation in observations:
            if observation["type"] != "heat_capacity_and_heat_content_series":
                continue
            assert len(observation["values"]["points"]) > 0
            for point in observation["values"]["points"]:
                locator = point["locator"]
                assert locator["page"] == page
                assert locator["pdf_page_index"] == pdf_index
                condition = point["point_conditions"]["temperature_K"]
                assert condition["state"]["value"]["point"] == point["T_K"]
                assert condition["locator"]["page"] == page
                assert condition["locator"]["pdf_page_index"] == pdf_index
                assert condition["locator"]["column"] == "T"
                assert condition["locator"]["table_column_number"] == 2

    transition_rows = {
        observation["observation_id"]: observation
        for species_id in ("NaAlO2", "MgAl2O4")
        for observation in doc["species"][species_id]["observations"]
        if observation["type"] in {"transition_point", "phase_transition"}
    }
    expected_transitions = {
        "barin95_naalo2_transition_sol_a_sol_b_temperature_740": (
            "transition_temperature", "740.00", 1248, 1247, 9, "T", 2,
            "SOL-A 740.00",
        ),
        "barin95_naalo2_transition_enthalpy_740": (
            "polymorph_transition_enthalpy_as_printed", "1.297", 1248, 1247,
            10, "H", 6, "SOL-A 740.00",
        ),
        "barin95_naalo2_transition_entropy_740": (
            "polymorph_transition_entropy_as_printed", "1.753", 1248, 1247,
            10, "S", 4, "SOL-A 740.00",
        ),
        "barin95_mgal2o4_fusion_temperature_2408": (
            "transition_temperature", "2408.00", 1131, 1130, 26, "T", 2,
            "SOL 2408.00",
        ),
        "barin95_mgal2o4_fusion_enthalpy_2408": (
            "heat_of_fusion", "196.648", 1131, 1130, 27, "H", 6,
            "SOL 2408.00",
        ),
        "barin95_mgal2o4_fusion_entropy_2408": (
            "entropy_of_fusion", "81.664", 1131, 1130, 27, "S", 4,
            "SOL 2408.00",
        ),
    }
    assert set(transition_rows) == set(expected_transitions)
    for observation_id, (
        quantity, value, page, pdf_index, row_number, column, column_number,
        temperature_row,
    ) in expected_transitions.items():
        observation = transition_rows[observation_id]
        assert observation["values"]["quantity"] == quantity
        if quantity == "transition_temperature":
            actual = observation["values"]["T_m_K"]
        else:
            actual = observation["values"]["value"]
        assert actual == value
        assert observation["locator"]["page"] == page
        assert observation["locator"]["pdf_page_index"] == pdf_index
        assert observation["locator"]["table_row_number"] == row_number
        assert observation["locator"]["column"] == column
        assert observation["locator"]["table_column_number"] == column_number
        condition = observation["point_conditions"]["temperature_K"]
        assert condition["locator"]["page"] == page
        assert condition["locator"]["pdf_page_index"] == pdf_index
        assert condition["locator"]["column"] == "T"
        assert condition["locator"]["table_column_number"] == 2
        assert condition["locator"]["row"] == temperature_row
        assert condition["locator"]["table_row_number"] == (
            9 if page == 1248 else 26
        )

    new_samples = [
        sample for sample in doc["fidelity_samples"]
        if sample.get("path", "").startswith("species.CaAl2O4.observations[barin95_")
        or sample.get("path", "").startswith("species.CaAl4O7.observations[barin95_")
        or sample.get("path", "").startswith("species.Ca3Al2O6.observations[barin95_")
        or sample.get("path", "").startswith("species.Ca12Al14O33.observations[barin95_")
        or sample.get("path", "").startswith("species.NaAlO2.observations[barin95_")
        or sample.get("path", "").startswith("species.MgAl2O4.observations[barin95_")
    ]
    assert len(new_samples) == 124
    assert vle.check_all_fidelity_samples_match(doc, label="barin-1995") == []
    mutated = copy.deepcopy(doc)
    sample = new_samples[0]
    actual = vle.resolve_fidelity_sample(mutated, sample)
    assert actual == sample["value"]
    path = sample["path"]
    assert path.endswith(".values")
    observation_id = path.split("observations[", 1)[1].split("]", 1)[0]
    species_id = path.split("species.", 1)[1].split(".observations", 1)[0]
    target = next(
        observation
        for observation in mutated["species"][species_id]["observations"]
        if observation["observation_id"] == observation_id
    )
    target["values"]["points"][0]["value"] = "999.999"
    assert vle.check_all_fidelity_samples_match(mutated, label="barin-1995-mutation")

    from tests.battery.test_migrate import _migrate_real_extract

    migrated = _migrate_real_extract(tmp_path, source_name, extract_doc=doc)
    observations = [
        observation
        for observation in migrated.observations.values()
        if observation.source_id == "barin-1995"
        and observation.locator is not None
        and observation.locator.page in {557, 558, 560, 1131, 1248}
    ]
    assert len(observations) == 811
    assert all(
        observation.point_conditions is not None
        and observation.point_conditions["temperature_K"].state.is_value
        and observation.point_conditions["temperature_K"].locator is not None
        for observation in observations
    )


def test_numeric_index_path_does_not_cover_a_scored_observation():
    """``observations[0]`` is a position. Reordering would retarget the pin."""
    doc = _minimal_extract()
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[0].values.alpha",
            "value": 0.24,
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": {"page": 2, "table": "1"},
        }
    ]
    errors = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert errors == [], errors
    warnings = vle.fidelity_source_warnings(doc, label="index-pin")
    by_kind = {warning.kind: warning.count for warning in warnings}
    assert by_kind.get("uncovered_observation") == 1
    assert "unattested_sample" not in by_kind
    assert "auto_migrated_pilot_pin" not in by_kind
    refusals = vle.certify_extract_source_fidelity(doc, label="index-pin")
    assert any("uncovered_observation" in line for line in refusals)


def test_attested_page_locator_without_an_opened_artifact_does_not_certify():
    """Reviewer, date, and a page locator do not open the source.

    The payload pin still covers drift. Certification refuses because the
    locator was never opened. A draft stays schema-valid and warns;
    ``review_status: reviewed`` does not.
    """
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    sample = doc["fidelity_samples"][0]
    sample["reviewed_by"] = "independent reviewer"
    sample["reviewed_on"] = "2026-11-10"
    warnings = vle.fidelity_source_warnings(doc, label="attested")
    by_kind = {warning.kind: warning.count for warning in warnings}
    assert by_kind.get("source_blind_pin") == 1
    assert "uncovered_observation" not in by_kind
    assert "unattested_sample" not in by_kind
    refusals = vle.certify_extract_source_fidelity(doc, label="attested")
    assert any("source_blind_pin" in line for line in refusals)
    draft_errors = vle.validate_extract_document(
        doc, expected_source_id="fixture-source"
    )
    assert draft_errors == [], draft_errors
    doc["review_status"] = "reviewed"
    reviewed_errors = vle.validate_extract_document(
        doc, expected_source_id="fixture-source"
    )
    assert any("source_blind_pin" in line for line in reviewed_errors)


def test_corpus_fidelity_gate_rejects_observation_id_as_evidence():
    """Pinning observation metadata does not cover its numeric evidence."""
    doc = _minimal_extract()
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_1].observation_id",
            "value": "fe_alpha_1",
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": {"page": 2, "table": "1"},
        }
    ]

    errors = vle.certify_extract_source_fidelity(doc, label="metadata-pin")

    assert any("fidelity sample coverage missing" in error for error in errors), errors


def test_structured_sample_requires_locator():
    doc = _minimal_extract()
    doc["fidelity_samples"] = [
        {
            "species": "Fe",
            "observable": "alpha",
            "observation_id": "fe_alpha_1",
            "value": 0.24,
            # no locator
        }
    ]
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("locator" in e for e in errs)


def test_refuses_absolute_provenance_path():
    doc = _minimal_extract()
    doc["extraction"]["provenance_path"] = "/opt/probe/docs-private/x.md"
    errs = vle.validate_extract_document(doc, expected_source_id="fixture-source")
    assert any("repository-relative" in e for e in errs)


def test_repo_extracts_validate_green():
    """Discovery and the committed extract set are the same partition.

    The whole-corpus ``validate_all()`` call that used to live here omitted
    fidelity matching, kept only the first 20 errors, and exceeded the 300 s
    CPU budget, so a timeout replaced the invalid-extract list (b-539).
    ``test_literature_extract_validation_gate`` owns that validator call.
    """
    import test_literature_extract_validation_gate as gate

    committed = gate.committed_extract_paths()
    assert set(vle.discover_extracts()) == set(committed)
    assert {gate.family_of(path) for path in committed} == set(gate.FAMILIES)


def test_markova_1984_apparatus_inputs_migrate_from_the_printed_method() -> None:
    from simulator.battery.enums import MethodToken, Quantity

    path = EXTRACTS / "kems-026-markova-1984.yaml"
    source = yaml.safe_load(path.read_text(encoding="utf-8"))
    migrator = battery_migrate.Migrator(REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(path)
    migrator.finalize()
    assert migrator.result.validation.hard_issues == ()

    expected_starting_compositions = {
        "VI_lherzolite": {
            "SiO2": Decimal("44.02"),
            "Al2O3": Decimal("4.56"),
            "FeO": Decimal("8.04"),
            "MgO": Decimal("36.44"),
            "CaO": Decimal("6.95"),
        },
        "V_alumina_basalt": {
            "SiO2": Decimal("52.32"),
            "Al2O3": Decimal("19.13"),
            "FeO": Decimal("9.37"),
            "MgO": Decimal("6.25"),
            "CaO": Decimal("12.93"),
        },
    }
    for panel, experiment_suffix in (
        ("VI_lherzolite", "VI"),
        ("V_alumina_basalt", "V"),
    ):
        experiment = next(
            item
            for item in migrator.result.experiments.values()
            if item.experiment_id.endswith(f"::experiment::{experiment_suffix}")
        )
        assert experiment.sample.mass_kg.state.tag == "unknown"
        assert experiment.sample.mass_kg.state.value is None
        total_pressure = experiment.pressure_environment.total_pressure_Pa
        assert total_pressure.state.tag == "unknown"
        assert total_pressure.state.value is None
        assert total_pressure.locator.published_page == 509
        assert total_pressure.locator.pdf_page_index == 0
        assert experiment.pressure_environment.sweep_gas.state.is_unknown
        assert experiment.pressure_environment.sweep_gas.locator.published_page == 509
        assert experiment.method.value is MethodToken.KNUDSEN_EFFUSION
        assert experiment.apparatus.geometry.orifice_area_m2.state.tag == "unknown"
        assert experiment.apparatus.geometry.orifice_diameter_m.state.tag == "unknown"
        assert experiment.apparatus.geometry.orifice_channel_length_m.state.tag == "unknown"
        assert experiment.thermal_schedule.method.state.value == (
            "Stepwise heating to complete vaporization with 70-degree temperature increments and 15-minute steps"
        )
        assert experiment.thermal_schedule.total_duration_s.state.tag == "unknown"
        rows = [
            item
            for item in migrator.result.observations.values()
            if f"markova_1984_table2_residual_melt_{panel}" in item.observation_id
            and item.identity.quantity is not None
            and item.identity.quantity.is_value
            and item.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
        ]
        assert len(rows) == 12
        assert all(item.experiment_id == experiment.experiment_id for item in rows)
        assert sum(item.identity.temperature_K.is_unknown for item in rows) == 1
        for item in rows:
            for axis in ("sample_mass_kg", "total_pressure_Pa"):
                state = getattr(item.identity, axis)
                assert state.tag == "unknown"
                assert state.value is None
                matches = [
                    issue
                    for issue in migrator.result.validation.issues
                    if issue.path
                    == f"observation[{item.observation_id}].identity.{axis}"
                ]
                assert len(matches) == 1
                assert matches[0].reason.value == "identity_incomplete"
                assert "unknown" in matches[0].detail

            conditions = item.point_conditions or {}
            temperature = conditions["temperature_K"]
            assert temperature.locator.published_page == 510
            assert temperature.locator.pdf_page_index == 1
            assert temperature.locator.table == "2"
            start = conditions["starting_composition"]
            assert start.state.is_value
            assert {
                str(oxide): Decimal(str(amount))
                for oxide, amount in start.state.value.items()
            } == expected_starting_compositions[panel]
            assert start.locator.published_page == 510
            assert start.locator.pdf_page_index == 1
            assert start.locator.table == "2"

            pressure_kind = conditions["pressure_kind"]
            oxygen = conditions["fO2_Pa"]
            assert pressure_kind.state.is_unknown
            assert pressure_kind.locator.published_page == 509
            assert pressure_kind.locator.pdf_page_index == 0
            assert oxygen.state.is_unknown
            assert oxygen.locator.published_page == 509
            assert oxygen.locator.pdf_page_index == 0
            if item.identity.temperature_K.is_value:
                duration = conditions["duration_h"]
                assert duration.state.value == Decimal("0.25")
                assert duration.locator.published_page == 509
                assert duration.locator.pdf_page_index == 0
                assert duration.locator.section == "experimental method"
            else:
                assert conditions["duration_h"].state.is_unknown

    table2_rows = [
        item
        for item in migrator.result.observations.values()
        if "markova_1984_table2_residual_melt_" in item.observation_id
    ]
    assert len(table2_rows) == 134
    assert all(item.identity.quantity.is_value for item in table2_rows)
    assert all(not item.identity.species.phase.is_unknown for item in table2_rows)
    assert sum(item.identity.temperature_K.is_unknown for item in table2_rows) == 2
    experiments = {item.experiment_id: item for item in migrator.result.experiments.values()}
    for item in table2_rows:
        conditions = item.point_conditions or {}
        temperature = conditions["temperature_K"]
        assert temperature.locator.published_page == 510
        assert temperature.locator.pdf_page_index == 1
        assert temperature.locator.table == "2"
        assert conditions["pressure_kind"].state.is_unknown
        assert conditions["pressure_kind"].locator.published_page == 509
        assert "No vacuum" in conditions["pressure_kind"].state.reason
        assert conditions["fO2_Pa"].state.is_unknown
        assert conditions["fO2_Pa"].locator.published_page == 509
        assert "not an imposed condition" in conditions["fO2_Pa"].state.reason
        composition = conditions["composition"]
        if composition.state.is_unknown:
            # b-704 refuses the six 91.43 wt% residual maps below its 95 wt%
            # kept-sum floor; their printed cells and locators remain present.
            assert (
                "kept sum=91.43 wt% is below 95 wt%"
                in composition.state.reason
            )
        else:
            assert composition.state.is_value
        assert conditions["composition"].locator.published_page == 510
        assert conditions["composition"].locator.table == "2"
        assert conditions["starting_composition"].state.is_value
        panel = (
            "VI_lherzolite"
            if "VI_lherzolite" in item.observation_id
            else "V_alumina_basalt"
        )
        assert {
            str(oxide): Decimal(str(amount))
            for oxide, amount in conditions["starting_composition"].state.value.items()
        } == expected_starting_compositions[panel]
        if temperature.state.is_value:
            duration = conditions["duration_h"]
            assert duration.state.value == Decimal("0.25")
            assert duration.locator.published_page == 509
            assert duration.locator.pdf_page_index == 0
        else:
            assert conditions["duration_h"].state.is_unknown
        experiment = experiments[item.experiment_id]
        assert experiment.pressure_environment.total_pressure_Pa.state.is_unknown
        assert (
            experiment.pressure_environment.total_pressure_Pa.locator.published_page
            == 509
        )
        assert (
            "vapor total pressure as a result"
            in experiment.pressure_environment.total_pressure_Pa.state.reason
        )
        assert experiment.pressure_environment.sweep_gas.state.is_unknown
        assert item.identity.total_pressure_Pa.is_unknown
        assert item.identity.fO2_Pa.is_unknown
    assert sum(
        (item.point_conditions or {})["composition"].state.is_unknown
        for item in table2_rows
    ) == 6

    expected_quantity_unknown = {
        "kems-026-markova-1984::markova_1984_table1_initial_sample_compositions",
        "kems-026-markova-1984::markova_1984_text_basalt_ANT_window",
        "kems-026-markova-1984::markova_1984_fig1_ternary_residual_tracks_figure_only",
        "kems-026-markova-1984::markova_1984_silica_partially_in_vapor_at_1500C",
        "kems-026-markova-1984::markova_1984_Mg_completely_in_melt_at_1500C",
        "kems-026-markova-1984::markova_1984_Fe_more_volatile_than_silica",
        "kems-026-markova-1984::markova_1984_residual_enrichment_Ca_Ti_Al",
    }
    assert {
        item.observation_id
        for item in migrator.result.observations.values()
        if not item.identity.quantity.is_value
    } == expected_quantity_unknown
    assert not any(
        item.identity.species.phase.is_unknown
        for item in migrator.result.observations.values()
    )

    source_panels = {
        str(observation["observation_id"]): observation
        for block in (source.get("species") or {}).values()
        for observation in block.get("observations") or []
    }
    expected_render_values = (
        ("VI_lherzolite", Decimal("1748.15"), Decimal("0.0146")),
        ("VI_lherzolite", Decimal("1765.15"), Decimal("0.0416")),
        ("V_alumina_basalt", Decimal("1913.15"), Decimal("0.1441")),
        ("V_alumina_basalt", Decimal("2528.15"), Decimal("0.9799")),
    )
    for panel, temperature_k, mass_loss_fraction in expected_render_values:
        rows = [
            item
            for item in migrator.result.observations.values()
            if f"markova_1984_table2_residual_melt_{panel}" in item.observation_id
            and item.identity.quantity is not None
            and item.identity.quantity.is_value
            and item.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
        ]
        row = next(
            item
            for item in rows
            if item.identity.temperature_K.is_value
            and item.identity.temperature_K.value == temperature_k
        )
        assert row.value.point == mass_loss_fraction
        assert row.locator.published_page == 510
        assert row.locator.pdf_page_index == 1
        assert row.locator.table == "2"

    raw_pressure = source_panels[
        "markova_1984_table2_residual_melt_VI_lherzolite"
    ]["values"]["series"][1]["point_conditions"]
    for key in ("pressure_kind", "fO2_Pa"):
        assert raw_pressure[key]["state"]["tag"] == "unknown"
        assert raw_pressure[key]["locator"]["published_page"] == 509
        assert raw_pressure[key]["locator"]["pdf_page_index"] == 0
    for experiment in source["experiments"]:
        pressure = experiment["pressure_environment"]["total_pressure_Pa"]
        assert pressure["state"]["tag"] == "unknown"
        assert "vapor total pressure as a result" in pressure["state"]["reason"]
        assert pressure["locator"]["published_page"] == 509
        assert pressure["locator"]["pdf_page_index"] == 0


def test_richter_2007_table1_residues_link_to_their_runs() -> None:
    from simulator.battery.enums import Quantity
    from simulator.battery.migrate import Migrator

    path = EXTRACTS / "kems-010-richter-2007.yaml"
    migrator = Migrator(REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(path)
    migrator.finalize()

    residues = [
        row for row in migrator.result.observations.values()
        if "richter_2007_residue_table1_" in row.observation_id
    ]
    assert len(residues) == 51 * 4
    assert not migrator.result.dedupe_aliases
    assert not [
        issue for issue in migrator.result.validation.hard_issues
        if "richter_2007_residue_table1_" in issue.path
    ]

    mass_loss_pins = {"r2-21": "11.1", "r3-2": "0.0"}
    for sample, value in mass_loss_pins.items():
        observation = _repo_observation(
            "kems-010-richter-2007.yaml",
            f"richter_2007_residue_table1_{sample}",
        )
        assert observation["point_conditions"]["mass_loss_pct"]["state"] == {
            "tag": "value",
            "value": value,
        }

    pins = {
        "r3-10": ("9.13", "cai-r3-10", "2173.15", "15"),
        "r3-12": ("11.37", "cai-r3-12", "2173.15", "0"),
    }
    for sample, (value, experiment, temperature, duration) in pins.items():
        row = next(
            row for row in residues
            if f"residue_table1_{sample}" in row.observation_id
            and row.identity.species.formula == "MgO"
        )
        assert row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        assert row.value.point == Decimal(value)
        assert row.experiment_id.endswith(f"::experiment::{experiment}")
        assert row.point_conditions["temperature_K"].state.value == Decimal(temperature)
        assert row.point_conditions["time_min"].state.value == Decimal(duration)


def _repo_observation(filename: str, observation_id: str) -> dict:
    doc = load_cached_safe_yaml((EXTRACTS / filename).read_text())
    for species in doc["species"].values():
        for observation in species["observations"]:
            if observation["observation_id"] == observation_id:
                return observation
    raise AssertionError(f"observation not found: {filename}::{observation_id}")


def _repo_point_rows(filename: str) -> list[tuple[dict, dict]]:
    doc = load_cached_safe_yaml((EXTRACTS / filename).read_text())
    rows = []
    for species in doc["species"].values():
        for observation in species["observations"]:
            values = observation.get("values") or {}
            for container in ("points", "rows"):
                for row in values.get(container) or []:
                    if isinstance(row, dict):
                        rows.append((observation, row))
    return rows


def test_sossi_na_inference_and_ceiling_never_recreate_alpha_range():
    """Na's disagreeing inference and adopted ceiling are not measured ranges."""
    doc = load_cached_safe_yaml(
        (EXTRACTS / "kems-012-sossi-2019.yaml").read_text(encoding="utf-8")
    )
    context = next(
        row
        for row in doc["species"]["Na"]["context"]
        if row["observation_id"] == "sossi_2019_narrative_evaporation_model_inferences"
    )
    rows = {
        row["source_observation_id"]: row
        for row in context["values"]
    }
    gamma = rows["sossi_2019_na_alpha_e_gamma_derived_range"]["values"]
    adopted = rows["sossi_2019_na_alpha_e_authors_adopted_unity"]["values"]

    assert "alpha_range" not in gamma
    assert gamma["gamma_derived_alpha_e_inference_at_1400C"] == [0.3, 1.7]
    assert gamma["consumer_policy"] == "report_only_not_executable_alpha_range"
    assert adopted["alpha_authority_status"] == "analytical_upper_bound"
    assert adopted["physical_alpha_upper_bound"] == 1.0
    assert adopted["alpha"] == 1.0


def test_wetzel_duplicate_is_typed_as_solid_film_growth():
    observation = _repo_observation(
        "wetzel-gail-2013-sio-arrhenius.yaml",
        "wetzel_gail_2013_sio_arrhenius",
    )
    assert observation["values"]["system_class"] == "solid_film_growth"
    assert observation["values"]["alpha_kind"] == "condensation_growth_not_evaporation"
    assert observation["condensed_form"]["state"] == "glass_amorphous"


def test_wetzel_model_tables_and_uncertainties_are_typed_first_class():
    """The six Wetzel model tables are retyped on SUPERSEDING rows (PARENT RULE,
    b-483): the parents stay byte-identical rate_series containers and each is
    superseded by a gibbs_table model row; the Table 3 printed uncertainties
    live first-class on the superseding row. No corrections entry may claim a
    parent change that is not applied."""
    doc = load_cached_safe_yaml(
        (EXTRACTS / "kems-011-wetzel-gail-2013.yaml").read_text(encoding="utf-8")
    )
    observations = doc["species"]["SiO"]["observations"]
    by_id = {o["observation_id"]: o for o in observations}
    old_note = (
        "Tabular model payload in the existing rate_series container; not a "
        "measured rate or thermodynamic table. Empty printed cells omitted. "
        "ASCII scientific notation preserves printed values without unit conversion."
    )
    for table in range(1, 7):
        parent_id = f"wetzel_gail_2013_table{table}_quoted_model"
        parent = by_id[parent_id]
        assert parent["type"] == "rate_series"
        assert parent["values"]["note"] == old_note
        children = [o for o in observations if o.get("supersedes") == parent_id]
        assert len(children) == 1, parent_id
        child = children[0]
        assert child["type"] == "gibbs_table"
        assert child["class"] == "model"
        assert child["values"]["method_class"] == "model_derived"
        assert child["values"]["admission_status"] == "model_output_not_measurement"
    table3_child = next(
        o for o in observations
        if o.get("supersedes") == "wetzel_gail_2013_table3_quoted_model"
    )
    assert "uncertainty" in table3_child["values"]
    assert table3_child["values"]["uncertainty"]["rows"]
    for correction in doc.get("corrections") or []:
        assert not (
            correction["observation_id"].startswith("wetzel_gail_2013_table")
            and correction["observation_id"].endswith("_quoted_model")
        ), "stale correction claims an unapplied parent change"

def test_recovered_qualitative_sequences_cannot_become_numeric_rates():
    hashimoto_doc = load_cached_safe_yaml(
        (EXTRACTS / "kems-015-hashimoto-1983.yaml").read_text()
    )
    ca_ids = {
        row["observation_id"]
        for row in hashimoto_doc["species"]["Ca"]["observations"]
    }
    assert {
        "hashimoto_1983_cao_al2o3_residue_enrichment",
        "hashimoto_1983_stage_iv_cao_relative_volatility",
    } <= ca_ids

    richter = _repo_observation(
        "kems-010-richter-2007.yaml", "richter_2007_ca_non_loss_until_mg_exhausted"
    )
    ordering = _repo_observation(
        "kems-015-hashimoto-1983.yaml",
        "hashimoto_1983_fcmas_qualitative_volatility_order",
    )
    ratio = _repo_observation(
        "kems-015-hashimoto-1983.yaml",
        "hashimoto_1983_stage_iv_cao_relative_volatility",
    )
    assert richter["values"]["semantics"] == "bound_not_point_ordering"
    assert (
        richter["values"]["numeric_rate_status"]
        == "not_reported_qualitative_bound_only"
    )
    assert ordering["values"]["order_tiers"] == [["Fe"], ["Mg", "Si"], ["Ca"], ["Al"]]
    assert ordering["values"]["numeric_rate_status"] == "not_reported_do_not_infer"
    assert ratio["values"]["relative_volatility_approx"] == pytest.approx(1.0 / 3.0)
    assert ratio["values"]["numeric_rate_status"] == "ratio_only_not_species_rate"


def test_stolyarova_wilson_numbers_are_gibbs_model_parameters_only():
    extract = load_cached_safe_yaml(
        (EXTRACTS / "kems-016-stolyarova-1992.yaml").read_text()
    )
    observation = next(
        context
        for species in extract["species"].values()
        for context in species.get("context", [])
        if context["observation_id"]
        == "stolyarova_1992_binary_wilson_model_parameters_table2"
    )
    al_si = next(
        row for row in observation["values"]["parameters"]
        if row["system"] == "Al2O3-SiO2"
    )
    assert observation["type"] == "printed_table_context"
    assert observation["values"]["evidence_class"] == "thermodynamic_model_parameter"
    assert observation["values"]["activity_pin_eligible"] is False
    assert al_si["l210"] == 316.3


def test_stolyarova_pressure_identities_survive_migration(tmp_path: Path):
    from tests.battery.test_migrate import _migrate_real_extract
    from simulator.battery.enums import NoticeKind

    atomic_source = _repo_observation(
        "kems-053-stolyarova-1991.yaml",
        "stolyarova_1991_o_atomic_partial_pressure_1933k_equilibrium",
    )
    # d-342: Table Ib does not print an m/z 16 ion current corrected for
    # O2 fragmentation. The column is calculated from equilibrium (1).
    assert atomic_source["values"]["method_class"] == "quoted_attributed"
    assert atomic_source["values"]["evidence_class"] == "quoted_attributed"
    assert atomic_source["values"]["attribution"] == (
        "Authors' atomic-oxygen pressure reduction from KEMS measurements using the printed equilibrium relation (1); WO2 and WO3 inputs are not tabulated."
    )
    assert atomic_source["reaction_as_printed"] == "(WO3)(g) = (WO2)(g) + (O)(g)"
    assert "reservoir" not in atomic_source
    assert "reservoir_formula" not in atomic_source

    figure_source = _repo_observation(
        "kems-053-stolyarova-1991.yaml",
        "stolyarova_1991_o2_pressure_fig4",
    )
    assert figure_source["values"]["calculation_method"] == "Eq. [15]"
    assert figure_source["values"]["admission_status"] == "figure_only"
    assert figure_source["values"]["status"] == "typed_refusal"
    assert "[15]" in figure_source["derivation"]["relation"]
    assert "reaction" not in figure_source
    assert "reaction_as_printed" not in figure_source

    result = _migrate_real_extract(
        tmp_path, "kems-053-stolyarova-1991.yaml"
    )
    source = "kems-053-stolyarova-1991"
    stolyarova_benches = [
        bench for bench in result.benches.values()
        if bench.id.endswith("::bench::stolyarova-kems")
    ]
    assert len(stolyarova_benches) == 1
    cell = stolyarova_benches[0].cell_material_and_liner
    assert cell is not None and cell.state.is_value
    assert cell.state.value == "tungsten"
    assert cell.locator.published_page == 3710
    assert cell.locator.section == "Experimental"
    atomic_rows = [
        observation
        for observation in result.observations.values()
        if observation.source_id == source
        and observation.observation_id.startswith(
            f"{source}::stolyarova_1991_o_atomic_partial_pressure_1933k_equilibrium::"
        )
    ]
    figure_rows = [
        observation
        for observation in result.observations.values()
        if observation.source_id == source
        and observation.observation_id.startswith(
            f"{source}::stolyarova_1991_o2_pressure_fig4::"
        )
    ]
    cao_rows = [
        observation
        for observation in result.observations.values()
        if observation.source_id == source
        and observation.observation_id.startswith(
            f"{source}::stolyarova_1991_cao_partial_pressure"
        )
    ]
    assert len(atomic_rows) == 9
    assert len(figure_rows) == 8
    assert len(cao_rows) == 22
    assert sum("complete_evaporation" in row.observation_id for row in cao_rows) == 11
    assert sum("ion_comparison" in row.observation_id for row in cao_rows) == 11
    for observation in cao_rows:
        flags = [
            notice for notice in observation.notices
            if notice.kind is NoticeKind.SOURCE_DISAGREEMENT
        ]
        assert len(flags) == 1
        assert flags[0].reason.startswith("source_internally_inconsistent:")
        assert "3.70 dex below the printed value" in flags[0].reason
        assert "141 kJ/mol" in flags[0].reason
        assert observation.value.point is not None
        assert observation.admission.status.value == "admitted"

    for observation in atomic_rows:
        reaction = observation.identity.reaction
        assert reaction is not None and reaction.is_value
        assert [
            (term.species.formula, term.species.phase.value, str(term.coefficient))
            for term in reaction.value.terms
        ] == [("WO3", "g", "-1"), ("WO2", "g", "1"), ("O", "g", "1")]
        reservoir = observation.identity.reservoir
        assert reservoir is not None and reservoir.is_unknown

    for observation in figure_rows:
        reaction = observation.identity.reaction
        assert reaction is not None and reaction.is_unknown
        assert observation.admission.status.value == "rejected"


def test_stolyarova_printed_binary_compositions_survive_migration(tmp_path: Path):
    """Suppose my change is wrong in the way that matters most — what shows it?

    Removing one structured row composition must reduce the typed-row census;
    digitized-only Figure 3 and Figure 4 points must remain composition-unknown.
    """
    from tests.battery.test_migrate import _migrate_real_extract

    rows = _repo_point_rows("kems-053-stolyarova-1991.yaml")
    activity_source = {
        observation["observation_id"]: observation["standard_state"]
        for observation, _row in rows
        if observation.get("values", {}).get("quantity") == "activity"
    }
    assert len(activity_source) == 6
    assert all(
        "p. 3711" in standard_state and "not stated" in standard_state
        for standard_state in activity_source.values()
    )
    typed_source = [
        (observation, row)
        for observation, row in rows
        if "composition" in (row.get("point_conditions") or {})
    ]
    assert len(typed_source) == 130
    for observation, row in typed_source:
        composition = row["point_conditions"]["composition"]
        value = composition["state"]["value"]
        assert value["basis"] == "printed_mole_fraction"
        assert value["amount_basis"] == "mole_fraction"
        assert len(value["components"]) == 2
        assert "documented complement" in composition["locator"]["note"]
        assert "not printed" in composition["locator"]["note"]
        assert composition["locator"].get("table") in {"Ia", "Ib", "IIa", "IIb"}

    figure_rows = [
        row
        for observation, row in rows
        if observation["observation_id"]
        in {
            "stolyarova_1991_gibbs_integral_energy_fig3",
            "stolyarova_1991_o2_pressure_fig4",
        }
    ]
    assert figure_rows
    assert all("composition" not in (row.get("point_conditions") or {}) for row in figure_rows)

    result = _migrate_real_extract(tmp_path, "kems-053-stolyarova-1991.yaml")
    typed_migrated = [
        observation
        for observation in result.observations.values()
        if observation.source_id == "kems-053-stolyarova-1991"
        and (observation.point_conditions or {}).get("composition") is not None
        and observation.point_conditions["composition"].state.is_value
    ]
    assert len(typed_migrated) == 130
    assert all(
        observation.point_conditions["composition"].state.value.amount_basis.value
        == "mole_fraction"
        for observation in typed_migrated
    )
    from simulator.battery.identity import quantity_token

    activity_migrated = []
    for observation in result.observations.values():
        token = quantity_token(observation.identity)
        if (
            observation.source_id == "kems-053-stolyarova-1991"
            and token is not None
            and token.value == "activity"
        ):
            activity_migrated.append(observation)
    assert len(activity_migrated) == 54
    assert all(
        observation.identity.reference_state is not None
        and observation.identity.reference_state.is_unknown
        for observation in activity_migrated
    )


def test_allibert_printed_binary_compositions_survive_migration(tmp_path: Path):
    from tests.battery.test_migrate import _migrate_real_extract

    rows = _repo_point_rows("kems-051-allibert-1981.yaml")
    activity_source = {
        observation["observation_id"]: observation["standard_state"]
        for observation, _row in rows
        if observation.get("values", {}).get("quantity") == "activity"
    }
    assert len(activity_source) == 5
    assert all(
        "p. 309" in standard_state and "solid " in standard_state
        for standard_state in activity_source.values()
    )
    typed_source = [
        (observation, row)
        for observation, row in rows
        if "composition" in (row.get("point_conditions") or {})
    ]
    # Seven Fig. 2 points now carry their axis-mapped composition (b-726).
    assert len(typed_source) == 83
    fig2_source = [
        (observation, row)
        for observation, row in typed_source
        if row["point_conditions"]["composition"]["locator"].get("figure") == "2"
    ]
    assert len(fig2_source) == 7
    for observation, row in typed_source:
        composition = row["point_conditions"]["composition"]
        value = composition["state"]["value"]
        assert value["basis"] == "printed_mole_fraction"
        assert value["amount_basis"] == "mole_fraction"
        assert len(value["components"]) == 2
        if composition["locator"].get("figure") == "2":
            assert "horizontal axis" in composition["locator"]["note"]
            assert "binary complement x(CaO)" in composition["locator"]["note"]
        else:
            assert "documented complement" in composition["locator"]["note"]
            assert "not printed" in composition["locator"]["note"]
            assert composition["locator"].get("table") in {"II", "V"} or composition[
                "locator"
            ].get("figure") in {6, "6"}

    table2 = next(
        row
        for observation, row in rows
        if observation["observation_id"] == "allibert_1981_table2_cao_activity_kems"
    )
    assert table2["point_conditions"]["composition"]["state"]["value"]["components"] == [
        ["CaO", "0.645"],
        ["Al2O3", "0.355"],
    ]
    figure2_rows = [
        row
        for observation, row in rows
        if observation["observation_id"]
        == "allibert_1981_fig2_alumina_activity_gibbs_duhem"
    ]
    assert figure2_rows
    assert [
        row["point_conditions"]["composition"]["state"]["value"]["components"]
        for row in figure2_rows
    ] == [
        [["CaO", "0.8"], ["Al2O3", "0.2"]],
        [["CaO", "0.7"], ["Al2O3", "0.3"]],
        [["CaO", "0.6"], ["Al2O3", "0.4"]],
        [["CaO", "0.5"], ["Al2O3", "0.5"]],
        [["CaO", "0.4"], ["Al2O3", "0.6"]],
        [["CaO", "0.3"], ["Al2O3", "0.7"]],
        [["CaO", "0.2"], ["Al2O3", "0.8"]],
    ]

    result = _migrate_real_extract(tmp_path / "allibert-unlinked", "kems-051-allibert-1981.yaml")
    typed_migrated = [
        observation
        for observation in result.observations.values()
        if observation.source_id == "kems-051-allibert-1981"
        and (observation.point_conditions or {}).get("composition") is not None
        and observation.point_conditions["composition"].state.is_value
    ]
    assert len(typed_migrated) == 83
    assert all(
        observation.point_conditions["composition"].state.value.amount_basis.value
        == "mole_fraction"
        for observation in typed_migrated
    )
    from simulator.battery.enums import Phase
    from simulator.battery.identity import quantity_token
    from simulator.battery.records import phase_token

    activity_migrated = []
    for observation in result.observations.values():
        token = quantity_token(observation.identity)
        if (
            observation.source_id == "kems-051-allibert-1981"
            and token is not None
            and token.value == "activity"
        ):
            activity_migrated.append(observation)
    assert activity_migrated
    assert all(
            observation.identity.reference_state is not None
            and observation.identity.reference_state.is_value
            and phase_token(
                observation.identity.reference_state.value.endmember
            ) is Phase.CR
        for observation in activity_migrated
    )


def test_pretorius_starting_mixtures_reach_each_activity_observation(
    tmp_path: Path,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract
    from simulator.battery.enums import NoticeKind

    name = "pretorius-muan-1992-chromium-oxide-activities.yaml"
    doc = yaml.safe_load((EXTRACTS / name).read_text(encoding="utf-8"))
    rows = [
        row
        for block in doc["species"].values()
        for row in block["observations"]
        if row["type"] in {"activity", "activity_coefficient"}
    ]
    assert len(rows) == 317
    mapped = [
        row
        for row in rows
        if row["point_conditions"]["composition"]["state"]["tag"] == "value"
    ]
    unknown = [
        row
        for row in rows
        if row["point_conditions"]["composition"]["state"]["tag"] == "unknown"
    ]
    assert len(mapped) == 304
    assert len(unknown) == 13

    result = _migrate_real_extract(tmp_path, name, extract_doc=doc)
    assert result.validation is not None
    assert not result.validation.hard_issues
    activity_ids = {row["observation_id"] for row in rows}
    migrated = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in result.observations.values()
        if observation.source_id == doc["source_id"]
        and observation.observation_id.rsplit("::", 1)[-1] in activity_ids
    }
    assert set(migrated) == {row["observation_id"] for row in rows}

    for source_row in rows:
        observation = migrated[source_row["observation_id"]]
        temperature_c = Decimal(str(source_row["T_C"]))
        assert observation.identity.temperature_K.is_value
        assert observation.identity.temperature_K.value == (
            battery_migrate.celsius_to_kelvin(temperature_c)
        )
        source_temperature = source_row["point_conditions"]["temperature_C"]
        migrated_temperature = observation.point_conditions["temperature_C"]
        assert migrated_temperature.state.value == temperature_c
        assert migrated_temperature.locator is not None
        for field in ("page", "published_page", "pdf_page_index", "table"):
            if field in source_temperature["locator"]:
                assert getattr(migrated_temperature.locator, field) == (
                    source_temperature["locator"][field]
                )

        source_composition = source_row["point_conditions"]["composition"]
        migrated_composition = observation.point_conditions["composition"]
        assert migrated_composition.locator is not None
        assert migrated_composition.locator.page == 2
        assert migrated_composition.locator.published_page == 1365
        assert migrated_composition.locator.table == "I"
        if source_composition["state"]["tag"] == "value":
            assert (
                source_row["values"]["composition_role"]["value"]
                == "initial_charge_only"
            )
            printed_weights = {
                oxide: Decimal(amount)
                for oxide, amount in source_composition["state"]["value"][
                    "components"
                ].items()
            }
            expected = battery_migrate.wt_pct_to_mole_fraction(printed_weights)
            assert migrated_composition.state.is_value
            assert dict(migrated_composition.state.value.components) == dict(
                expected.components
            )
            assert observation.identity.composition is not None
            assert observation.identity.composition.is_value
            assert (
                observation.identity.composition.value.proxy_flag
                == "initial_charge_only"
            )
            assert any(
                notice.kind is NoticeKind.SOURCE_DISAGREEMENT
                for notice in observation.notices
            )
        else:
            assert migrated_composition.state.is_unknown
            assert "Table I (p. 1365)" in (migrated_composition.state.reason or "")




def test_allibert_printed_point_phases_are_typed_at_migration(tmp_path: Path):
    from decimal import Decimal
    from simulator.battery.enums import Phase
    from simulator.battery.identity import quantity_token
    from simulator.battery.migrate import _printed_point_phase_kind
    from tests.battery.test_migrate import _migrate_real_extract

    assert _printed_point_phase_kind("melt") == "liquid"
    assert _printed_point_phase_kind("CaO + melt") == "two_phase"
    assert _printed_point_phase_kind("melt + CaO") == "two_phase"
    assert (
        _printed_point_phase_kind(
            "liquid CaO-Al2O3 melt; final row is printed as CaO + melt"
        )
        is None
    )
    assert _printed_point_phase_kind("saturated vapour") is None

    result = _migrate_real_extract(tmp_path, "kems-051-allibert-1981.yaml")
    source = [
        observation
        for observation in result.observations.values()
        if observation.source_id == "kems-051-allibert-1981"
    ]
    liquid = [
        observation
        for observation in source
        if observation.identity.species.phase.is_value
        and observation.identity.species.phase.value is Phase.L
    ]
    two_phase = [
        observation
        for observation in source
        if observation.identity.species.phase.is_unknown
        and "bulk_composition_in_two_phase_region"
        in (observation.identity.species.phase.reason or "")
    ]
    assert len(liquid) == 14
    assert len(two_phase) == 2
    assert {observation.identity.species.formula for observation in two_phase} == {
        "CaO",
        "Al2O3",
    }
    marker = "two_phase_bulk_composition_not_liquid_composition"
    assert all(
        any(notice.band == marker for notice in observation.notices)
        for observation in two_phase
    )
    assert all(
        observation.identity.composition is not None
        and observation.identity.composition.is_value
        and any(
            name == "CaO" and amount == Decimal("0.8")
            for name, amount in observation.identity.composition.value.components
        )
        for observation in two_phase
    )
    assert all(
        str(getattr(observation.locator, "table", None)) == "II"
        and quantity_token(observation.identity) is not None
        and quantity_token(observation.identity).value == "activity"
        for observation in liquid
    )


def test_spinel_activities_get_solid_phase_but_bulk_residues_stay_unknown():
    from simulator.battery.enums import Phase

    migrator = battery_migrate.Migrator(REPO_ROOT)
    migrator._migrate_extract(
        EXTRACTS / "shornikov-2018-spinel-solid-solutions.yaml"
    )
    migrator._migrate_extract(
        EXTRACTS / "shimaoka-nakamura-1989-nipr2-252.yaml"
    )

    spinel = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == "shornikov-2018-spinel-solid-solutions"
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value.value == "activity"
    ]
    assert len(spinel) == 60
    assert all(
        observation.identity.species.phase.is_value
        and observation.identity.species.phase.value is Phase.CR
        for observation in spinel
    )

    shimaoka = [
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == "shimaoka-nakamura-1989-nipr2-252"
    ]
    assert len(shimaoka) == 12
    # Table 2 reports bulk run-product Na; it does not identify those values
    # as melt compositions (pp. 258, 260), so their phase remains unknown.
    assert all(
        observation.identity.species.phase.is_unknown
        and observation.identity.species.phase.reason
        == "phase string 'quenched_partial_melt_run_product' is not in the closed automatic map"
        for observation in shimaoka
    )


def test_halwax_pure_solid_formation_enthalpies_are_symmetric():
    expected = {
        "halwax_2024_cao_third_law_formation_enthalpy": (-624.5, 3.5, "CaO(s)"),
        "halwax_2024_mgo_third_law_formation_enthalpy": (-598.0, 10.0, "MgO(s)"),
    }
    for observation_id, (value, uncertainty, phase) in expected.items():
        observation = _repo_observation("kems-031-halwax-2024.yaml", observation_id)
        assert observation["type"] == "gibbs_table"
        assert observation["condensed_form"]["state"] == "crystalline"
        assert observation["values"]["condensed_phase"] == phase
        assert observation["values"]["delta_f_H_kJ_mol"] == value
        assert observation["uncertainty"]["delta_f_H_kJ_mol"] == uncertainty
        assert observation["values"]["melt_activity_applicability"] == "excluded"
        assert observation["values"]["activity_pin_eligible"] is False


def _assert_halwax_figure_only_pressure_transcription(doc: dict) -> None:
    """Pin Halwax's six isothermal observations and their source locators."""
    expected = {
        "Ca": ("cao-series", "Ca(g)", "pure CaO(s)", 2077.0),
        "O": ("cao-series", "O(g)", "pure CaO(s)", 2077.0),
        "O2": ("cao-series", "O2(g)", "pure CaO(s)", 2077.0),
        "Mg": ("mgo-series", "Mg(g)", "pure MgO(s)", 1926.0),
    }
    pressure_rows = [
        (species, row)
        for species in ("Ca", "Mg")
        for row in doc["species"][species]["observations"]
        if row["type"] == "partial_pressure"
    ]
    assert len(pressure_rows) == 6
    rows = {row["observation_id"]: (species, row) for species, row in pressure_rows}
    assert len(rows) == 6
    expected_rows = {
        ("Ca", "Ca(g)"): expected["Ca"],
        ("Ca", "O(g)"): expected["O"],
        ("Ca", "O2(g)"): expected["O2"],
        ("Mg", "Mg(g)"): expected["Mg"],
        ("Mg", "O(g)"): ("mgo-series", "O(g)", "pure MgO(s)", 1926.0),
        ("Mg", "O2(g)"): ("mgo-series", "O2(g)", "pure MgO(s)", 1926.0),
    }
    restored_ids = {
        "halwax_2024_cao_isothermal_o2_pressure_figure_only": ("O2(g)", "O2", "pure CaO(s)"),
        "halwax_2024_cao_isothermal_o_pressure_figure_only": ("O(g)", "O", "pure CaO(s)"),
        "halwax_2024_mgo_isothermal_mg_pressure_figure_only": ("Mg(g)", "Mg", "pure MgO(s)"),
        "halwax_2024_mgo_isothermal_o2_pressure_figure_only": ("O2(g)", "O2", "pure MgO(s)"),
    }
    legacy_ids = {
        ("Ca", "Ca(g)"): "halwax_2024_cao_isothermal_ca_pressure_figure_only",
        ("Mg", "O(g)"): "halwax_2024_mgo_isothermal_o_pressure_figure_only",
    }
    assert set(rows) == set(restored_ids) | set(legacy_ids.values())
    for observation_id, (gas_species, formula, condensed_phase) in restored_ids.items():
        species, row = rows[observation_id]
        temperature = 2077.0 if species == "Ca" else 1926.0
        values = row["values"]
        assert values["quantity"] == "partial_pressure"
        assert values.get("gas_species") == gas_species
        assert values.get("formula") == formula
        assert values.get("condensed_phase") == condensed_phase
        assert row["T_range_K"] == [temperature, temperature]
        assert row["locator"]["page"] == 6
        assert row["locator"]["published_page"] == 826
        assert row["locator"]["pdf_page_index"] == 5
        assert row["locator"]["figure"] == "7"
        assert row["values"]["admission_status"] == "figure_only"
        assert row["values"]["caption"] == "Fig. 7—Isothermal measurement of CaO and MgO."
        assert "points" not in values
        assert "temperature_K" not in values
        assert "partial_pressure_pa" not in values
    for key, observation_id in legacy_ids.items():
        assert (rows[observation_id][0], rows[observation_id][1]["values"]["gas_species"]) == key
    for (species, gas_species), observation_id in legacy_ids.items():
        experiment, gas, oxide, temperature = expected_rows[(species, gas_species)]
        row = rows[observation_id][1]
        values = row["values"]
        assert row["experiment"] == experiment
        assert gas == gas_species
        assert values["condensed_phase"] == oxide
        assert row["T_range_K"] == [temperature, temperature]
        assert values["evidence_class"] == "figure_only"
        assert row["locator"] == {
            "page": 6,
            "published_page": 826,
            "pdf_page_index": 5,
            "figure": "7",
            "note": row["locator"]["note"],
        }
        panel = "upper" if species == "Ca" else "lower"
        assert row["locator"]["note"] == f"d-129; {panel} panel"
        assert row["units"] == "p_i [Pa] versus Time [h]"
        assert values["admission_status"] == "figure_only"
        assert values["caption"] == "Fig. 7—Isothermal measurement of CaO and MgO."
        assert values["note"].endswith("Not digitised.")
        assert "points" not in values
        assert "temperature_K" not in values
        assert "partial_pressure_pa" not in values

    geometry = next(
        row["values"]
        for species in doc["species"].values()
        for row in species["observations"]
        if "polythermal_pressure_figures" in row.get("values", {})
    )
    assert [
        (figure["figure"], figure["locator"])
        for figure in geometry["polythermal_pressure_figures"]
    ] == [
        ("8", {"page": 7, "published_page": 827, "pdf_page_index": 6}),
        ("9", {"page": 7, "published_page": 827, "pdf_page_index": 6}),
        ("10", {"page": 7, "published_page": 827, "pdf_page_index": 6}),
        ("11", {"page": 7, "published_page": 827, "pdf_page_index": 6}),
        ("12", {"page": 8, "published_page": 828, "pdf_page_index": 7}),
        ("13", {"page": 8, "published_page": 828, "pdf_page_index": 7}),
    ]

    cross_sections = next(
        row for row in doc["species"]["CaO"]["observations"]
        if row["observation_id"] == "halwax_2024_table_iii_ionization_cross_sections"
    )
    assert cross_sections["locator"]["page"] == 6
    assert cross_sections["locator"]["published_page"] == 826
    assert cross_sections["locator"]["pdf_page_index"] == 5
    cross_sections = cross_sections["values"]
    assert cross_sections["pressure_equation_locator"] == {
        "page": 4, "published_page": 824, "pdf_page_index": 3, "equation": "1"
    }
    assert cross_sections["oxygen_molecular_cross_section_equation_locator"] == {
        "page": 6, "published_page": 826, "pdf_page_index": 5, "equation": "12"
    }
    for species in ("CaO", "MgO"):
        table_i = next(
            row for row in doc["species"][species]["observations"]
            if row["observation_id"].endswith(
                "table_i_" + species.lower() + "_sample_masses"
            )
        )
        assert table_i["locator"]["page"] == 5
        assert table_i["locator"]["pdf_page_index"] == 4
        assert all(
            item["locator"] == {"page": 5, "published_page": 825, "table": "I", "pdf_page_index": 4}
            for item in table_i["values"]["series"]
        )
    ni = next(
        row for row in doc["species"]["Ni"]["observations"]
        if row["observation_id"] == "halwax_2024_table_ii_ni_sublimation_this_study"
    )
    assert ni["locator"]["page"] == 6
    assert ni["locator"]["pdf_page_index"] == 5
    assert ni["uncertainty"]["locator"] == {
        "page": 6, "published_page": 826, "pdf_page_index": 5, "table": "II"
    }
    assert ni["values"]["pressure_calibration_factor"] == 7.6414e-9
    factor_pin = next(
        sample for sample in doc["fidelity_samples"]
        if sample.get("path", "").endswith("pressure_calibration_factor_as_printed")
    )
    assert factor_pin["value"] == "7.6414·10⁻⁹"
    assert factor_pin["locator"]["page"] == 6
    assert factor_pin["locator"]["pdf_page_index"] == 5


def test_halwax_isothermal_pressures_are_pinned_to_pdf_figures_and_identities():
    """Page 826 Fig. 7 pressure identities and pages 827–828 figures 8–13."""
    path = EXTRACTS / "kems-031-halwax-2024.yaml"
    doc = yaml.safe_load(path.read_text())
    _assert_halwax_figure_only_pressure_transcription(doc)

    # Prove the primary row set, Ca temperature, and numeric calibration are guarded.
    deleted = copy.deepcopy(doc)
    for species in ("Ca", "Mg"):
        deleted["species"][species]["observations"] = [
            row for row in deleted["species"][species]["observations"]
            if row["type"] != "partial_pressure"
        ]
    with pytest.raises(AssertionError):
        _assert_halwax_figure_only_pressure_transcription(deleted)

    wrong_temperature = copy.deepcopy(doc)
    ca_row = next(
        row for row in wrong_temperature["species"]["Ca"]["observations"]
        if row["type"] == "partial_pressure"
    )
    ca_row["values"]["temperature_K"] = 1926.0
    with pytest.raises(AssertionError):
        _assert_halwax_figure_only_pressure_transcription(wrong_temperature)

    wrong_factor = copy.deepcopy(doc)
    ni_row = next(
        row for row in wrong_factor["species"]["Ni"]["observations"]
        if row["observation_id"] == "halwax_2024_table_ii_ni_sublimation_this_study"
    )
    ni_row["values"]["pressure_calibration_factor"] = 7.6414e-8
    with pytest.raises(AssertionError):
        _assert_halwax_figure_only_pressure_transcription(wrong_factor)

    null_points = copy.deepcopy(doc)
    o2_row = next(
        row for row in null_points["species"]["Ca"]["observations"]
        if row["observation_id"] == "halwax_2024_cao_isothermal_o2_pressure_figure_only"
    )
    o2_row["values"]["points"] = []
    with pytest.raises(AssertionError):
        _assert_halwax_figure_only_pressure_transcription(null_points)

    missing_gas = copy.deepcopy(doc)
    o2_row = next(
        row for row in missing_gas["species"]["Ca"]["observations"]
        if row["observation_id"] == "halwax_2024_cao_isothermal_o2_pressure_figure_only"
    )
    del o2_row["values"]["gas_species"]
    with pytest.raises(AssertionError):
        _assert_halwax_figure_only_pressure_transcription(missing_gas)


def test_source_priority_file_present_and_valid():
    errs = vle.validate_source_priority_file()
    assert errs == []
    doc = load_cached_safe_yaml((EXTRACTS / "_source_priority.yaml").read_text())
    for fam in vle.OBSERVATION_TYPES:
        assert fam in doc["source_priority"]
        assert doc["source_priority"][fam], f"empty family {fam}"


def test_source_priority_refuses_empty_family(tmp_path: Path):
    p = tmp_path / "_source_priority.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_extract_source_priority.v1",
                "source_priority": {
                    "alpha": [],
                    "psat_series": ["x"],
                    "gibbs_table": ["x"],
                    "activity_coefficient": ["x"],
                    "rate_series": ["x"],
                    "transition_point": ["x"],
                },
            }
        ),
        encoding="utf-8",
    )
    errs = vle.validate_source_priority_file(p)
    assert any("alpha" in e and "non-empty" in e for e in errs)


# ---------------------------------------------------------------------------
# extract_merge
# ---------------------------------------------------------------------------


def test_disagreement_dex_ratio():
    dex = em.disagreement_dex([1.0, 100.0])
    assert dex == pytest.approx(2.0)


def test_disagreement_dex_single_is_none():
    """Null-hypothesis (P1): singleton groups used to receive non-null dex."""
    assert em.disagreement_dex([1.0]) is None
    assert em.disagreement_dex([]) is None


def test_disagreement_dex_no_linear_span_invent():
    """Null-hypothesis (P1): non-positive spreads used to become log10(|Δ|)."""
    assert em.disagreement_dex([-5.0, 3.0]) is None
    assert em.disagreement_dex([0.0, 0.0]) is None


def test_comparable_scalar_not_cross_unit_bag():
    """Null-hypothesis (P1): CEA row with MW+ΔfH+P° must not yield a bag dex scalar set."""
    values = {
        "molecular_weight_g_per_mol": 26.98,
        "delta_f_H_298_15_J_per_mol": 330000.0,
        "reference_pressure_Pa": 100000.0,
    }
    # gibbs prefers delta_f_H — one scalar, not three
    sc = em.comparable_scalar(values, "gibbs_table")
    assert sc == pytest.approx(330000.0)


def test_by_species_retains_competitors_and_marks_winner(tmp_extracts: Path):
    a = _minimal_extract()
    b = _minimal_extract()
    b["source_id"] = "other-source"
    b["species"]["Fe"]["observations"][0]["observation_id"] = "fe_alpha_other"
    b["species"]["Fe"]["observations"][0]["values"] = {"alpha": 0.02}
    b["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_other].values.alpha",
            "value": 0.02,
            "note": "other",
            "locator": {"page": 1},
        }
    ]
    _write_extract(tmp_extracts, a)
    _write_extract(tmp_extracts, b)

    extracts = em.load_extracts(tmp_extracts, require_valid=True)
    priority = em.load_source_priority(tmp_extracts / "_source_priority.yaml")
    view = em.build_by_species(extracts, source_priority=priority)

    fe = view["species"]["Fe"]
    assert len(fe["observations"]) == 2
    winners = [o for o in fe["observations"] if o.get("is_priority_winner")]
    assert len(winners) == 1
    # priority list is [other-source, fixture-source] — non-lexical
    assert winners[0]["source_id"] == "other-source"

    groups = fe["observable_groups"]
    assert len(groups) == 1
    dex = groups[0]["disagreement_dex"]
    assert dex is not None
    assert dex == pytest.approx(math.log10(0.24 / 0.02))


def test_unlisted_source_cannot_win_lexically(tmp_extracts: Path):
    """Null-hypothesis (P1 VALUE-PRECEDENCE fail-open): unlisted → lexical winner."""
    a = _minimal_extract()
    a["source_id"] = "zzz-unlisted"
    a["species"]["Fe"]["observations"][0]["observation_id"] = "fe_z"
    b = _minimal_extract()
    b["source_id"] = "aaa-unlisted"
    b["species"]["Fe"]["observations"][0]["observation_id"] = "fe_a"
    b["species"]["Fe"]["observations"][0]["values"] = {"alpha": 0.01}
    b["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_a].values.alpha",
            "value": 0.01,
            "note": "n",
            "locator": {"page": 1},
        }
    ]
    a["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_z].values.alpha",
            "value": 0.24,
            "note": "n",
            "locator": {"page": 1},
        }
    ]
    _write_extract(tmp_extracts, a)
    _write_extract(tmp_extracts, b)
    extracts = em.load_extracts(tmp_extracts, require_valid=True)
    priority = em.load_source_priority(tmp_extracts / "_source_priority.yaml")
    view = em.build_by_species(extracts, source_priority=priority)
    winners = [o for o in view["species"]["Fe"]["observations"] if o.get("is_priority_winner")]
    assert winners == []  # neither listed in alpha priority


def test_empty_payload_cannot_win(tmp_extracts: Path):
    """Null-hypothesis (P1): empty Ga2O-like row outranked populated competitor."""
    empty = _minimal_extract()
    empty["source_id"] = "other-source"  # higher priority
    empty["species"]["Fe"]["observations"][0]["observation_id"] = "fe_empty"
    # Bypass validator for this unit: inject empty after load path via build direct
    empty["species"]["Fe"]["observations"][0]["values"] = {"alpha": None, "note": None}
    # actually null-only leaves fail _has_payload_leaf if all null
    empty["species"]["Fe"]["observations"][0]["values"] = {}
    # Build without validator
    populated = _minimal_extract()
    populated["source_id"] = "fixture-source"
    extracts = [empty, populated]
    priority = em.load_source_priority(tmp_extracts / "_source_priority.yaml")
    view = em.build_by_species(extracts, source_priority=priority)
    winners = [o for o in view["species"]["Fe"]["observations"] if o.get("is_priority_winner")]
    assert len(winners) == 1
    assert winners[0]["source_id"] == "fixture-source"
    assert winners[0]["values"] == {"alpha": 0.24}


def test_regime_difference_not_merged_as_one_conflict(tmp_extracts: Path):
    a = _minimal_extract()
    b = _minimal_extract()
    b["source_id"] = "other-source"
    b["species"]["Fe"]["observations"][0]["observation_id"] = "fe_alpha_kems"
    b["species"]["Fe"]["observations"][0]["regime"] = "kems_effusion"
    b["species"]["Fe"]["observations"][0]["values"] = {"alpha": 0.02}
    b["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_kems].values.alpha",
            "value": 0.02,
            "note": "n",
            "locator": {"page": 1},
        }
    ]
    _write_extract(tmp_extracts, a)
    _write_extract(tmp_extracts, b)

    extracts = em.load_extracts(tmp_extracts, require_valid=True)
    view = em.build_by_species(extracts)
    groups = view["species"]["Fe"]["observable_groups"]
    assert len(groups) == 2  # different regimes → separate groups


def test_phase_and_property_split_observables(tmp_extracts: Path):
    """Null-hypothesis (P1-M1): (type, regime) only mixed mp+bp / gas+solid."""
    a = _minimal_extract()
    a["species"]["Fe"]["observations"] = [
        {
            "observation_id": "fe_mp",
            "type": "transition_point",
            "locator": {"page": 1},
            "units": "K",
            "phase": "solid_liquid",
            "values": {"property": "melting_point", "T_K": 1809.0},
        },
        {
            "observation_id": "fe_bp",
            "type": "transition_point",
            "locator": {"page": 1},
            "units": "K",
            "phase": "liquid_gas",
            "values": {"property": "boiling_point", "T_K": 3134.0},
        },
    ]
    a["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_mp].values.T_K",
            "value": 1809.0,
            "note": "n",
            "locator": {"page": 1},
        }
    ]
    _write_extract(tmp_extracts, a)
    extracts = em.load_extracts(tmp_extracts, require_valid=True)
    view = em.build_by_species(
        extracts, source_priority=em.load_source_priority(tmp_extracts / "_source_priority.yaml")
    )
    groups = view["species"]["Fe"]["observable_groups"]
    assert len(groups) == 2
    assert all(g.get("disagreement_dex") is None for g in groups)


def test_uncertainty_propagated_to_by_species(tmp_extracts: Path):
    """Owner 2026-08-02: uncertainty is first-class; merge propagates verbatim."""
    a = _minimal_extract()
    _write_extract(tmp_extracts, a)
    extracts = em.load_extracts(tmp_extracts, require_valid=True)
    view = em.build_by_species(
        extracts, source_priority=em.load_source_priority(tmp_extracts / "_source_priority.yaml")
    )
    obs = view["species"]["Fe"]["observations"][0]
    assert obs["uncertainty"] == {"note": "fixture ±10% band", "relative": 0.1}
    group = view["species"]["Fe"]["observable_groups"][0]
    assert group["winner_uncertainty"] == obs["uncertainty"]
    assert group["uncertainties"]
    assert group["uncertainties"][0]["uncertainty"]["relative"] == 0.1


def test_confidence_level_vocabulary_is_closed_and_optional() -> None:
    doc = _minimal_extract()
    observation = doc["species"]["Fe"]["observations"][0]
    assert vle.validate_extract_document(doc) == []

    observation["uncertainty"]["confidence_level"] = "one_sigma"
    assert vle.validate_extract_document(doc) == []

    observation["uncertainty"]["confidence_level"] = "one standard deviation"
    errors = vle.validate_extract_document(doc)
    assert any("uncertainty.confidence_level" in error for error in errors)


def test_consistency_report_auto_computes_disagreement(tmp_extracts: Path):
    """Owner 2026-08-02: computed disagreement_dex, no hand curation."""
    a = _minimal_extract()
    b = _minimal_extract()
    b["source_id"] = "other-source"
    b["species"]["Fe"]["observations"][0]["observation_id"] = "fe_other"
    b["species"]["Fe"]["observations"][0]["values"] = {"alpha": 0.02}
    b["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_other].values.alpha",
            "value": 0.02,
            "note": "n",
            "locator": {"page": 1},
        }
    ]
    _write_extract(tmp_extracts, a)
    _write_extract(tmp_extracts, b)
    extracts = em.load_extracts(tmp_extracts, require_valid=True)
    priority = em.load_source_priority(tmp_extracts / "_source_priority.yaml")
    report = em.build_consistency_report(extracts, source_priority=priority)
    assert report["kind"] == "cross_source_consistency"
    assert report["n_multi_source_groups"] >= 1
    assert report["n_with_disagreement_dex"] >= 1
    conflict = report["conflicts"][0]
    assert conflict["species_id"] == "Fe"
    assert conflict["disagreement_dex"] == pytest.approx(math.log10(0.24 / 0.02))
    assert "uncertainties" in conflict


def test_coverage_payload_aware(tmp_extracts: Path):
    """Null-hypothesis (P2-M2 / KM-M2): empty / pointer payloads counted as found.

    Empty observation lists and empty/null-only values report **empty**
    (species present, no usable datum), distinct from **absent** (species not
    listed on the source). Pending/pointer acquisition stubs also report empty.
    """
    a = _minimal_extract()
    # empty payload species via direct build (bypass validator)
    empty_doc = {
        "source_id": "empty-src",
        "species": {
            "As4O6": {
                "observations": [
                    {
                        "observation_id": "pending",
                        "type": "psat_series",
                        "values": {},
                    }
                ]
            },
            # Empty observation list: present but unusable → empty, not found.
            "Bi2O3": {"observations": []},
        },
    }
    # Structured pointer stub (quantity + planned T window) — no measured datum.
    pending_doc = {
        "source_id": "pending-as2o3-second-primary",
        "species": {
            "As4O6": {
                "observations": [
                    {
                        "observation_id": "anchor_As4O6_pure_Psat",
                        "type": "psat_series",
                        "locator": {
                            "record": "PENDING#As2O3_second_primary",
                            "note": "planned second primary",
                        },
                        "units": "as published",
                        "values": {
                            "quantity": "pure_Psat",
                            "T_range_K": [369, 730],
                            "phase": "solid_As2O3_arsenolite_to_As4O6_g",
                            "standard_state": "As4O6(g); condensed arsenolite",
                        },
                    }
                ]
            }
        },
    }
    # Explicit pointer semantics (real acquired source, pointer-only row).
    pointer_doc = {
        "source_id": "pointer-src",
        "species": {
            "NaCl": {
                "observations": [
                    {
                        "observation_id": "nacl_side",
                        "type": "gibbs_table",
                        "values": {
                            "role": "monomer_side",
                            "semantics": "pointer_to_dimer_equilibrium",
                        },
                    }
                ]
            }
        },
    }
    cov = em.build_coverage(
        [a, empty_doc, pending_doc, pointer_doc],
        manifest_ids=["Fe", "As4O6", "Bi2O3", "NaCl", "SiO"],
    )
    by_id = {r["species_id"]: r["sources"] for r in cov["rows"]}
    assert by_id["Fe"]["fixture-source"] == "found"
    # Empty values payload → empty (not found, not absent).
    assert by_id["As4O6"]["empty-src"] == "empty"
    # Empty observation list → empty, distinct from absent.
    assert by_id["Bi2O3"]["empty-src"] == "empty"
    assert by_id["Bi2O3"]["fixture-source"] == "absent"
    # Pending stub with structured pointer payload → empty, not found.
    assert by_id["As4O6"]["pending-as2o3-second-primary"] == "empty"
    # Explicit pointer semantics → empty.
    assert by_id["NaCl"]["pointer-src"] == "empty"
    # Species never listed on a source → absent.
    assert by_id["SiO"]["fixture-source"] == "absent"
    assert by_id["SiO"]["empty-src"] == "absent"
    assert cov["cells_empty"] >= 4


def test_coverage_found_absent(tmp_extracts: Path):
    a = _minimal_extract()
    _write_extract(tmp_extracts, a)
    extracts = em.load_extracts(tmp_extracts, require_valid=True)
    cov = em.build_coverage(extracts, manifest_ids=["Fe", "Na", "SiO"])
    assert cov["source_ids"] == ["fixture-source"]
    by_id = {r["species_id"]: r["sources"] for r in cov["rows"]}
    assert by_id["Fe"]["fixture-source"] == "found"
    assert by_id["Na"]["fixture-source"] == "absent"
    assert by_id["SiO"]["fixture-source"] == "absent"


@pytest.mark.nightly
def test_coverage_pending_stubs_not_found():
    """Null-hypothesis (KM-M2 STILL-OPEN): all 13 pending-* stubs report found.

    Pending acquisition stubs carry structured pointer payloads (quantity label
    + planned T_range_K) that pass ``_payload_present``; coverage must not
    overstate acquisition where acquisition is still pending.
    """
    extracts = em.load_extracts(EXTRACTS, require_valid=True)
    cov = em.build_coverage(extracts)
    pending_srcs = [s for s in cov["source_ids"] if str(s).startswith("pending-")]
    assert len(pending_srcs) == 13, f"expected 13 pending stubs, got {pending_srcs}"
    found_pending = [
        (row["species_id"], src, state)
        for row in cov["rows"]
        for src, state in row["sources"].items()
        if str(src).startswith("pending-") and state == "found"
    ]
    assert found_pending == [], f"pending stubs still report found: {found_pending}"
    # At least one pending cell is empty (species listed, no measured datum).
    empty_pending = [
        (row["species_id"], src)
        for row in cov["rows"]
        for src, state in row["sources"].items()
        if str(src).startswith("pending-") and state == "empty"
    ]
    assert len(empty_pending) == 13, empty_pending


def test_merge_cli_writes_and_uses_custom_priority(tmp_path: Path, tmp_extracts: Path):
    """Null-hypothesis (P2): custom extracts dir silently used repo-global priority."""
    a = _minimal_extract()
    b = _minimal_extract()
    b["source_id"] = "other-source"
    b["species"]["Fe"]["observations"][0]["observation_id"] = "fe_other"
    b["species"]["Fe"]["observations"][0]["values"] = {"alpha": 0.02}
    b["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_other].values.alpha",
            "value": 0.02,
            "note": "n",
            "locator": {"page": 1},
        }
    ]
    _write_extract(tmp_extracts, a)
    _write_extract(tmp_extracts, b)
    outdir = tmp_path / "out"
    rc = em.main(
        [
            "--by-species",
            "--coverage",
            "--consistency",
            "--outdir",
            str(outdir),
            "--extracts-dir",
            str(tmp_extracts),
        ]
    )
    assert rc == 0
    assert (outdir / "by_species.yaml").is_file()
    assert (outdir / "coverage.yaml").is_file()
    assert (outdir / "consistency.yaml").is_file()
    view = load_cached_safe_yaml((outdir / "by_species.yaml").read_text())
    winners = [
        o for o in view["species"]["Fe"]["observations"] if o.get("is_priority_winner")
    ]
    assert winners[0]["source_id"] == "other-source"  # custom priority, not lexical


def test_merge_refuses_invalid_extracts(tmp_extracts: Path):
    bad = _minimal_extract()
    bad["schema_version"] = "nope"
    _write_extract(tmp_extracts, bad)
    with pytest.raises(SystemExit):
        em.load_extracts(tmp_extracts, require_valid=True)


def _corpus_stems_including_aliases() -> set[str]:
    """Extract filename stems plus ``aliases:`` recorded on canonical extracts.

    One DOI = one source_id: a merged alias file is git-rm'd, but the pilot
    stem remains present as an alias on the surviving canonical extract.
    """
    present: set[str] = set()
    for path in vle.discover_extracts():
        present.add(path.stem)
        doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            continue
        aliases = doc.get("aliases") or []
        if isinstance(aliases, list):
            present.update(a for a in aliases if isinstance(a, str) and a)
    return present


def _assert_pilot_extract_count() -> list[Path]:
    """Keep the frozen pilot census covered without running the full merge."""
    files = vle.discover_extracts()
    policy = _fidelity_policy_doc()
    closed = set(policy["closed_set_source_ids"])
    present = _corpus_stems_including_aliases()
    assert len(closed) == 68  # frozen pilot census
    assert closed - RETIRED_DUPLICATE_SOURCE_IDS <= present
    assert RETIRED_DUPLICATE_SOURCE_IDS.isdisjoint({path.stem for path in files})
    assert len(files) >= 68  # live corpus may include t-509 OCR extracts
    return files


def test_pilot_extract_count_exact():
    """Pilot census (68) remains; live corpus may grow with post-policy extracts."""
    _assert_pilot_extract_count()


@pytest.mark.nightly
def test_pilot_extract_count_exact_and_merge_smoke():
    """Merge produces species + coverage + consistency over the full live set."""
    files = _assert_pilot_extract_count()
    extracts = em.load_extracts(require_valid=True)
    assert len(extracts) == len(files)
    view = em.build_by_species(extracts)
    assert "species" in view and len(view["species"]) >= 1
    if "Fe" in view["species"]:
        types = {o["type"] for o in view["species"]["Fe"]["observations"]}
        assert "alpha" in types or "gibbs_table" in types or "transition_point" in types
    cov = em.build_coverage(extracts)
    assert cov["source_count"] == len(files)
    assert cov["cells_found"] >= 1
    report = em.build_consistency_report(extracts)
    assert report["kind"] == "cross_source_consistency"
    assert "conflicts" in report

    # Golden pin the current merged output while allowing the live corpus to
    # grow with post-policy extracts. Update this snapshot when the 347-source
    # corpus changes intentionally.
    if len(files) == 347:
        merged_payload = json.dumps(
            {"by_species": view, "coverage": cov, "consistency": report},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
            default=lambda value: {
                "type": type(value).__qualname__, "value": str(value)
            },
        ).encode("utf-8")
        assert len(extracts) == 347
        assert len(view["species"]) == 1842
        assert sum(
            len(species.get("observations") or [])
            for species in view["species"].values()
        ) == 8881
        assert cov["source_count"] == 347
        assert cov["cells_found"] == 2875
        assert len(report["conflicts"]) == 10
        assert hashlib.sha256(merged_payload).hexdigest() == (
            "569b1af9d179b8009dc5626531be9ef7c87e29528779aa18c2cc2b64fcd6d76a"
        )


def test_extract_yaml_cache_copies_and_reloads_stat_changes(tmp_path: Path):
    path = tmp_path / "extract.yaml"
    path.write_text("value: 1\n", encoding="utf-8")

    misses_before = vle._load_extract_yaml_cached.cache_info().misses
    parsed = vle.load_extract_yaml(path)
    parsed["value"] = 9
    assert vle.load_extract_yaml(path) == {"value": 1}
    assert vle._load_extract_yaml_cached.cache_info().misses == misses_before + 1

    metadata = path.stat()
    path.write_text("value: 2\n", encoding="utf-8")
    os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000))
    assert path.stat().st_size == metadata.st_size
    assert vle.load_extract_yaml(path) == {"value": 2}
    assert vle._load_extract_yaml_cached.cache_info().misses == misses_before + 2


# ---------------------------------------------------------------------------
# Migrator fidelity pins (P1-F1 / F2 / F3 / Datz / CEA)
# ---------------------------------------------------------------------------


def test_alpha_form_retained_in_pilot_extracts():
    """Null-hypothesis (P1-F1): alpha_form dropped → null alphas for Wetzel/Richter."""
    w = load_cached_safe_yaml(
        (EXTRACTS / "wetzel-gail-2013-sio-arrhenius.yaml").read_text(encoding="utf-8")
    )
    form = w["species"]["SiO"]["observations"][0]["values"].get("alpha_form")
    assert form is not None
    assert form["A"] == pytest.approx(0.52)
    assert form["B_K"] == pytest.approx(3685.0)
    unc = w["species"]["SiO"]["observations"][0].get("uncertainty") or {}
    assert unc.get("uncertainty_envelope") == [0.003, 0.067]

    r = load_cached_safe_yaml((EXTRACTS / "richter-et-al-2007.yaml").read_text(encoding="utf-8"))
    assert r["source"]["year"] == 2007
    mg = r["species"]["Mg"]["observations"][0]["values"]["alpha_form"]
    assert mg["c0"] == pytest.approx(143.0)


def test_janaf_species_not_list_index_keys():
    """Null-hypothesis (P1-F2): PO rows keyed as tabulated_delta_fG_kJ_mol[0]."""
    j = load_cached_safe_yaml((EXTRACTS / "janaf-4th.yaml").read_text(encoding="utf-8"))
    assert "PO" in j["species"]
    assert not any("[" in k or k.startswith("tabulated_") for k in j["species"])
    po_obs = j["species"]["PO"]["observations"]
    tab = next(
        o
        for o in po_obs
        if "formation_tabulation" in str(o.get("observation_id"))
        or "tabulated_delta_fG" in str(o.get("values"))
    )
    assert tab["type"] == "gibbs_table"
    assert "tabulated_delta_fG_kJ_mol" in (tab.get("values") or {})
    assert tab["locator"].get("table") or tab["locator"].get("note")
    assert tab["locator"].get("note") != "{}"


def test_datz_recorded_disagreement_retained():
    """Null-hypothesis (P1): competing JANAF/WebBook observation dropped pre-merge."""
    d = load_cached_safe_yaml(
        (EXTRACTS / "datz-and-smith-1961.yaml").read_text(encoding="utf-8")
    )
    ids = [o["observation_id"] for o in d["species"]["Na2Cl2"]["observations"]]
    assert "Datz1961_TableII_Kd" in ids
    assert any("JANAF" in i or "Shomate" in i for i in ids)


def test_cea_source_ref_and_relative_provenance():
    """Null-hypothesis (P2): Ag source_ref_code truncated; absolute Dropbox path."""
    c = load_cached_safe_yaml((EXTRACTS / "nasa-cea-thermo.yaml").read_text(encoding="utf-8"))
    assert c["species"]["Ag"]["observations"][0]["values"]["source_ref_code"] == "g10/97"
    assert c["extraction"]["provenance_path"] == "raw/nasa-cea-thermo/nasa-cea-thermo.pdf"


def test_lh84_top_level_payloads_not_empty():
    """Null-hypothesis (P1-F3): top-level coefficients/points migrated as values:{}."""
    # Stull Se Antoine must not live under LH84 (wrong-source); coefficients retained
    # under nist-webbook or a dedicated extract.
    nist = load_cached_safe_yaml((EXTRACTS / "nist-webbook.yaml").read_text(encoding="utf-8"))
    # Se may be under Se_n_ladder
    found_coeff = False
    for sid, block in nist.get("species", {}).items():
        for obs in block.get("observations") or []:
            vals = obs.get("values") or {}
            if isinstance(vals, dict) and "coefficients" in vals:
                found_coeff = True
                coeffs = vals["coefficients"]
                assert coeffs  # non-empty
    assert found_coeff
    br = EXTRACTS / "behrens-rosenblatt-1972.yaml"
    assert br.is_file()
    br_doc = load_cached_safe_yaml(br.read_text(encoding="utf-8"))
    as4 = br_doc["species"]["As4O6"]["observations"][0]["values"]
    assert "coefficients" in as4
    assert as4["coefficients"].get("A") is not None or "A" in str(as4["coefficients"])

    lh = load_cached_safe_yaml(
        (EXTRACTS / "lamoreaux-hildenbrand-1984.yaml").read_text(encoding="utf-8")
    )
    for sid, block in lh["species"].items():
        for obs in block.get("observations") or []:
            assert obs.get("values"), f"empty values under LH84 {sid} {obs.get('observation_id')}"


def test_corr_payload_helper_merges_top_level():
    """Unit pin for P1-F3 payload collection."""
    corr = {
        "id": "x",
        "kind": "pure_component_antoine",
        "coefficients": {"A": 6.3, "B": 6500, "C": 80},
        "source": {"citation": "Stull"},
        "values": {},
    }
    payload = mig._corr_payload(corr)
    assert payload["coefficients"]["A"] == pytest.approx(6.3)


def test_every_extract_has_fidelity_sample():
    """Pilot corpus currently carries path-based pins; keep them as drift fuses.

    ENFORCED_FOR_NEW permits allowlisted extracts to omit samples, but the
    landed pilot set still has auto-migrated pins — assert they remain so a
    silent strip does not go unnoticed.
    """
    for path in vle.discover_extracts():
        doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
        if doc.get("schema_version") == vle.TABLE_SCHEMA_VERSION:
            continue  # Companion tables rely on fidelity samples in their parent extract.
        n_obs = sum(
            len(b.get("observations") or [])
            for b in (doc.get("species") or {}).values()
            if isinstance(b, dict)
        )
        if n_obs:
            assert doc.get("fidelity_samples"), f"{path.name} missing fidelity_samples"


def test_audit_mapping_fidelity_samples_match_canonical_extracts():
    """Keep every mapped printed pin bound to its canonical observation value."""
    audit_dir = EXTRACTS / "audits"
    mapping_paths = sorted(audit_dir.glob("*.mapping.yaml"))
    checked = 0
    for mapping_path in mapping_paths:
        source = mapping_path.read_text(encoding="utf-8")
        if not re.search(r"^fidelity_samples\s*:", source, flags=re.MULTILINE):
            continue
        mapping = load_cached_safe_yaml(source)
        samples = mapping.get("fidelity_samples") or []
        if not samples:
            continue
        source_id = mapping.get("source_id")
        assert isinstance(source_id, str) and source_id
        extract_path = EXTRACTS / f"{source_id}.yaml"
        assert extract_path.is_file(), f"missing canonical extract for {mapping_path.name}"
        extract = load_cached_safe_yaml(extract_path.read_text(encoding="utf-8"))
        candidate = copy.deepcopy(extract)
        candidate["fidelity_samples"] = [
            (
                {
                    key: value
                    for key, value in sample.items()
                    if key not in {"species", "observable", "observation_id"}
                }
                if sample.get("path")
                else sample
            )
            for sample in samples
        ]
        errors = vle.check_all_fidelity_samples_match(
            candidate, label=f"{mapping_path.name} -> {extract_path.name}"
        )
        assert errors == [], errors
        checked += 1
    assert checked > 0, "no audit mapping fidelity samples were checked"


def test_costa_jacobson_retained_sio_has_fidelity_sample(monkeypatch):
    """Run the landed-pilot sample-presence guard against this extract alone."""
    path = EXTRACTS / "costa-jacobson-2015.yaml"
    monkeypatch.setattr(vle, "discover_extracts", lambda: [path])
    test_every_extract_has_fidelity_sample()


# ---------------------------------------------------------------------------
# t-510 fidelity gate: policy + parameterized match + mutation red
# ---------------------------------------------------------------------------


def _fidelity_policy_doc() -> dict:
    assert FIDELITY_POLICY.is_file(), f"missing {FIDELITY_POLICY}"
    doc = load_cached_safe_yaml(FIDELITY_POLICY.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def test_fidelity_policy_file_valid():
    """Policy file loads; active ⊆ closed; partition with graduated; fields correct."""
    policy, errs = vle.load_fidelity_policy()
    assert errs == [], errs
    assert policy["policy"] == "ENFORCED_FOR_NEW"
    assert policy["effective_date"] == "2026-08-03"
    closed = set(policy["closed_set_source_ids"])
    active = set(policy["active_pre_policy_source_ids"])
    graduated = set(policy.get("graduated_pre_policy_source_ids") or [])
    assert active <= closed
    assert graduated <= closed
    assert active & graduated == set()
    assert active | graduated == closed
    assert len(closed) == 68


def test_fidelity_graduation_ledger_matches_policy_and_hash():
    """Canonical history mirrors tombstones and is independently hash-pinned."""
    ledger, ledger_errs = vle.load_fidelity_graduation_ledger(
        FIDELITY_GRADUATION_LEDGER
    )
    assert ledger_errs == [], ledger_errs
    policy = _fidelity_policy_doc()
    assert ledger == set(policy.get("graduated_pre_policy_source_ids") or [])
    payload = "\n".join(sorted(ledger)).encode("utf-8")
    assert hashlib.sha256(payload).hexdigest() == GRADUATION_LEDGER_SHA256


def test_fidelity_closed_set_hash_pinned():
    """Null-hypothesis: closed set can grow (extract ADDED to allowlist later).

    The closed set is frozen at policy adoption. Any addition changes the
    SHA-256 of the sorted joined id list and this test goes RED.
    """
    policy = _fidelity_policy_doc()
    closed = policy["closed_set_source_ids"]
    payload = "\n".join(sorted(closed)).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    assert digest == CLOSED_SET_SHA256, (
        f"closed_set_source_ids changed (shrink-only violation or hash drift).\n"
        f"expected={CLOSED_SET_SHA256}\nactual={digest}\n"
        f"count={len(closed)}"
    )


def test_fidelity_allowlist_rejects_active_not_subset(tmp_path: Path):
    """Null-hypothesis: active can include ids outside closed (growth via active)."""
    bad = {
        "schema_version": "literature_extract_fidelity_policy.v1",
        "policy": "ENFORCED_FOR_NEW",
        "effective_date": "2026-08-03",
        "closed_set_source_ids": ["a", "b"],
        "active_pre_policy_source_ids": ["a", "sneaky-new-extract"],
        "graduated_pre_policy_source_ids": ["b"],
    }
    p = tmp_path / "_fidelity_pre_policy_allowlist.yaml"
    p.write_text(yaml.safe_dump(bad), encoding="utf-8")
    _policy, errs = vle.load_fidelity_policy(p)
    assert any("shrink-only" in e or "not ⊆" in e for e in errs), errs


def test_fidelity_allowlist_rejects_remove_then_readd(tmp_path: Path):
    """Null-hypothesis (P2): graduated id can return to active after removal.

    Shrink without tombstone, then re-add, must go RED — either because the
    graduated set still contains the id, or because a silent remove without
    graduation breaks the closed-set partition.
    """
    # Step 1: legal graduation of b.
    graduated = {
        "schema_version": "literature_extract_fidelity_policy.v1",
        "policy": "ENFORCED_FOR_NEW",
        "effective_date": "2026-08-03",
        "closed_set_source_ids": ["a", "b"],
        "active_pre_policy_source_ids": ["a"],
        "graduated_pre_policy_source_ids": ["b"],
    }
    p = tmp_path / "_fidelity_pre_policy_allowlist.yaml"
    ledger_path = tmp_path / "_fidelity_graduation_ledger.yaml"
    ledger_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_extract_fidelity_graduation_ledger.v1",
                "graduated_pre_policy_source_ids": ["b"],
            }
        ),
        encoding="utf-8",
    )
    p.write_text(yaml.safe_dump(graduated), encoding="utf-8")
    _ok, errs_ok = vle.load_fidelity_policy(p)
    assert errs_ok == [], errs_ok

    # Step 2: illegal re-activation of b while still tombstoned.
    reactivated = dict(graduated)
    reactivated["active_pre_policy_source_ids"] = ["a", "b"]
    p.write_text(yaml.safe_dump(reactivated), encoding="utf-8")
    _bad, errs = vle.load_fidelity_policy(p)
    assert any("re-activation" in e or "∩" in e for e in errs), errs

    # Silent remove without tombstone also refused (partition incomplete).
    silent = {
        "schema_version": "literature_extract_fidelity_policy.v1",
        "policy": "ENFORCED_FOR_NEW",
        "effective_date": "2026-08-03",
        "closed_set_source_ids": ["a", "b"],
        "active_pre_policy_source_ids": ["a"],
        "graduated_pre_policy_source_ids": [],
    }
    p.write_text(yaml.safe_dump(silent), encoding="utf-8")
    _silent, silent_errs = vle.load_fidelity_policy(p)
    assert any("graduate" in e or "missing" in e for e in silent_errs), silent_errs


def test_fidelity_allowlist_rejects_tombstone_delete_then_reactivate(tmp_path: Path):
    """Null-hypothesis (P2): deleting a tombstone permits reactivation.

    Committed Git history is independent of both mutable current-state files.
    Once ``b`` is recorded, no rewrite may make it active again, including
    deleting it from both the policy tombstones and canonical ledger together.
    """
    policy_path = tmp_path / "_fidelity_pre_policy_allowlist.yaml"
    ledger_path = tmp_path / "_fidelity_graduation_ledger.yaml"
    graduated = {
        "schema_version": "literature_extract_fidelity_policy.v1",
        "policy": "ENFORCED_FOR_NEW",
        "effective_date": "2026-08-03",
        "closed_set_source_ids": ["a", "b"],
        "active_pre_policy_source_ids": ["a"],
        "graduated_pre_policy_source_ids": ["b"],
    }
    ledger = {
        "schema_version": "literature_extract_fidelity_graduation_ledger.v1",
        "graduated_pre_policy_source_ids": ["b"],
    }
    policy_path.write_text(yaml.safe_dump(graduated), encoding="utf-8")
    ledger_path.write_text(yaml.safe_dump(ledger), encoding="utf-8")
    _ok, ok_errs = vle.load_fidelity_policy(
        policy_path,
        graduated_ledger_path=ledger_path,
        prior_graduated_source_ids={"b"},
    )
    assert ok_errs == [], ok_errs

    reactivated = dict(graduated)
    reactivated["active_pre_policy_source_ids"] = ["a", "b"]
    reactivated["graduated_pre_policy_source_ids"] = []
    policy_path.write_text(yaml.safe_dump(reactivated), encoding="utf-8")
    # Delete the mutable ledger entry too. Only external prior history can
    # distinguish this recreated initial-looking state from a legitimate one.
    ledger["graduated_pre_policy_source_ids"] = []
    ledger_path.write_text(yaml.safe_dump(ledger), encoding="utf-8")
    _bad, errs = vle.load_fidelity_policy(
        policy_path,
        graduated_ledger_path=ledger_path,
        prior_graduated_source_ids={"b"},
    )
    assert any("prior Git history" in e or "prior canonical" in e for e in errs), errs


def test_default_policy_validation_uses_committed_graduation_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Null-hypothesis (P2): prior-state checking exists only in a test-only API."""
    policy_path = tmp_path / "_fidelity_pre_policy_allowlist.yaml"
    ledger_path = tmp_path / "_fidelity_graduation_ledger.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_extract_fidelity_policy.v1",
                "policy": "ENFORCED_FOR_NEW",
                "effective_date": "2026-08-03",
                "closed_set_source_ids": ["a", "b"],
                "active_pre_policy_source_ids": ["a", "b"],
                "graduated_pre_policy_source_ids": [],
            }
        ),
        encoding="utf-8",
    )
    ledger_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "literature_extract_fidelity_graduation_ledger.v1",
                "graduated_pre_policy_source_ids": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(vle, "FIDELITY_POLICY_PATH", policy_path)
    monkeypatch.setattr(vle, "FIDELITY_GRADUATION_LEDGER_PATH", ledger_path)
    monkeypatch.setattr(
        vle,
        "load_committed_fidelity_graduation_history",
        lambda _path: ({"b"}, []),
    )
    _policy, errs = vle.load_fidelity_policy()
    assert any("prior Git history" in e or "prior canonical" in e for e in errs), errs


def test_fidelity_allowlist_covers_pilot_census():
    """Frozen pilot census remains present; live corpus may grow past it.

    Null-hypothesis (P1): equating live stems to the closed set blocks the
    first compliant t-509 extract. Require closed ⊆ stems instead, and allow
    additional non-allowlisted stems that carry samples.
    """
    policy = _fidelity_policy_doc()
    closed = set(policy["closed_set_source_ids"])
    active = set(policy["active_pre_policy_source_ids"])
    stems = {p.stem for p in vle.discover_extracts()}
    present = _corpus_stems_including_aliases()
    # Frozen pilot set still present in the live corpus (file stem or extract alias).
    assert closed - RETIRED_DUPLICATE_SOURCE_IDS <= present
    assert RETIRED_DUPLICATE_SOURCE_IDS.isdisjoint(stems)
    assert active <= closed
    # New (post-policy) stems are allowed and must not be on the active allowlist.
    new_stems = stems - closed
    assert new_stems.isdisjoint(active)


def test_new_extract_with_valid_sample_admitted():
    """Acceptance: a 69th non-allowlisted extract with a valid sample validates.

    Null-hypothesis (P1 census): the suite treated live corpus == closed set,
    so any new stem made the suite red even with reviewer-verified samples.
    """
    doc = _minimal_extract()
    doc["source_id"] = "brand-new-ocr-source-2026"
    # Structured observation pin (OCR form) — required for new extracts.
    doc["fidelity_samples"] = [
        {
            "species": "Fe",
            "observable": "alpha",
            "observation_id": "fe_alpha_1",
            "field": "alpha",
            "value": 0.24,
            "locator": {"page": 2, "table": "1"},
        }
    ]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="brand-new-ocr-source-2026",
        pre_policy_ids=set(),  # not allowlisted
        check_fidelity_match=True,
    )
    assert errs == [], errs


def test_new_extract_metadata_only_path_sample_refused():
    """Null-hypothesis (P1): path samples can pin metadata instead of evidence.

    A non-allowlisted extract with only a path pin on source_id used to
    validate green under ENFORCED_FOR_NEW without checking a publication value.
    """
    doc = _minimal_extract()
    doc["source_id"] = "fixture-source"
    doc["fidelity_samples"] = [
        {
            "path": "source_id",
            "value": "fixture-source",
            "note": "not an observation pin",
        }
    ]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("observation evidence" in e or "metadata" in e for e in errs), errs


def test_new_extract_context_value_path_sample_admitted():
    doc = _minimal_extract()
    doc["source_id"] = "context-source"
    doc["species"]["Fe"]["context"] = [_context_row()]
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.context[0].values.furnace",
            "value": "muffle",
            "locator": {"page": 3, "section": "experimental"},
        }
    ]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="context-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert errs == [], errs


def test_new_extract_mixed_metadata_path_and_structured_sample_refused():
    """Null-hypothesis (P1): structured decoration legitimizes a metadata path.

    Addressing mode must be unambiguous and every present path must identify
    observation evidence, independent of any additional sample fields.
    """
    doc = _minimal_extract()
    doc["source_id"] = "fixture-source"
    doc["fidelity_samples"] = [
        {
            "path": "source_id",
            "species": "Fe",
            "observation_id": "fe_alpha_1",
            "observable": "alpha",
            "field": "alpha",
            "value": "fixture-source",
            "locator": {"page": 2},
        }
    ]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("addressing mode" in e or "observation evidence" in e for e in errs), errs
    direct_errs = vle.check_fidelity_sample_matches(
        doc, doc["fidelity_samples"][0], label="mixed-addressing"
    )
    assert any("addressing mode" in e for e in direct_errs), direct_errs


@pytest.mark.parametrize(
    "conflicting_keys",
    [
        {"value_key": "bogus"},
        {"draft_value": 999.0},
        {"index": 0, "T_K": 1700.0},
        {"T_K": 1700.0, "T": 1800.0},
    ],
    ids=["field-value_key", "value-draft_value", "index-temperature", "T_K-T"],
)
def test_fidelity_rejects_conflicting_structured_selectors(conflicting_keys: dict):
    """Null-hypothesis (P1): precedence silently ignores contradictory selectors."""
    doc = _minimal_extract()
    sample = {
        "species": "Fe",
        "observation_id": "fe_alpha_1",
        "observable": "alpha",
        "field": "alpha",
        "value": 0.24,
        "locator": {"page": 2},
        **conflicting_keys,
    }
    doc["fidelity_samples"] = [sample]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("exactly one" in e or "not both" in e for e in errs), errs
    assert vle.check_fidelity_sample_matches(doc, sample), sample


def test_fidelity_observation_id_and_observable_must_agree():
    """Null-hypothesis (P1): observation_id precedence ignores wrong observable."""
    doc = _minimal_extract()
    sample = {
        "species": "Fe",
        "observation_id": "fe_alpha_1",
        "observable": "psat_series",
        "field": "alpha",
        "value": 0.24,
        "locator": {"page": 2},
    }
    doc["fidelity_samples"] = [sample]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("not requested observable" in e for e in errs), errs
    assert vle.check_fidelity_sample_matches(doc, sample)


@pytest.mark.parametrize(
    "source_locator",
    [{"page": 999}, None],
    ids=["contradictory", "null-decoration"],
)
def test_fidelity_rejects_locator_alias_decoration(source_locator):
    """Null-hypothesis (P1): locator precedence ignores source_locator."""
    doc = _minimal_extract()
    sample = copy.deepcopy(doc["fidelity_samples"][0])
    sample["source_locator"] = source_locator
    doc["fidelity_samples"] = [sample]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("exactly one" in e or "source_locator" in e for e in errs), errs
    assert vle.check_fidelity_sample_matches(doc, sample)


@pytest.mark.parametrize(
    "rel_tol", [True, float("inf"), float("nan"), -0.1, None, "0.1"]
)
def test_fidelity_rejects_invalid_relative_tolerance(rel_tol):
    """Null-hypothesis (P2): invalid tolerance bypasses or crashes exact match."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["values"] = {"alpha": 10.0}
    sample = {
        "path": "species.Fe.observations[fe_alpha_1].values.alpha",
        "value": 20.0,
        "rel_tol": rel_tol,
        "note": "invalid tolerance",
        "locator": {"page": 1},
    }
    doc["fidelity_samples"] = [sample]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("rel_tol" in e for e in errs), errs
    direct_errs = vle.check_fidelity_sample_matches(doc, sample)
    assert any("rel_tol" in e for e in direct_errs), direct_errs


def test_fidelity_accepts_bounded_relative_tolerance_without_type_coercion():
    """A finite explicit tolerance relaxes magnitude only for equal numeric types."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["values"] = {"alpha": 10.0}
    sample = {
        "path": "species.Fe.observations[fe_alpha_1].values.alpha",
        "value": 10.001,
        "rel_tol": 0.001,
        "note": "bounded tolerance",
        "locator": {"page": 1},
    }
    assert vle.check_fidelity_sample_matches(doc, sample) == []
    sample["value"] = 10
    assert vle.check_fidelity_sample_matches(doc, sample), "rel_tol must not coerce int"


def test_new_extract_null_sample_value_refused():
    """Null-hypothesis (P1): a null pin satisfies the mandatory fidelity gate."""
    doc = _minimal_extract()
    # Add a null sibling field and pin it.
    doc["species"]["Fe"]["observations"][0]["values"]["sibling_null"] = None
    doc["fidelity_samples"] = [
        {
            "species": "Fe",
            "observation_id": "fe_alpha_1",
            "observable": "alpha",
            "field": "sibling_null",
            "value": None,
            "locator": {"page": 2, "table": "1"},
        }
    ]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("null" in e for e in errs), errs


@pytest.mark.parametrize("empty_scalar", ["", "   "])
def test_new_extract_empty_scalar_sample_value_refused(empty_scalar: str):
    """Null-hypothesis (P1): empty scalar pins satisfy the fidelity gate."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["values"]["empty_scalar"] = empty_scalar
    doc["fidelity_samples"] = [
        {
            "species": "Fe",
            "observation_id": "fe_alpha_1",
            "observable": "alpha",
            "field": "empty_scalar",
            "value": empty_scalar,
            "locator": {"page": 2, "table": "1"},
        }
    ]
    errs = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("non-null observed pin" in e or "empty" in e for e in errs), errs


@pytest.mark.parametrize(
    "empty_scalar",
    [
        yaml.safe_load("!!binary ''"),
        yaml.safe_load("!!binary ICAg"),
        yaml.safe_load("!!set {}"),
    ],
    ids=["empty-binary", "whitespace-binary", "empty-set"],
)
def test_new_extract_serialized_empty_scalar_sample_value_refused(empty_scalar):
    """Null-hypothesis (P1): alternate YAML empty scalar types stay green."""
    doc = _minimal_extract()
    body_value = copy.deepcopy(empty_scalar)
    doc["species"]["Fe"]["observations"][0]["values"] = {
        "empty_scalar": body_value
    }
    sample = {
        "species": "Fe",
        "observation_id": "fe_alpha_1",
        "observable": "alpha",
        "field": "empty_scalar",
        "value": copy.deepcopy(empty_scalar),
        "locator": {"page": 2},
    }
    doc["fidelity_samples"] = [sample]
    loaded = yaml.safe_load(yaml.safe_dump(doc, sort_keys=False))
    errs = vle.validate_extract_document(
        loaded,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("non-null observed pin" in e or "empty" in e for e in errs), errs
    direct_errs = vle.check_fidelity_sample_matches(
        loaded, loaded["fidelity_samples"][0]
    )
    assert any("non-null observed pin" in e or "empty" in e for e in direct_errs)


def test_fidelity_shared_alias_identity_rejected():
    """Null-hypothesis (P1): YAML-aliased sample co-mutates with body → always green."""
    doc = _minimal_extract()
    values = doc["species"]["Fe"]["observations"][0]["values"]
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_1].values",
            "value": values,  # shared object identity (alias)
            "note": "aliased pin",
            "locator": {"page": 2},
        }
    ]
    # Match helper must refuse shared identity even though values "equal".
    match_errs = vle.check_all_fidelity_samples_match(doc, label="alias")
    assert any("identity" in e or "alias" in e for e in match_errs), match_errs
    # Shape path on new extracts also refuses.
    shape_errs = vle.validate_extract_document(
        doc, expected_source_id="fixture-source", pre_policy_ids=set()
    )
    assert any("identity" in e or "alias" in e for e in shape_errs), shape_errs


def test_fidelity_nested_serialized_alias_identity_rejected():
    """Null-hypothesis (P1): nested YAML aliases co-mutate and stay green.

    Alias identity is forbidden between the complete pin and resolved body
    object graphs, not merely between their roots.
    """
    doc = _minimal_extract()
    values = {"series": [{"T_K": 1700.0, "alpha": 0.02}]}
    doc["species"]["Fe"]["observations"][0]["values"] = values
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_1].values",
            "value": {"series": values["series"]},
            "note": "nested aliased pin",
            "locator": {"page": 2},
        }
    ]
    serialized = yaml.safe_dump(doc, sort_keys=False)
    assert "&id" in serialized and "*id" in serialized
    loaded = yaml.safe_load(serialized)
    expected = loaded["fidelity_samples"][0]["value"]
    actual = loaded["species"]["Fe"]["observations"][0]["values"]
    assert expected is not actual
    assert expected["series"] is actual["series"]

    baseline_errs = vle.check_all_fidelity_samples_match(loaded, label="nested-alias")
    assert any("identity" in e or "alias" in e for e in baseline_errs), baseline_errs
    shape_errs = vle.validate_extract_document(
        loaded,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
    )
    assert any("identity" in e or "alias" in e for e in shape_errs), shape_errs
    actual["series"].append({"T_K": 1800.0, "alpha": 0.03})
    mutation_errs = vle.check_all_fidelity_samples_match(loaded, label="nested-alias")
    assert any("identity" in e or "alias" in e for e in mutation_errs), mutation_errs


def test_fidelity_nested_serialized_mutable_set_alias_rejected():
    """Null-hypothesis (P1): nested YAML set aliases co-mutate and stay green."""
    doc = _minimal_extract()
    labels = {"published", "reviewed"}
    values = {"labels": labels}
    doc["species"]["Fe"]["observations"][0]["values"] = values
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_1].values",
            "value": {"labels": labels},
            "note": "nested set alias",
            "locator": {"page": 2},
        }
    ]
    loaded = yaml.safe_load(yaml.safe_dump(doc, sort_keys=False))
    expected = loaded["fidelity_samples"][0]["value"]
    actual = loaded["species"]["Fe"]["observations"][0]["values"]
    assert expected is not actual
    assert expected["labels"] is actual["labels"]
    baseline_errs = vle.check_all_fidelity_samples_match(loaded, label="set-alias")
    assert any("identity" in e or "alias" in e for e in baseline_errs), baseline_errs
    actual["labels"].add("mutated")
    mutation_errs = vle.check_all_fidelity_samples_match(loaded, label="set-alias")
    assert any("identity" in e or "alias" in e for e in mutation_errs), mutation_errs


def test_migrator_fidelity_deepcopy_isolates_pin():
    """Null-hypothesis (P1): reverting migrator deepcopy re-introduces aliases.

    ``_add_fidelity`` must copy the value so mutating the observation payload
    after sampling does not co-update the pin.
    """
    doc = mig._base_extract(
        "mig-fixture",
        citation="Mig et al.",
        doi=None,
        url=None,
        year=2026,
        method="test",
        date="2026-08-03",
        worker="pytest",
        provenance_path="docs-private/x.md",
    )
    values = {"alpha": 0.02, "material": "olivine"}
    mig._add_fidelity(
        doc,
        path="species.Fe.observations[x].values",
        value=values,
        note="pin",
    )
    assert doc["fidelity_samples"][0]["value"] is not values
    values["alpha"] = 99.0
    assert doc["fidelity_samples"][0]["value"]["alpha"] == 0.02


def test_fidelity_exact_match_rejects_bool_int_and_float_drift():
    """Null-hypothesis (P2): isclose / bool==int let type-drift pins stay green."""
    doc = _minimal_extract()
    # False vs 0
    doc["species"]["Fe"]["observations"][0]["values"] = {"flag": False}
    sample_bool = {
        "path": "species.Fe.observations[fe_alpha_1].values.flag",
        "value": 0,
        "note": "type drift",
        "locator": {"page": 1},
    }
    assert vle.check_fidelity_sample_matches(doc, sample_bool), "False must not match 0"
    # True vs 1
    doc["species"]["Fe"]["observations"][0]["values"] = {"flag": True}
    sample_true = {
        "path": "species.Fe.observations[fe_alpha_1].values.flag",
        "value": 1,
        "note": "type drift",
        "locator": {"page": 1},
    }
    assert vle.check_fidelity_sample_matches(doc, sample_true), "True must not match 1"
    # Small float mutation
    doc["species"]["Fe"]["observations"][0]["values"] = {"alpha": 10.0}
    sample_float = {
        "path": "species.Fe.observations[fe_alpha_1].values.alpha",
        "value": 10.000000005,
        "note": "float drift",
        "locator": {"page": 1},
    }
    assert vle.check_fidelity_sample_matches(
        doc, sample_float
    ), "float isclose drift must go red"
    # Exact match still green
    sample_ok = {
        "path": "species.Fe.observations[fe_alpha_1].values.alpha",
        "value": 10.0,
        "note": "exact",
        "locator": {"page": 1},
    }
    assert vle.check_fidelity_sample_matches(doc, sample_ok) == []


@pytest.mark.parametrize(("expected", "actual"), [(10, 10.0), (10.0, 10)])
def test_fidelity_exact_match_rejects_int_float_type_drift(expected, actual):
    """Null-hypothesis (P2): Python numeric equality hides int/float drift."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["values"] = {"alpha": actual}
    sample = {
        "path": "species.Fe.observations[fe_alpha_1].values.alpha",
        "value": expected,
        "note": "numeric type drift",
        "locator": {"page": 1},
    }
    assert vle.check_fidelity_sample_matches(doc, sample), (
        f"{type(expected).__name__} must not match {type(actual).__name__}"
    )


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        ({10: "x"}, {10.0: "x"}),
        ({10.0: "x"}, {10: "x"}),
        ({False: "x"}, {0: "x"}),
        ({0: "x"}, {False: "x"}),
    ],
    ids=["key-int-float", "key-float-int", "key-bool-int", "key-int-bool"],
)
def test_fidelity_exact_match_rejects_mapping_key_type_drift(expected, actual):
    """Null-hypothesis (P2): Python mapping-key equality hides type drift."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["values"] = actual
    sample = {
        "path": "species.Fe.observations[fe_alpha_1].values",
        "value": expected,
        "note": "mapping key type drift",
        "locator": {"page": 1},
    }
    loaded = yaml.safe_load(yaml.safe_dump({"doc": doc, "sample": sample}))
    assert vle.check_fidelity_sample_matches(loaded["doc"], loaded["sample"])


@pytest.mark.parametrize(("expected", "actual"), [([1], (1,)), ((1,), [1])])
def test_fidelity_exact_match_rejects_sequence_type_drift(expected, actual):
    """Null-hypothesis (P2): list and tuple structures compare as one type."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0]["values"] = {"series": actual}
    sample = {
        "path": "species.Fe.observations[fe_alpha_1].values.series",
        "value": expected,
        "note": "sequence type drift",
        "locator": {"page": 1},
    }
    assert vle.check_fidelity_sample_matches(doc, sample)


def _extract_paths_with_samples() -> list[Path]:
    paths: list[Path] = []
    for path in vle.discover_extracts():
        doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
        samples = doc.get("fidelity_samples") or []
        if samples:
            paths.append(path)
    return paths


@pytest.mark.parametrize(
    "extract_path",
    _extract_paths_with_samples(),
    ids=lambda p: p.stem,
)
def test_fidelity_sample_matches_extract(extract_path: Path):
    """Corpus pins still match the stored extract (drift fuse).

    Source-fidelity holes are not a per-file failure. The shrink-only counts
    live in ``test_fidelity_source_warning_ratchet``.
    """
    doc = load_cached_safe_yaml(extract_path.read_text(encoding="utf-8"))
    match_errors = vle.check_all_fidelity_samples_match(
        doc, label=extract_path.stem
    )
    assert match_errors == [], "\n".join(match_errors)


def test_aithala_s5_preserves_all_61_row_addressable_series_summaries():
    extract_path = EXTRACTS / "aithala-2026-magmatic-iron-redox-to-2100c.yaml"
    doc = load_cached_safe_yaml(extract_path.read_text(encoding="utf-8"))
    si_path = (
        "raw/aithala-2026-magmatic-iron-redox-to-2100c/"
        "aithala-2026-magmatic-iron-redox-to-2100c-si.pdf"
    )
    si_sha256 = "ab859d250ab0d4f0b1def8c7b894f22604bb132d644d112769c8e1c27ef750fa"
    article_path = (
        "raw/aithala-2026-magmatic-iron-redox-to-2100c/"
        "aithala-2026-magmatic-iron-redox-to-2100c.pdf"
    )
    s5_locators = [
        locator for locator in iter_locators(doc) if locator.get("table") == "S-5"
    ]
    assert len(s5_locators) == 187

    def points_to_si(locator):
        return (
            locator.get("source_path") == si_path
            and locator.get("source_sha256") == si_sha256
            and (locator.get("page"), locator.get("pdf_page_index"))
            in {(16, 15), (17, 16)}
        )

    assert all(points_to_si(locator) for locator in s5_locators)

    article_sha256 = "4a3a85dcb94b935de7b3f30af872d2bb7b56d4b0e5c177179f33b4a876694261"
    article_locators = [
        locator
        for locator in iter_locators(doc)
        if str(locator.get("published_page")) in {"18", "19", "20"}
    ]
    assert len(article_locators) == 14
    assert all(
        locator.get("source_path") == article_path
        and locator.get("source_sha256") == article_sha256
        and locator.get("pdf_page_index") == locator.get("page") - 1
        for locator in article_locators
    )

    mutated = copy.deepcopy(doc)
    mutated_s5 = next(
        locator
        for locator in iter_locators(mutated)
        if locator.get("table") == "S-5"
    )
    mutated_s5["source_path"] = article_path
    assert not points_to_si(mutated_s5)

    source_pdf = regolith_corpus_root() / si_path
    if source_pdf.is_file():
        assert hashlib.sha256(source_pdf.read_bytes()).hexdigest() == si_sha256
        import subprocess

        page16 = subprocess.run(
            ["pdftotext", "-f", "16", "-l", "16", "-layout", str(source_pdf), "-"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        page17 = subprocess.run(
            ["pdftotext", "-f", "17", "-l", "17", "-layout", str(source_pdf), "-"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert "Table S-5" in page16 and "SI-10" in page16
        assert "HAFS" in page17 and "SI-11" in page17

    observations = doc["species"]["Fe"]["observations"]
    rows = [
        row for row in observations
        if row.get("observation_id", "").startswith("aithala_2026_s5_")
    ]

    assert len(rows) == 61
    assert len({row["provenance"]["series_id"] for row in rows}) == 61
    summary_experiments = {
        item["experiment_id"]: item
        for item in doc["experiments"]
        if item["experiment_id"].startswith("aithala-2026-s5-")
    }
    assert len(summary_experiments) == 61
    assert {row["experiment"] for row in rows} == set(summary_experiments)
    for row in rows:
        experiment = summary_experiments[row["experiment"]]
        values = row["values"]
        note = experiment["locator"]["note"]
        assert note.startswith(
            f"Table S-5 series regression summary over n={values['n']} experiments;"
        )
        assert f"temperature-series label: {values['series_name']}" in note
        assert experiment["conditions"].keys() == {"temperature_K"}
        assert (
            experiment["conditions"]["temperature_K"]["state"]["value"]["kind"]
            == "interval"
        )
    humphrey_experiment = summary_experiments["aithala-2026-s5-humphrey"]
    assert "12 overlapping Aithala runs" in humphrey_experiment["locator"]["note"]
    assert Counter(row["locator"]["page"] for row in rows) == Counter(
        {16: 34, 17: 27}
    )
    assert Counter(row["values"]["source_code_as_printed"] for row in rows) == Counter(
        {
            "Present Study": 1,
            "Ken48": 1,
            "Kil83": 8,
            "KC88": 1,
            "M95": 2,
            "BM2010": 6,
            "B13-18": 42,
        }
    )
    assert all(row["values"]["atmosphere"] == "air" for row in rows)
    source_attributions = {
        "Present Study": "Aithala, Macris & Hirschmann (2026), present study",
        "Ken48": "Kennedy (1948)",
        "Kil83": "Kilinc et al. (1983)",
        "KC88": "Kress and Carmichael (1988)",
        "M95": "Moore et al. (1995)",
        "BM2010": "Borisov and McCammon (2010)",
        "B13-18": "Borisov et al. (2013, 2015, 2017, 2018)",
    }
    for row in rows:
        values = row["values"]
        assert row["locator"]["table"] == "S-5"
        original_source = source_attributions[values["source_code_as_printed"]]
        expected_attribution = (
            original_source
            if values["source_code_as_printed"] == "Present Study"
            else f"compiled from {original_source}"
        )
        assert values["attribution"] == expected_attribution
        assert values["temperature_range_C"]["as_printed"]
        assert values["temperature_range_C"]["min"]
        assert values["temperature_range_C"]["max"]
        assert values["h_c"]["unit"] == "K"
        assert values["composition_context_as_printed"]["SiO2_wt_pct"]
        assert values["composition_context_as_printed"]["FeO_star_wt_pct"]
        if values["h_c"]["as_printed"].endswith("*"):
            assert values["n"] == 2
            assert values["h_c"]["uncertainty"]["state"]["tag"] == "unknown"
        else:
            assert "±" in values["h_c"]["as_printed"]
            assert values["h_c"]["uncertainty"]["state"]["tag"] == "value"
            assert values["h_c"]["uncertainty"]["confidence"] == "1-sigma"
    assert all(
        row["values"]["quantity"]
        == "regressed_log10_fe3_fe2_vs_inverse_temperature_slope"
        and row["values"]["schema_gap"] == "no_matching_quantity_token"
        for row in rows
    )
    assert all("fO2" not in row["values"] for row in rows)

    by_name = {row["values"]["series_name"]: row for row in rows}
    assert by_name["Humphrey"]["values"]["attribution"] == (
        "Aithala, Macris & Hirschmann (2026), present study"
    )
    assert by_name["Humphrey"]["values"]["h_c"]["as_printed"] == "4894±232.5"
    assert by_name["NMF"]["values"]["attribution"] == "compiled from Kennedy (1948)"
    assert by_name["IC-2"]["values"]["temperature_range_C"] == {
        "as_printed": "1342–1443",
        "min": "1342",
        "max": "1443",
    }
    assert by_name["IC-2"]["values"]["h_c"]["as_printed"] == "-1960±406"
    assert by_name["IC-2"]["locator"]["page"] == 16
    assert by_name["IC-2"]["values"]["composition_context_as_printed"] == {
        "SiO2_wt_pct": "73.76",
        "FeO_star_wt_pct": "3.24",
    }
    assert by_name["121"]["values"]["h_c"]["as_printed"] == "-909.0*"
    assert by_name["121"]["values"]["h_c"]["uncertainty"]["state"] == {
        "tag": "unknown",
        "reason": "two-point series; no fitted uncertainty is printed (Table S-5 asterisk note)",
    }
    assert by_name["HAFS"]["values"]["h_c"]["as_printed"] == "10190±4510"
    assert by_name["HAFS"]["locator"]["page"] == 17

    table = next(
        row for row in doc["species"]["Fe"]["context"]
        if row.get("locator", {}).get("table") == "S-5"
    )
    assert table["values"]["series_count"] == 61
    assert "regressed slope of log(XFe3+/XFe2+)" in table["values"]["slope_definition_as_printed"]
    assert table["values"]["log_base"] == 10
    assert "Inferred" in table["values"]["log_base_basis"]
    assert "two experiments" in table["values"]["asterisk_note_as_printed"]


def test_aithala_locators_resolve_to_their_pdf_asset():
    from simulator.battery.migrate import Migrator, choose_read_from
    from simulator.battery.records import Locator

    source_id = "aithala-2026-magmatic-iron-redox-to-2100c"
    extract_path = EXTRACTS / f"{source_id}.yaml"
    doc = load_cached_safe_yaml(extract_path.read_text(encoding="utf-8"))
    index = yaml.safe_load((REPO_ROOT / "data/literature/INDEX.yaml").read_text())
    index_row = next(row for row in index["sources"] if row["source_id"] == source_id)
    migrator = Migrator(root=REPO_ROOT, index={source_id: index_row}, aliases={})
    migrator._migrate_extract(extract_path)
    work = next(
        work for work in migrator.result.works.values() if source_id in work.source_ids
    )
    assets = {asset.asset_id: asset for asset in work.source_files.files}
    article_path = index_row["corpus"]["raw"]["path"]
    article_sha256 = index_row["corpus"]["raw"]["sha256"]
    si_asset_id = f"pdf:{source_id}-si"
    si_path = (
        "raw/aithala-2026-magmatic-iron-redox-to-2100c/"
        "aithala-2026-magmatic-iron-redox-to-2100c-si.pdf"
    )
    si_sha256 = "ab859d250ab0d4f0b1def8c7b894f22604bb132d644d112769c8e1c27ef750fa"
    assert assets[si_asset_id].path == si_path
    assert assets[si_asset_id].sha256.value == si_sha256

    def assert_assets_resolve(extract):
        locators = list(iter_locators(extract))
        assert len(locators) == 437
        for locator in locators:
            is_si = str(locator.get("published_page", "")).startswith("SI-")
            expected_path, expected_sha, expected_asset = (
                (si_path, si_sha256, si_asset_id)
                if is_si
                else (article_path, article_sha256, f"pdf:{source_id}")
            )
            read_from = choose_read_from(
                work, Locator(source_path=locator["source_path"])
            )
            assert read_from == expected_asset
            assert locator["source_path"] == expected_path
            assert locator["source_sha256"] == expected_sha
            assert assets[read_from].path == expected_path
            assert assets[read_from].sha256.value == expected_sha

    assert_assets_resolve(doc)
    mutated = copy.deepcopy(doc)
    si_locator = next(
        locator
        for locator in iter_locators(mutated)
        if str(locator.get("published_page", "")).startswith("SI-")
    )
    si_locator["source_path"] = article_path
    assert_regression_raises_assertion_without_skip(
        lambda: assert_assets_resolve(mutated)
    )


# Measured on this corpus. Six ``observations[<integer>]`` pins are positions
# and do not cover; counting them would report 46,335 observations in 524
# extracts. Equipment pins also do not cover a measured payload
# (46,341 -> 46,343 observations, still 525 extracts). A values pin covers an
# observation only when the pins together contain every measured number.
# Descriptive labels, printed numeric strings, and partial numeric pins that
# used to clear coverage are now uncovered: 46,343 -> 48,603 observations and
# 525 -> 611 extracts. Scored numeric conditions beside ``values``
# (T_range_K, T_K, T_C, temperature_C, temp_C, point_conditions, with
# condition locators excluded) then uncover rows whose values were fully
# pinned: 48,603 -> 48,631 observations and 611 -> 616 extracts.
# Unattested samples, pilot pins, and source-blind pins did not move.
# Leading-decimal strings such as ".19" are measured leaves. Remeasured
# on this corpus they sit in observations that were already uncovered, so
# these ceilings did not move.
# Before annotation classification, every string that contains a digit [0-9]
# counted as a leaf, including
# printed measurements the numeric grammar does not read. Remeasured on
# this corpus: 48,631 -> 48,661 observations. The 30 newly uncovered
# observations are in 13 extracts that were already uncovered, so the
# extract ceiling did not move and no extract changed certify pass/fail then.
# None of those extracts were review_status reviewed. The ids are
# barin-1995, filiberto-lpsc2011-2064-volatiles,
# hertl-1967-solid-sio-disproportionation-vaporization,
# kems-012-sossi-2019, kems-137-bischof-2023, metsoc-2024-6224,
# nazarov-2015-dhofar-silicides,
# richet-bottinga-1986-silicate-thermochemistry,
# schumm-1981-alkali-aluminosilicate-thermochemical-tables,
# sossi-2020-cu-zn-isotope-evap-formalism,
# sugawara-akaogi-2004-liquid-calorimetry,
# woermann-1969-mg-fe-ti-oxides, and
# wright-okamura-1977-makaopuhi-cooling.
# A complete-token boundary (spaced units, grouped numbers, micro and
# degree signs) does not move these ceilings. No sample has reviewed_by,
# so the source matcher does not run, and no extract is review_status
# reviewed. ivtan-mno-coo-thermo and sf04-magma-companion-workbook were
# already draft. Certification-state changes from this boundary: 0.
# A sentence period is not an extending character. No sample has
# reviewed_by, so the source matcher still does not run, and this does
# not move the ceilings or any extract's certification state.
# Whole-cell table matching parses the complete CSV or TSV before the
# locator and refuses a substring inside a cell. No sample has reviewed_by
# and no extract is review_status reviewed, so the source matcher still
# does not run. Ceilings do not move. Certification-state changes from
# this rule: 0. ivtan-mno-coo-thermo and sf04-magma-companion-workbook
# stay draft from the earlier demotion.
# Numeric table cells compare with decimal.Decimal, not float. ``1e-999``
# is not 0 and ``9007199254740993`` is not ``9007199254740992``. No sample
# has reviewed_by and no extract is review_status reviewed, so the source
# matcher still does not run. Ceilings do not move. Certification-state
# changes from this comparison: 0.
# b258 landing: these ceilings were set on base 16c8dabfa, and green then gained
# wood-wade-2013-trace-activities, whose own warnings are 3 uncovered observations and 3 unattested
# samples (re-derived with vle.fidelity_source_warnings over every extract; no other extract moved).
# So uncovered observations 48661 -> 48664, uncovered extracts 616 -> 617, unattested 3128 -> 3131.
# Not a fidelity regression.
# t-1753a2: digit-bearing strings under ``ANNOTATION_KEYS`` are extractor
# annotation, not measured evidence. citation and standard_state are not in
# that set. Recounted with tools/validate_literature_extracts.py after that
# admission: uncovered observations 48664 -> 48630 and extracts 617 -> 615;
# unattested 3131, pilots 57, and source-blind 0 stayed unchanged.
# A nested locator.note inside values stays a leaf. A reason is annotation
# only in a condition state whose tag is a non-value StateTag, at any depth.
# tag:value and a missing tag stay leaves at the observation root and under
# values. Recount held at 48630 / 615, unattested 3131, pilots 57, and
# source-blind 0.
# t-1753a3: a MinerU HTML cell address selects one parsed cell, and formula
# or species labels fold subscript markup. No extract is review_status
# reviewed and no sample has reviewed_by, so the source matcher does not
# run on the corpus. Cell addressing is opt-in. The formula fold adds
# label spellings and leaves numeric comparison unchanged. Recount held:
# uncovered observations 48630, extracts 615, unattested 3131, pilots 57,
# source-blind 0.
# t-1753a3 review: formula labels match only after that fold, including a
# digitless label, and a space inside the formula is not a preceding
# measurement. Digit-group spaces with exactly three digits after the first
# group are one number. No extract is review_status reviewed and no sample
# has reviewed_by, so the source matcher does not run. Recount held at the
# same ceilings.
# Existing extract contributions may only fall. New extracts add only their
# measured warning contributions, with the per-extract changes recorded below.
# b261 landing: the main join adds 67 extracts (782 -> 849). Re-derived with
# vle.fidelity_source_warnings over every extract on the regen tree cf19376f3:
# uncovered observations 48664 -> 50791, uncovered extracts 617 -> 639,
# unattested 3131 -> 3385; pilot pins unchanged at 57. New extracts, not a
# fidelity regression in existing ones.
# 2026-11-16 t-1859 Cohen: uncovered observations 50791 -> 50806, extracts 639 -> 640, unattested samples 3385 -> 3389.
# 2026-11-16 t-1859 Navrotsky: uncovered observations 50806 -> 50856, extracts 640 -> 641, unattested samples 3389 -> 3395.
# 2026-11-16 t-1859 Pretorius: uncovered observations 50856 -> 51560, extracts 641 -> 642, unattested samples 3395 -> 3396.
# 2026-11-16 t-1859 Smythe: uncovered observations 51560 -> 51564, extracts 642 -> 643, unattested samples 3396 -> 3399.
# 2026-11-16 t-1859 Van Westrenen: uncovered observations 51564 -> 51590, extracts 643 -> 644, unattested samples 3399 -> 3402.
# t-1859 recovery (2026-11-16): re-derived with vle.fidelity_source_warnings;
# the Floss extract contributes 641 uncovered observations, 1 uncovered
# extract, and 3 unattested samples. Existing extract counts are unchanged:
# uncovered observations 50791 -> 51432, extracts 639 -> 640, samples
# 3385 -> 3388.
# The six t-1859 extracts add no source_blind_pin warnings on b268r2; the
# unmounted corpus-wide total remains 124, and the corpus root opens those pins.
# The merged-tree fidelity resolver recounts 3,406 unattested samples.
# Each ceiling may only fall.
# 2026-11-17 t-1645: Table S-5 adds 61 row-addressable observations to the
# already-uncovered Aithala extract and 3 located fidelity samples (uncovered
# extracts unchanged; the source was already counted). 2026-11-18 combined with
# the fam13/Floss replay (t-1859), whose own recount gave 52231 / 645 / 3406:
# 52231 + 61 = 52292 observations, 645 extracts, 3406 + 3 = 3409 samples.
# No reviewed_by was added. Existing-source ceilings may only fall.
# 2026-12-02 t-2011 Rein & Chipman: fidelity_source_warnings contributes 58
# uncovered observations, 1 uncovered extract, and 9 unattested samples. The
# full recount is 52258 / 644 / 3416; observation and extract ceilings still
# hold at 52292 / 645, while the sample ceiling rises from 3409 to 3416.
# 2026-12-04 t-2019 Kay, Chang & Derge, and Sawamura: path pins cover every
# scored Kay and Chang leaf, including the four pure-row divisor parents.
# Sawamura has no scored observation. The recount is 52258 / 644 / 3794.
# Observation and extract ceilings stay 52292 / 645. The sample ceiling rises
# from 3416 to 3794 because those pins are unattested and the previous recount
# had no sample headroom: Kay 328, Chang & Derge 47, Sawamura 3.
# 2026-12-04 t-2020 Sawamura activities: 42 derived a(CaO) rows and one
# typed-refusal 483 mV reference parent. Path pins cover every scored leaf,
# so uncovered observations stay 52258 and uncovered extracts stay 644.
# The new pins are unattested. This extract's unattested count goes from 3
# to 88, and the sample ceiling rises from 3794 to 3879.
_UNCOVERED_OBSERVATIONS_CEILING = 52292
_UNCOVERED_EXTRACTS_CEILING = 645
# The seven reviewed pureres reservoir pins add no unattested samples to b280's
# 3879 census.
# 2026-12-07 t-2067 adds four source-attested Richter starting-material cell pins.
_UNATTESTED_SAMPLES_CEILING = 3879
# These seven reservoir pins reference corpus text that is external to this
# repository. They are source-blind with no corpus mount and must match when
# the corpus is mounted. Each entry names the extract and observation/field.
_MOUNT_DEPENDENT_RESERVOIR_PINS = (
    (
        "kems-138-bischof-2023",
        "path",
        "species.Ga.observations[bischof_2023_psat_ga_1752k].values.points[0].point_conditions.composition.state.reason",
        "pure (>99.9%) Ga2O3",
    ),
    (
        "kems-057-kambayashi-1985",
        "path",
        "species.P4O10.observations[kambayashi_1985_p4o10_sat_janaf_extrapolated].values.reservoir_as_printed",
        "P4O10(s)",
    ),
    (
        "kems-058-ohara-1987",
        "path",
        "species.P4O10.observations[ohara_1987_p4o10_sat_janaf_1643k].values.reservoir_as_printed",
        "P4O10(s)",
    ),
    (
        "kems-214-hastie-1980-nbsir-80-2178",
        "path",
        "species.MgOH.observations[hastie_1980_table3_MgOH_partial_pressure].values.reservoir_as_printed",
        "MgO(s)",
    ),
    (
        "matousek-1998-silicate-vaporization-reactions",
        "path",
        "species.KOH.observations[matousek_1998_koh_quoted_vapor_pressure].values.reservoir_as_printed",
        "pure hydroxides",
    ),
    (
        "matousek-1998-silicate-vaporization-reactions",
        "path",
        "species.NaOH.observations[matousek_1998_naoh_quoted_vapor_pressure].values.reservoir_as_printed",
        "pure hydroxides",
    ),
    (
        "shornikov-2025-perovskite-condensation",
        "structured",
        (
            "O",
            "shornikov_2025_perovskite_condensation_p003_t01_r03_c02",
            "reservoir_as_printed",
        ),
        "[CaTiO3]",
    ),
)
# Exact unmounted census, not a ceiling. Without the corpus mounted, each pin
# whose locator opens corpus text counts as source-blind; with it mounted, the
# validator reports source_blind_pin=0. Derivation on this integrated tree:
#   124 barin-1995 + 7 reservoir = 131 existing mount-dependent pins
#   + 1199 ma-wang-wu-zhu-zhao-2015-cmas-liquidus-13 exact cell pins
#   +   58 sun-shi-qiu-2017-cmas-30-alumina-phase-equilibrium exact cell pins
#   +  612 prikusuma-et-al-2024-cmas-ferronickel-equilibria per-leaf pins
#   + 7773 Jang et al. 2016 Tables 1 and 2 pins across 378 phase observations
#     (Table 1: 201; Table 2: 177)
#   = 9773 Jang-restacked pins
#   + 1092 pretorius-muan-1992-chromium-oxide-activities starting-charge pins
#   +  576 gaillard-2003-hydrous-silicic-melt-activity starting-charge pins
#   +  820 mathieu-2009-sodium-solubility-thesis starting-charge pins
#   +  558 lopatin-2023-na-barium-borate-kems starting-charge pins
#   = 12819 (9773 + 3046; Jang and comp3 source sets are disjoint)
#   +  500 lester-2012-immiscible-thesis Table 2-1 corpus-table pins
#   = 13319
#   +    4 Richter starting-material table cells (t-2067)
#   = 13323.
#   + 1922 (2026-12-10, w1209b289): Saini 2023 printed-pages locators moved to the corpus, digest-pinned; source-blind only when the corpus is unmounted.
#   = 15245 on the accepted b289 tree. The merged-tree validator key-set probe
#   measured 15859 total: 614 additions (228 Jung, 60 Morizane, 326 Park),
#   no removed baseline keys, and no source ids outside those three.
_UNMOUNTED_SOURCE_BLIND_PINS_COUNT = 15859
_PILOT_PIN_EXTRACTS_CEILING = 57
# The warning count, not the number of extracts that have at least one.
# A second pilot pin inside an already-affected extract must still fail.
_PILOT_PINS_CEILING = 57
# Attestation-complete pins whose locator is not opened. With the corpus root
# mounted, Barin's 124 newly attested table pins resolve and leave none blind.
_SOURCE_BLIND_PINS_CEILING = 0
# Scored observation ids that name more than one row. Zero on this corpus:
# schema validation already rejects duplicates. The ceiling cannot rise.
_AMBIGUOUS_OBSERVATION_IDS_CEILING = 0
# Scored rows whose observation_id is not a non-empty string. Zero on this
# corpus: schema validation already rejects them. The ceiling cannot rise.
# Counting them here is what stops certification from omitting them when
# schema validation is skipped.
_MISSING_OBSERVATION_IDS_CEILING = 0
# Non-finite measured values (NaN, +Inf, -Inf) refuse certification.
# Scored evidence in this corpus has none, and no extract is
# review_status reviewed. Certification-state changes from this refusal: 0.
# The ceiling may only fall.
_NON_FINITE_EVIDENCE_CEILING = 0


def _fidelity_extract_documents():
    for path in vle.discover_extracts():
        doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and doc.get("schema_version") == vle.SCHEMA_VERSION:
            yield path.stem, doc


def _fidelity_warning_totals(documents, corpus_mount=None, artifact_root=None):
    totals = Counter()
    extract_counts = Counter()
    mount_dependent_pins = 0
    details = []
    for label, doc in documents:
        warnings = vle.fidelity_source_warnings(
            doc,
            label=label,
            corpus_mount=corpus_mount,
            artifact_root=artifact_root,
        )
        for warning in warnings:
            totals[warning.kind] += warning.count
            extract_counts[warning.kind] += 1
            if warning.kind == "source_blind_pin":
                assert len(warning.reason_codes_by_pin) == warning.count
                mount_dependent_pins += sum(
                    vle._mount_absence_only(reason_codes)
                    for reason_codes in warning.reason_codes_by_pin
                )
                details.append(warning.render())
    return totals, extract_counts, mount_dependent_pins, details


def _assert_mounted_reservoir_pins_match_source(documents, corpus_root):
    by_source = dict(documents)
    for source_id, shape, selector, expected_quote in (
        _MOUNT_DEPENDENT_RESERVOIR_PINS
    ):
        document = by_source[source_id]
        if shape == "path":
            sample = next(
                sample
                for sample in document["fidelity_samples"]
                if sample.get("path") == selector
            )
        else:
            species_id, observation_id, field = selector
            sample = next(
                sample
                for sample in document["fidelity_samples"]
                if sample.get("species") == species_id
                and sample.get("observation_id") == observation_id
                and sample.get("field") == field
            )
        assert sample["value"] == expected_quote, source_id
        locator = sample["locator"]
        source_path = locator["source_path"]
        source_bytes = (corpus_root / source_path).read_bytes()
        assert hashlib.sha256(source_bytes).hexdigest() == locator["source_sha256"]
        assert expected_quote in source_bytes.decode("utf-8"), source_id


def _format_unverified_prefixes(tally: vle.CorpusMountTally) -> str:
    if not tally.unverified_by_prefix:
        return "none"
    return ", ".join(
        f"{prefix}={count}"
        for prefix, count in sorted(tally.unverified_by_prefix.items())
    )


def _assert_corpus_pins_open(documents, artifact_root=None) -> vle.CorpusMountTally:
    """Fail verified corpus pins. Skip when every corpus pin is unverified.

    A pin is counted, not failed, only when every code is a mount absence.
    An absent token beside an unmounted prefix fails. The returned tally
    is the count line.
    """
    tally = vle.CorpusMountTally()
    totals, _extract_counts, _mount_dependent_pins, details = (
        _fidelity_warning_totals(
            documents, corpus_mount=tally, artifact_root=artifact_root
        )
    )
    failures = totals["source_blind_pin"] - tally.unverified_pins
    rendered = _format_unverified_prefixes(tally)
    if failures:
        raise AssertionError(
            f"unverified corpus prefixes: {rendered}\n" + "\n".join(details)
        )
    if tally.unverified_pins and tally.verified_opens == 0:
        pytest.skip(
            "every corpus pin is unverified on this mount: "
            f"{rendered}"
        )
    return tally


def test_fidelity_source_warning_ratchet(monkeypatch, tmp_path, record_property):
    """Source-fidelity holes are an upper bound, not a green bill of health.

    ``auto_migrated_pilot_pin`` is the number of pilot samples. Counting
    affected extracts alone would miss another pilot pin in an extract that
    already has one.
    """
    corpus_root = regolith_corpus_root()
    barin_transcription = (
        corpus_root
        / "tables"
        / "barin-1995-aluminates"
        / "barin-1995-aluminate-tables.md"
    )

    documents = list(_fidelity_extract_documents())
    monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)
    unmounted, unmounted_extract_counts, mount_dependent_pins, _details = (
        _fidelity_warning_totals(documents)
    )
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(tmp_path))
    mounted, mounted_extract_counts, _mounted_dependent_pins, _details = (
        _fidelity_warning_totals(documents)
    )
    assert (
        mounted["uncovered_observation"],
        mounted_extract_counts["uncovered_observation"],
    ) == (
        unmounted["uncovered_observation"],
        unmounted_extract_counts["uncovered_observation"],
    )
    if barin_transcription.is_file():
        monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(corpus_root))
        corpus_mounted, corpus_mounted_extract_counts, _mount_pins, _details = (
            _fidelity_warning_totals(documents)
        )
        assert (
            corpus_mounted["uncovered_observation"],
            corpus_mounted_extract_counts["uncovered_observation"],
            corpus_mounted["unattested_sample"],
            corpus_mounted["auto_migrated_pilot_pin"],
            corpus_mounted_extract_counts["auto_migrated_pilot_pin"],
            corpus_mounted["ambiguous_observation_id"],
            corpus_mounted["missing_observation_id"],
            corpus_mounted["non_finite_evidence"],
        ) == (
            unmounted["uncovered_observation"],
            unmounted_extract_counts["uncovered_observation"],
            unmounted["unattested_sample"],
            unmounted["auto_migrated_pilot_pin"],
            unmounted_extract_counts["auto_migrated_pilot_pin"],
            unmounted["ambiguous_observation_id"],
            unmounted["missing_observation_id"],
            unmounted["non_finite_evidence"],
        )
        assert (
            corpus_mounted["source_blind_pin"] <= _SOURCE_BLIND_PINS_CEILING
        ), corpus_mounted["source_blind_pin"]
        _assert_mounted_reservoir_pins_match_source(documents, corpus_root)

    uncovered_obs = unmounted["uncovered_observation"]
    uncovered_extracts = unmounted_extract_counts["uncovered_observation"]
    unattested_samples = unmounted["unattested_sample"]
    floss_doc = next(
        doc
        for label, doc in documents
        if label == "floss-1998-corundum-hibonite-evaporation-residues"
    )
    floss_warnings = Counter()
    for warning in vle.fidelity_source_warnings(
        floss_doc, label="floss-1998-corundum-hibonite-evaporation-residues"
    ):
        floss_warnings[warning.kind] += warning.count
    assert floss_warnings == Counter(
        {"uncovered_observation": 641, "unattested_sample": 3}
    )
    pilot_pins = unmounted["auto_migrated_pilot_pin"]
    pilot_extracts = unmounted_extract_counts["auto_migrated_pilot_pin"]
    source_blind_pins = unmounted["source_blind_pin"]
    ambiguous_ids = unmounted["ambiguous_observation_id"]
    missing_ids = unmounted["missing_observation_id"]
    non_finite = unmounted["non_finite_evidence"]
    # Exact unmounted census, not a ceiling. Without the corpus mounted, every pin
    # whose locator opens corpus text counts as source-blind. Validator derivation:
    #   124 barin-1995 + 7 reservoir = 131
    #   + 1199 + 58 + 612 CMAS pins = 2000
    #   + 7773 Jang + 1092 Pretorius + 576 Gaillard + 820 Mathieu + 558 Lopatin
    #   = 12819
    #   + 500 Lester Table 2-1 = 13319
    #   + 4 Richter starting-material cells = 13323.
    #   + 1922 (2026-12-10, w1209b289): Saini 2023 printed-pages locators moved to the corpus, digest-pinned; source-blind only when the corpus is unmounted.
    #   = 15245 on the accepted b289 tree. The merged-tree validator key-set probe
    #   measured 15859 total: 614 additions (228 Jung, 60 Morizane, 326 Park),
    #   no removed baseline keys, and no source ids outside those three.
    assert source_blind_pins == _UNMOUNTED_SOURCE_BLIND_PINS_COUNT
    assert mount_dependent_pins == source_blind_pins
    record_property("mount_dependent_pins", mount_dependent_pins)
    assert mount_dependent_pins <= source_blind_pins
    assert uncovered_obs <= _UNCOVERED_OBSERVATIONS_CEILING, uncovered_obs
    assert uncovered_extracts <= _UNCOVERED_EXTRACTS_CEILING, uncovered_extracts
    assert unattested_samples <= _UNATTESTED_SAMPLES_CEILING, unattested_samples
    assert pilot_pins <= _PILOT_PINS_CEILING, pilot_pins
    assert pilot_extracts <= _PILOT_PIN_EXTRACTS_CEILING, pilot_extracts
    non_mount_dependent_source_blind = source_blind_pins - mount_dependent_pins
    assert (
        non_mount_dependent_source_blind <= _SOURCE_BLIND_PINS_CEILING
    ), f"source_blind_pin={source_blind_pins}; mount_dependent_pins={mount_dependent_pins}"
    assert ambiguous_ids <= _AMBIGUOUS_OBSERVATION_IDS_CEILING, ambiguous_ids
    assert missing_ids <= _MISSING_OBSERVATION_IDS_CEILING, missing_ids
    assert non_finite <= _NON_FINITE_EVIDENCE_CEILING, non_finite


def test_fidelity_corpus_pins_open(monkeypatch, record_property):
    root = os.environ.get("REGOLITH_CORPUS_ROOT", "").strip()
    if not root or not Path(root).expanduser().is_dir():
        monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)
        _totals, _extract_counts, mount_dependent_pins, _details = (
            _fidelity_warning_totals(list(_fidelity_extract_documents()))
        )
        require_fidelity_corpus_root(root or None, mount_dependent_pins)
    require_fidelity_corpus_root(root, 0)
    tally = _assert_corpus_pins_open(list(_fidelity_extract_documents()))
    record_property("verified_corpus_opens", tally.verified_opens)
    record_property("unverified_corpus_prefixes", _format_unverified_prefixes(tally))


def test_fidelity_warning_ratchet_detects_nonfinite_without_barin_transcription(
    monkeypatch, tmp_path, record_property
):
    """A missing Barin transcription cannot skip unrelated corpus warnings."""
    source_path = next(
        path for path in vle.discover_extracts() if path.stem != "barin-1995"
    )
    source_text = source_path.read_text(encoding="utf-8")
    original_document = load_cached_safe_yaml(source_text)
    scored_observations, _, _ = vle._scored_observations(original_document)
    target = next(
        observation
        for observation in scored_observations.values()
        if isinstance(observation.get("values"), dict)
    )
    target["values"]["ratchet_regression_probe"] = float("nan")

    original_loader = load_cached_safe_yaml

    def load_with_nonfinite_probe(text):
        if text == source_text:
            return copy.deepcopy(original_document)
        return original_loader(text)

    missing_corpus_root = tmp_path / "corpus-without-barin"
    monkeypatch.setattr(
        sys.modules[__name__],
        "regolith_corpus_root",
        lambda: missing_corpus_root,
    )
    monkeypatch.setattr(
        sys.modules[__name__],
        "load_cached_safe_yaml",
        load_with_nonfinite_probe,
    )
    failure = assert_regression_raises_assertion_without_skip(
        lambda: test_fidelity_source_warning_ratchet(
            monkeypatch, tmp_path / "empty-corpus", record_property
        )
    )
    assert str(failure).splitlines()[0] == "1"


def test_source_attestation_rejects_a_missing_additional_locator(tmp_path: Path):
    """Every declared artifact path must open under production validation."""
    document = _tabular_source_document(tmp_path, 0.91, "csv", "0.91\n")
    locator = document["fidelity_samples"][0]["locator"]
    locator["source_path"] = locator.pop("quotes_path")
    baseline_refusals = vle.certify_extract_source_fidelity(
        document, label="fixture", artifact_root=tmp_path
    )
    assert not any("source_blind_pin" in refusal for refusal in baseline_refusals), (
        baseline_refusals
    )

    locator["quotes_path"] = "tables/missing-review-witness.tsv"
    refusals = vle.certify_extract_source_fidelity(
        document, label="fixture", artifact_root=tmp_path
    )
    assert any(
        "source_blind_pin count=1" in refusal
        and "missing-review-witness.tsv" in refusal
        for refusal in refusals
    ), refusals


def test_auto_migrated_pilot_pin_counts_each_sample():
    """Two pilot notes in one extract are two violations, not one extract."""
    doc = _minimal_extract()
    note = "auto fidelity sample from first observation payload (pilot migration)"
    doc["fidelity_samples"][0]["note"] = note
    doc["fidelity_samples"].append(copy.deepcopy(doc["fidelity_samples"][0]))
    warnings = vle.fidelity_source_warnings(doc, label="two-pilots")
    pilot = next(warning for warning in warnings if warning.kind == "auto_migrated_pilot_pin")
    assert pilot.count == 2


def _strip_scored_conditions(doc: dict) -> None:
    """Remove scored conditions so a values-only fixture stays values-only."""
    species = doc.get("species") or {}
    for block in species.values():
        if not isinstance(block, dict):
            continue
        for row in block.get("observations") or []:
            if not isinstance(row, dict):
                continue
            for key in vle._SCORED_NUMERIC_CONDITIONS:
                row.pop(key, None)


def _opened_payload_document(root: Path, *, structured: bool) -> dict:
    """One scored observation whose pin is in an opened text artifact."""
    artifact = root / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(
        "line 1\nline 2\nline 3\nline 4\nalpha 0.24 measured\n",
        encoding="utf-8",
    )
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    locator = {"source_path": "text/paper.txt", "line_range": "5-5", "page": 2}
    if structured:
        doc["fidelity_samples"] = [
            {
                "species": "Fe",
                "observable": "alpha",
                "observation_id": "fe_alpha_1",
                "field": "alpha",
                "value": 0.24,
                "reviewed_by": "independent reviewer",
                "reviewed_on": "2026-11-10",
                "locator": locator,
            }
        ]
    else:
        sample = doc["fidelity_samples"][0]
        sample["reviewed_by"] = "independent reviewer"
        sample["reviewed_on"] = "2026-11-10"
        sample["locator"] = locator
    return doc


def _corpus_pin_document(
    root: Path,
    *,
    source_sha256: str | None = None,
    source_path: str = "text/paper.txt",
) -> dict:
    doc = _opened_payload_document(root, structured=False)
    locator = doc["fidelity_samples"][0]["locator"]
    locator["source_path"] = source_path
    if source_sha256 is not None:
        locator["source_sha256"] = source_sha256
    return doc


def _source_blind_warning(doc: dict) -> vle.FidelityWarning:
    warnings = vle.fidelity_source_warnings(doc, label="corpus-pin")
    return next(warning for warning in warnings if warning.kind == "source_blind_pin")


def _uncovered_observation_count(doc: dict, *, artifact_root: Path | None = None) -> int:
    warnings = vle.fidelity_source_warnings(
        doc, label="corpus-coverage", artifact_root=artifact_root
    )
    return sum(
        warning.count
        for warning in warnings
        if warning.kind == "uncovered_observation"
    )


def _assert_refused_sample_still_covers_addressed_observation(
    doc: dict, *, artifact_root: Path | None = None
) -> None:
    without_sample = copy.deepcopy(doc)
    without_sample["fidelity_samples"] = []
    unaddressed = _uncovered_observation_count(
        without_sample, artifact_root=artifact_root
    )
    assert _uncovered_observation_count(
        doc, artifact_root=artifact_root
    ) == max(0, unaddressed - 1)


# Closed set pinned against the validator. standard_state and citation are
# absent: sampled values transcribe printed labels and citations.
_ADMITTED_ANNOTATION_KEYS = (
    "attribution",
    "note",
    "reason",
    "schema_gap",
    "composition_derivation",
    "parents_not_printed",
)


def test_fidelity_annotation_keys_are_the_reviewed_closed_set():
    assert vle.ANNOTATION_KEYS == frozenset(_ADMITTED_ANNOTATION_KEYS)


@pytest.mark.parametrize(
    "annotation_key",
    tuple(key for key in _ADMITTED_ANNOTATION_KEYS if key != "reason"),
)
def test_fidelity_annotation_string_is_covered_by_value_leaves_alone(annotation_key):
    """Pin value leaves alone. The annotation string is not another leaf.

    ``reason`` is absent here. A direct ``values.reason`` has no state tag,
    so it stays a leaf; the shape test covers that. The temperature range
    on the minimal extract is removed first. An unpinned scored condition
    would make every assertion uncovered and would hide a float that the
    walker had stopped treating as a leaf.
    """
    annotation = "Extractor note: based on the 1978 source table."

    covered = _minimal_extract()
    _strip_scored_conditions(covered)
    covered["species"]["Fe"]["observations"][0]["values"][annotation_key] = annotation
    assert _uncovered_observation_count(covered) == 0

    only_annotation_digits = _minimal_extract()
    _strip_scored_conditions(only_annotation_digits)
    observation = only_annotation_digits["species"]["Fe"]["observations"][0]
    observation["values"] = {"quantity": "alpha", annotation_key: annotation}
    sample = only_annotation_digits["fidelity_samples"][0]
    sample["path"] = "species.Fe.observations[fe_alpha_1].values.quantity"
    sample["value"] = "alpha"
    assert _uncovered_observation_count(only_annotation_digits) == 0

    with_float = _minimal_extract()
    _strip_scored_conditions(with_float)
    with_float["species"]["Fe"]["observations"][0]["values"][annotation_key] = 1978.0
    assert _uncovered_observation_count(with_float) == 1


def test_nested_locator_note_inside_values_stays_a_measured_leaf():
    """A locator note nested under values is printed evidence.

    A direct values.note is annotation. A state reason with no tag is a
    leaf. The alpha pin does not cover the note.
    """
    note = "printed O2 partial pressure at xTiO2=37.91 mol %"
    bare_reason = "The 30A run is absent from Table 5."
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    observation = doc["species"]["Fe"]["observations"][0]
    observation["values"]["note"] = "Extractor note from the 1978 table."
    observation["values"]["oxygen_partial_pressure"] = {
        "locator": {"note": note},
    }
    observation["point_conditions"] = {
        "composition": {"state": {"reason": bare_reason}},
    }
    leaves = set(vle._scored_measured_leaves(observation))
    assert ("values", "oxygen_partial_pressure", "locator", "note") in leaves
    assert ("values", "note") not in leaves
    assert ("point_conditions", "composition", "state", "reason") in leaves
    assert _uncovered_observation_count(doc) == 1
    assert vle._observation_has_digit_bearing_string(
        {"values": {"oxygen_partial_pressure": {"locator": {"note": note}}}}
    )
    assert not vle._observation_has_digit_bearing_string(
        {"values": {"note": "Extractor note from the 1978 table."}}
    )
    assert vle._observation_has_digit_bearing_string(
        {
            "point_conditions": {
                "composition": {"state": {"reason": bare_reason}},
            }
        }
    )


def test_state_reason_follows_tag_shape_at_any_depth():
    """A reason is annotation only in a non-value condition state.

    A nested tag:unknown reason is skipped. A nested tag:value reason
    stays a leaf. The observation root gives the same answer for the
    same shape. A mapping with no state tag, including values.reason,
    stays a leaf.
    """
    refusal = "Table 3 does not state the cited experiment temperature."
    printed = "printed O2 at 37.91 mol %"
    non_value_tags = [
        member.value for member in StateTag if member is not StateTag.VALUE
    ]
    assert StateTag.UNKNOWN.value in non_value_tags
    assert StateTag.VALUE.value not in non_value_tags
    assert vle._NON_VALUE_STATE_TAGS == frozenset(non_value_tags)

    def classify(nested: bool, state: dict) -> tuple[tuple, bool, int]:
        doc = _minimal_extract()
        _strip_scored_conditions(doc)
        observation = doc["species"]["Fe"]["observations"][0]
        body = {"temperature_K": {"state": state}}
        if nested:
            observation["values"]["points"] = [{"point_conditions": body}]
            address = (
                "values",
                "points",
                0,
                "point_conditions",
                "temperature_K",
                "state",
                "reason",
            )
        else:
            observation["point_conditions"] = body
            address = ("point_conditions", "temperature_K", "state", "reason")
        leaves = set(vle._scored_measured_leaves(observation))
        return address, address in leaves, _uncovered_observation_count(doc)

    for tag in non_value_tags:
        for nested in (False, True):
            _address, is_leaf, uncovered = classify(
                nested, {"tag": tag, "reason": refusal}
            )
            assert is_leaf is False
            assert uncovered == 0

    for nested in (False, True):
        _address, is_leaf, uncovered = classify(
            nested, {"tag": StateTag.VALUE.value, "reason": printed}
        )
        assert is_leaf is True
        assert uncovered == 1
        _address, is_leaf, uncovered = classify(nested, {"reason": printed})
        assert is_leaf is True
        assert uncovered == 1

    bare = _minimal_extract()
    _strip_scored_conditions(bare)
    observation = bare["species"]["Fe"]["observations"][0]
    observation["values"]["reason"] = printed
    assert ("values", "reason") in set(vle._scored_measured_leaves(observation))
    assert _uncovered_observation_count(bare) == 1
    numbered = _minimal_extract()
    _strip_scored_conditions(numbered)
    numbered["species"]["Fe"]["observations"][0]["values"]["reason"] = 1978.0
    assert _uncovered_observation_count(numbered) == 1
    assert not vle._observation_has_digit_bearing_string(
        {
            "values": {
                "points": [
                    {
                        "point_conditions": {
                            "temperature_K": {
                                "state": {
                                    "tag": StateTag.UNKNOWN.value,
                                    "reason": refusal,
                                }
                            }
                        }
                    }
                ]
            }
        }
    )
    assert vle._observation_has_digit_bearing_string(
        {
            "values": {
                "points": [
                    {
                        "point_conditions": {
                            "temperature_K": {
                                "state": {
                                    "tag": StateTag.VALUE.value,
                                    "reason": printed,
                                }
                            }
                        }
                    }
                ]
            }
        }
    )
    assert not vle._observation_has_digit_bearing_string(
        {
            "point_conditions": {
                "temperature_K": {
                    "state": {
                        "tag": StateTag.UNKNOWN.value,
                        "reason": refusal,
                    }
                }
            }
        }
    )
    assert vle._observation_has_digit_bearing_string(
        {
            "point_conditions": {
                "temperature_K": {
                    "state": {
                        "tag": StateTag.VALUE.value,
                        "reason": printed,
                    }
                }
            }
        }
    )


@pytest.mark.parametrize("printed_key", ["caption", "citation"])
def test_fidelity_non_annotation_string_stays_a_measured_leaf(printed_key):
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["species"]["Fe"]["observations"][0]["values"][printed_key] = (
        "Printed text from the 1978 source table."
    )
    assert _uncovered_observation_count(doc) == 1


_LOCATOR_KEY_SETS = (
    ("source_path",),
    ("quotes_path",),
    ("source_path", "quotes_path"),
    ("record",),
    ("source_path", "record"),
    ("quotes_path", "record"),
)
_TYPED_LOCATOR_REFUSALS = (
    "corpus_root_unset",
    "corpus_prefix_unmounted",
    "corpus_artifact_missing",
    "corpus_path_outside_root",
    "artifact_digest_missing",
    "artifact_digest_mismatch",
)
_TOKEN_ABSENT_OUTCOMES = frozenset({
    "token_absent",
    "digest_valid_token_absent",
    "record_alternate_token_absent",
    "first_open_token_absent",
})
_LOCATOR_KEY_PREFIX = {
    "source_path": "text",
    "quotes_path": "tables",
    "record": "text",
}
_PER_KEY_OUTCOMES = (
    "matched",
    "repository_transcription",
    *_TYPED_LOCATOR_REFUSALS,
    "token_absent",
    "digest_valid_token_absent",
    "corpus_valid_token_present",
)
_CORPUS_FILE_OUTCOMES = {
    "artifact_digest_missing",
    "artifact_digest_mismatch",
    "digest_valid_token_absent",
    "corpus_valid_token_present",
    "record_alternate_open",
    "record_alternate_token_absent",
}
_LOCATOR_OUTCOME_CASES = []
for _keys in _LOCATOR_KEY_SETS:
    _outcomes_by_key = [
        (
            *_PER_KEY_OUTCOMES,
            "record_alternate_open",
            "record_alternate_token_absent",
            "first_open_token_absent",
        )
        if key == "record"
        else _PER_KEY_OUTCOMES
        for key in _keys
    ]
    for _outcomes in itertools.product(*_outcomes_by_key):
        # A locator has one global corpus mount and one source_sha256. Keep
        # only combinations those shared settings can realize, and leave
        # multiple corpus opens to their dedicated refusal test below.
        if sum(outcome in _CORPUS_FILE_OUTCOMES for outcome in _outcomes) > 1:
            continue
        for _corpus_mounted in (False, True):
            for _digest_token in (None, "0.24", "0.25"):
                _mount_required = any(
                    outcome
                    in _CORPUS_FILE_OUTCOMES
                    | {"corpus_artifact_missing", "corpus_prefix_unmounted"}
                    for outcome in _outcomes
                )
                if _mount_required != _corpus_mounted:
                    continue
                if (
                    "corpus_root_unset" in _outcomes
                    and _corpus_mounted
                ):
                    continue
                _realizable = True
                for _outcome in _outcomes:
                    if (
                        _outcome == "artifact_digest_missing"
                        and _digest_token is not None
                    ):
                        _realizable = False
                    elif (
                        _outcome == "artifact_digest_mismatch"
                        and _digest_token is None
                    ):
                        _realizable = False
                    elif (
                        _outcome == "digest_valid_token_absent"
                        and _digest_token != "0.25"
                    ):
                        _realizable = False
                    elif (
                        _outcome == "corpus_valid_token_present"
                        and _digest_token != "0.24"
                    ):
                        _realizable = False
                    elif (
                        _outcome == "record_alternate_token_absent"
                        and _digest_token != "0.25"
                    ):
                        _realizable = False
                    elif (
                        _outcome
                        in {"record_alternate_open", "corpus_valid_token_present"}
                        and _digest_token != "0.24"
                    ):
                        _realizable = False
                    elif (
                        _outcome == "matched"
                        and _digest_token not in {None, "0.24"}
                    ):
                        _realizable = False
                    elif (
                        _outcome in _TOKEN_ABSENT_OUTCOMES
                        and _digest_token not in {None, "0.25"}
                    ):
                        _realizable = False
                # One prefix cannot be both present (missing file or a corpus
                # file) and absent. source_path and record share text/.
                _prefix_created = {
                    _LOCATOR_KEY_PREFIX[key]
                    for key, outcome in zip(_keys, _outcomes)
                    if outcome in _CORPUS_FILE_OUTCOMES | {"corpus_artifact_missing"}
                }
                _prefix_absent = {
                    _LOCATOR_KEY_PREFIX[key]
                    for key, outcome in zip(_keys, _outcomes)
                    if outcome == "corpus_prefix_unmounted"
                }
                if _prefix_created & _prefix_absent:
                    _realizable = False
                if _realizable:
                    _LOCATOR_OUTCOME_CASES.append(
                        (_keys, _outcomes, _corpus_mounted, _digest_token)
                    )
                    break
            else:
                continue
            break
_LOCATOR_OUTCOME_PARAMS = []
for _keys, _outcomes, _corpus_mounted, _digest_token in _LOCATOR_OUTCOME_CASES:
    _expected_source_blind_reason = (
        "source_blind_pin"
        if not all(
            outcome
            in {
                "matched",
                "repository_transcription",
                "corpus_valid_token_present",
                "record_alternate_open",
            }
            for outcome in _outcomes
        )
        else None
    )
    _LOCATOR_OUTCOME_PARAMS.append(
        pytest.param(
            _keys,
            _outcomes,
            _corpus_mounted,
            _digest_token,
            _expected_source_blind_reason,
            id="+".join(
                f"{key}={outcome}" for key, outcome in zip(_keys, _outcomes)
            ),
        )
    )


@pytest.mark.parametrize(
    (
        "declared_keys",
        "outcomes",
        "corpus_mounted",
        "digest_token",
        "expected_source_blind_reason",
    ),
    _LOCATOR_OUTCOME_PARAMS,
)
def test_locator_source_blind_matrix_preserves_address_coverage(
    declared_keys,
    outcomes,
    corpus_mounted,
    digest_token,
    expected_source_blind_reason,
    tmp_path,
    monkeypatch,
):
    """Each key has an independent file under one locator-wide root and digest."""
    repository_root = tmp_path / "repository"
    corpus_root = tmp_path / "corpus"
    doc = _opened_payload_document(tmp_path / "fixture", structured=False)
    locator = doc["fidelity_samples"][0]["locator"]
    locator.clear()
    locator["page"] = 2
    relative_paths = {
        "source_path": "text/source.txt",
        "quotes_path": "tables/quotes.txt",
        "record": "text/record.txt annotation",
    }

    def artifact_text(token: str) -> str:
        return f"line 1\nline 2\nline 3\nline 4\nalpha {token} measured\n"

    def write_artifact(root: Path, path: str, token: str) -> Path:
        artifact = root / path
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(artifact_text(token), encoding="utf-8")
        return artifact

    def write_repository_transcription(path: str) -> Path:
        artifact = repository_root / path
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(
            "repository transcription\nalpha 0.24 measured\n", encoding="utf-8"
        )
        return artifact

    for key, outcome in zip(declared_keys, outcomes):
        relative = relative_paths[key]
        if outcome == "corpus_path_outside_root":
            path = f"{relative.split('/')[0]}/../../outside-{key}.txt"
        else:
            path = relative
        locator[key] = path

        if outcome == "matched":
            write_artifact(repository_root, path, "0.24")
        elif outcome == "repository_transcription":
            write_repository_transcription(path)
        elif outcome == "token_absent":
            write_artifact(repository_root, path, "0.25")
        elif outcome == "artifact_digest_missing":
            write_artifact(corpus_root, path, "0.25")
        elif outcome == "digest_valid_token_absent":
            write_artifact(corpus_root, path, "0.25")
        elif outcome == "corpus_valid_token_present":
            write_artifact(corpus_root, path, "0.24")
        elif outcome == "artifact_digest_mismatch":
            mismatch_token = "0.25" if digest_token == "0.24" else "0.24"
            write_artifact(corpus_root, path, mismatch_token)
        elif outcome == "corpus_root_unset":
            pass
        elif outcome == "corpus_artifact_missing":
            (corpus_root / path).parent.mkdir(parents=True, exist_ok=True)
        elif outcome == "corpus_prefix_unmounted":
            pass
        elif outcome == "corpus_path_outside_root":
            pass
        elif outcome == "record_alternate_open":
            filename = relative.split()[0]
            write_artifact(corpus_root, filename, "0.24")
        elif outcome == "record_alternate_token_absent":
            filename = relative.split()[0]
            write_artifact(corpus_root, filename, "0.25")
        elif outcome == "first_open_token_absent":
            write_artifact(repository_root, relative, "0.25")
            write_artifact(repository_root, relative.split()[0], "0.24")

    if corpus_mounted:
        monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(corpus_root))
    else:
        monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)
    if digest_token is not None:
        locator["source_sha256"] = hashlib.sha256(
            artifact_text(digest_token).encode("utf-8")
        ).hexdigest()

    warnings = vle.fidelity_source_warnings(
        doc, label="locator-key-matrix", artifact_root=repository_root
    )
    source_blind = next(
        (warning for warning in warnings if warning.kind == "source_blind_pin"),
        None,
    )
    assert (source_blind.kind if source_blind else None) == expected_source_blind_reason
    if source_blind:
        expected_reason_codes = set(outcomes) & set(_TYPED_LOCATOR_REFUSALS)
        if any(outcome in _TOKEN_ABSENT_OUTCOMES for outcome in outcomes):
            expected_reason_codes.add("cited_token_absent")
        actual_reason_codes = set().union(*source_blind.reason_codes_by_pin)
        assert actual_reason_codes == expected_reason_codes
        for key, outcome in zip(declared_keys, outcomes):
            if outcome in _TYPED_LOCATOR_REFUSALS:
                assert f"{outcome} ({locator[key]})" in source_blind.detail
        token_absent = any(outcome in _TOKEN_ABSENT_OUTCOMES for outcome in outcomes)
        assert ("not in the cited text" in source_blind.detail) == token_absent

    _assert_refused_sample_still_covers_addressed_observation(
        doc, artifact_root=repository_root
    )

    if declared_keys == ("source_path", "quotes_path") and outcomes == (
        "corpus_root_unset",
        "matched",
    ):
        assert source_blind is not None
        assert "corpus_root_unset" in source_blind.detail
        refusals = vle.certify_extract_source_fidelity(
            doc, label="locator-key-matrix", artifact_root=repository_root
        )
        assert any("corpus_root_unset" in refusal for refusal in refusals)
def test_multiple_corpus_artifacts_refuse_and_keep_address_coverage(
    tmp_path, monkeypatch
):
    repository_root = tmp_path / "repository"
    corpus_root = tmp_path / "corpus"
    doc = _opened_payload_document(tmp_path / "fixture", structured=False)
    locator = doc["fidelity_samples"][0]["locator"]
    locator.clear()
    locator.update(
        {
            "source_path": "text/source.txt",
            "quotes_path": "tables/quotes.txt",
            "page": 2,
        }
    )
    source = corpus_root / "text" / "source.txt"
    quotes = corpus_root / "tables" / "quotes.txt"
    source.parent.mkdir(parents=True)
    quotes.parent.mkdir(parents=True)
    source.write_text("source line\nalpha 0.24 measured\n", encoding="utf-8")
    quotes.write_text("quotes line\nalpha 0.24 measured\n", encoding="utf-8")
    locator["source_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(corpus_root))

    warnings = vle.fidelity_source_warnings(
        doc, label="multiple-corpus-artifacts", artifact_root=repository_root
    )
    source_blind = next(
        warning for warning in warnings if warning.kind == "source_blind_pin"
    )
    assert "multiple_corpus_artifacts" in source_blind.detail
    _assert_refused_sample_still_covers_addressed_observation(
        doc, artifact_root=repository_root
    )
    refusals = vle.certify_extract_source_fidelity(
        doc, label="multiple-corpus-artifacts", artifact_root=repository_root
    )
    assert any("multiple_corpus_artifacts" in refusal for refusal in refusals)
    assert not any("uncovered_observation" in refusal for refusal in refusals)


@pytest.mark.parametrize(
    ("malformed_key", "malformed_value"),
    [("record", None), ("record", 123), ("quotes_path", "")],
)
def test_malformed_declared_locator_key_refuses_but_keeps_address_coverage(
    malformed_key, malformed_value, tmp_path, monkeypatch
):
    repository_root = tmp_path / "repository"
    artifact = repository_root / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        "line 1\nline 2\nline 3\nline 4\nalpha 0.24 measured\n",
        encoding="utf-8",
    )
    doc = _opened_payload_document(tmp_path / "fixture", structured=False)
    doc["fidelity_samples"][0]["locator"][malformed_key] = malformed_value
    monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)

    warnings = vle.fidelity_source_warnings(
        doc, label="malformed-locator-key", artifact_root=repository_root
    )
    source_blind = next(
        warning for warning in warnings if warning.kind == "source_blind_pin"
    )
    assert "locator_key_malformed" in source_blind.detail
    assert malformed_key in source_blind.detail
    _assert_refused_sample_still_covers_addressed_observation(
        doc, artifact_root=repository_root
    )
    refusals = vle.certify_extract_source_fidelity(
        doc, label="malformed-locator-key", artifact_root=repository_root
    )
    assert any("locator_key_malformed" in refusal for refusal in refusals)
    assert not any("uncovered_observation" in refusal for refusal in refusals)


def test_corpus_artifact_is_opened_and_digest_is_recorded(tmp_path, monkeypatch):
    doc = _corpus_pin_document(tmp_path)
    artifact = tmp_path / "text" / "paper.txt"
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    doc["fidelity_samples"][0]["locator"]["source_sha256"] = digest
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(tmp_path))

    assert vle.fidelity_source_warnings(doc, label="corpus-pin") == []
    assert vle.certify_extract_source_fidelity(doc, label="corpus-pin") == []
    assert doc["fidelity_samples"][0]["locator"] == {
        "source_path": "text/paper.txt",
        "line_range": "5-5",
        "page": 2,
        "source_sha256": digest,
    }


def test_unset_corpus_root_is_typed_and_keeps_source_blind_count(
    tmp_path, monkeypatch
):
    artifact = tmp_path / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("line 1\nline 2\nline 3\nline 4\nalpha 0.24 measured\n")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    doc = _corpus_pin_document(tmp_path, source_sha256=digest)
    monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)

    warning = _source_blind_warning(doc)
    assert warning.count == 1
    assert warning.reason_codes_by_pin == (frozenset({"corpus_root_unset"}),)
    assert "corpus_root_unset" in warning.detail
    _assert_refused_sample_still_covers_addressed_observation(doc)
    refusals = vle.certify_extract_source_fidelity(doc, label="corpus-pin")
    assert any("corpus_root_unset" in refusal for refusal in refusals)


def test_missing_corpus_artifact_is_typed(tmp_path, monkeypatch):
    doc = _corpus_pin_document(
        tmp_path,
        source_sha256="0" * 64,
        source_path="text/missing.txt",
    )
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(tmp_path))

    assert "corpus_artifact_missing" in _source_blind_warning(doc).detail
    _assert_refused_sample_still_covers_addressed_observation(doc)


def test_corpus_path_outside_root_is_typed(tmp_path, monkeypatch):
    doc = _corpus_pin_document(
        tmp_path,
        source_sha256="0" * 64,
        source_path="../outside.txt",
    )
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(tmp_path))

    assert "corpus_path_outside_root" in _source_blind_warning(doc).detail
    _assert_refused_sample_still_covers_addressed_observation(doc)


@pytest.mark.parametrize(
    ("link_target", "expected_reason"),
    [
        ("../implementation.py", "artifact_not_source"),
        ("../raw/implementation.py", "artifact_not_source"),
        ("../../outside.txt", "corpus_path_outside_root"),
    ],
)
def test_corpus_symlink_target_must_remain_eligible_source(
    link_target, expected_reason, tmp_path, monkeypatch
):
    corpus_root = tmp_path / "corpus"
    doc = _corpus_pin_document(corpus_root)
    source_link = corpus_root / "text" / "paper.txt"
    source_link.unlink()
    target = (source_link.parent / link_target).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "line 1\nline 2\nline 3\nline 4\nalpha 0.24 measured\n",
        encoding="utf-8",
    )
    source_link.symlink_to(link_target)
    doc["fidelity_samples"][0]["locator"]["source_sha256"] = hashlib.sha256(
        target.read_bytes()
    ).hexdigest()
    repository_root = tmp_path / "repository"
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(corpus_root))

    warning = next(
        warning
        for warning in vle.fidelity_source_warnings(
            doc, label="corpus-symlink", artifact_root=repository_root
        )
        if warning.kind == "source_blind_pin"
    )
    assert expected_reason in warning.detail
    _assert_refused_sample_still_covers_addressed_observation(
        doc, artifact_root=repository_root
    )


def test_corpus_artifact_requires_digest(tmp_path, monkeypatch):
    doc = _corpus_pin_document(tmp_path)
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(tmp_path))

    assert "artifact_digest_missing" in _source_blind_warning(doc).detail
    _assert_refused_sample_still_covers_addressed_observation(doc)


def test_corpus_artifact_digest_mismatch_is_typed(tmp_path, monkeypatch):
    doc = _corpus_pin_document(tmp_path, source_sha256="0" * 64)
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(tmp_path))

    assert "artifact_digest_mismatch" in _source_blind_warning(doc).detail
    _assert_refused_sample_still_covers_addressed_observation(doc)


def test_fidelity_corpus_pin_ratchets_only_when_mounted(tmp_path, monkeypatch):
    corpus_root = tmp_path / "corpus"
    doc = _corpus_pin_document(corpus_root)
    artifact = corpus_root / "text" / "paper.txt"
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    locator = doc["fidelity_samples"][0]["locator"]
    locator["source_sha256"] = digest
    documents = [("fixture-corpus-pin", doc)]

    monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)
    totals, _extract_counts, mount_dependent_pins, _details = (
        _fidelity_warning_totals(documents)
    )
    assert totals["source_blind_pin"] - mount_dependent_pins == 0
    assert mount_dependent_pins == 1
    with pytest.raises(pytest.skip.Exception, match="1 mount-dependent pins"):
        require_fidelity_corpus_root(None, mount_dependent_pins)

    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(corpus_root))
    _assert_corpus_pins_open(documents)

    locator["source_sha256"] = "0" * 64
    with pytest.raises(AssertionError, match="artifact_digest_mismatch"):
        _assert_corpus_pins_open(documents)


def test_partial_corpus_mount_verifies_present_prefix_only(tmp_path, monkeypatch):
    """tables/ is checked. An absent text/ prefix is unverified, not a failure.

    The text pin carries a wrong digest on purpose. A sparse mount must not
    turn that into artifact_digest_mismatch, and must not skip the tables pin.
    """
    corpus_root = tmp_path / "corpus"
    tables_doc = _corpus_pin_document(corpus_root, source_path="tables/paper.txt")
    text_file = corpus_root / "text" / "paper.txt"
    blob = text_file.read_bytes()
    tables_file = corpus_root / "tables" / "paper.txt"
    tables_file.parent.mkdir(parents=True)
    tables_file.write_bytes(blob)
    text_file.unlink()
    text_file.parent.rmdir()
    digest = hashlib.sha256(blob).hexdigest()
    tables_locator = tables_doc["fidelity_samples"][0]["locator"]
    tables_locator["source_sha256"] = digest
    text_doc = copy.deepcopy(tables_doc)
    text_locator = text_doc["fidelity_samples"][0]["locator"]
    text_locator["source_path"] = "text/paper.txt"
    text_locator["source_sha256"] = "0" * 64
    documents = [("tables-pin", tables_doc), ("text-pin", text_doc)]
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(corpus_root))

    text_warning = _source_blind_warning(text_doc)
    assert text_warning.reason_codes_by_pin == (
        frozenset({"corpus_prefix_unmounted"}),
    )
    tally = _assert_corpus_pins_open(documents)
    assert tally.verified_opens == 1
    assert tally.unverified_pins == 1
    assert tally.unverified_by_prefix == {"text": 1}

    tables_locator["source_sha256"] = "0" * 64
    with pytest.raises(AssertionError, match="artifact_digest_mismatch"):
        _assert_corpus_pins_open(documents)

    with pytest.raises(pytest.skip.Exception, match=r"text=1"):
        _assert_corpus_pins_open([("text-pin", text_doc)])


def test_mixed_locator_absent_token_fails_with_unmounted_prefix(
    tmp_path, monkeypatch
):
    """tables/ is mounted and the token is absent. text/ is not on the mount.

    The unmounted prefix must not exempt the absent token.
    """
    repository_root = tmp_path / "repository"
    corpus_root = tmp_path / "corpus"
    doc = _opened_payload_document(tmp_path / "fixture", structured=False)
    tables = corpus_root / "tables" / "quotes.txt"
    tables.parent.mkdir(parents=True)
    tables.write_text("alpha 0.25 measured\n", encoding="utf-8")
    locator = doc["fidelity_samples"][0]["locator"]
    locator.clear()
    locator.update(
        {
            "source_path": "text/source.txt",
            "quotes_path": "tables/quotes.txt",
            "page": 2,
            "source_sha256": hashlib.sha256(tables.read_bytes()).hexdigest(),
        }
    )
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(corpus_root))

    tally = vle.CorpusMountTally()
    warnings = vle.fidelity_source_warnings(
        doc,
        label="mixed-locator",
        artifact_root=repository_root,
        corpus_mount=tally,
    )
    warning = next(item for item in warnings if item.kind == "source_blind_pin")
    assert warning.reason_codes_by_pin == (
        frozenset({"corpus_prefix_unmounted", "cited_token_absent"}),
    )
    assert tally.unverified_pins == 0
    assert tally.verified_opens == 0
    with pytest.raises(AssertionError, match="not in the cited text"):
        _assert_corpus_pins_open(
            [("mixed-locator", doc)], artifact_root=repository_root
        )


def test_repository_transcription_token_miss_fails_unmounted(
    tmp_path, monkeypatch
):
    """A repository transcription that lacks the token is not mount-dependent.

    The same locator also cites a corpus path. With the root unset that
    path is corpus_root_unset, and the token miss must keep the pin a failure.
    """
    repository_root = tmp_path / "repository"
    transcription = repository_root / "text" / "transcription.txt"
    transcription.parent.mkdir(parents=True)
    transcription.write_text(
        "repository transcription\nalpha 0.25 measured\n", encoding="utf-8"
    )
    doc = _opened_payload_document(tmp_path / "fixture", structured=False)
    locator = doc["fidelity_samples"][0]["locator"]
    locator.clear()
    locator.update(
        {
            "source_path": "text/transcription.txt",
            "quotes_path": "tables/quotes.txt",
            "page": 2,
        }
    )
    monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)

    totals, _extract_counts, mount_dependent_pins, _details = (
        _fidelity_warning_totals(
            [("repository-token-miss", doc)], artifact_root=repository_root
        )
    )
    warnings = vle.fidelity_source_warnings(
        doc, label="repository-token-miss", artifact_root=repository_root
    )
    warning = next(item for item in warnings if item.kind == "source_blind_pin")
    assert warning.reason_codes_by_pin == (
        frozenset({"cited_token_absent", "corpus_root_unset"}),
    )
    assert totals["source_blind_pin"] == 1
    assert mount_dependent_pins == 0


def test_repository_override_missing_artifact_refuses_without_corpus_root(
    tmp_path, monkeypatch
):
    corpus_root = tmp_path / "corpus"
    doc = _corpus_pin_document(corpus_root)
    digest = hashlib.sha256(
        (corpus_root / "text" / "paper.txt").read_bytes()
    ).hexdigest()
    doc["fidelity_samples"][0]["locator"]["source_sha256"] = digest
    repository_root = tmp_path / "repository"
    monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)

    errors = _promotion_errors("index", doc, repository_root, monkeypatch)

    assert errors
    assert "corpus_root_unset" in "\n".join(errors)
    _assert_refused_sample_still_covers_addressed_observation(
        doc, artifact_root=repository_root
    )


def test_existing_repository_quotes_path_opens_without_corpus_root(
    tmp_path, monkeypatch
):
    doc = _opened_payload_document(tmp_path, structured=False)
    quotes = tmp_path / "tables" / "quotes.txt"
    quotes.parent.mkdir(parents=True, exist_ok=True)
    quotes.write_text("alpha 0.24 measured\n", encoding="utf-8")
    doc["fidelity_samples"][0]["locator"] = {
        "quotes_path": "tables/quotes.txt",
        "page": 2,
    }
    monkeypatch.delenv("REGOLITH_CORPUS_ROOT", raising=False)

    assert vle.fidelity_source_warnings(doc, label="repo-quotes", artifact_root=tmp_path) == []
    assert vle.certify_extract_source_fidelity(
        doc, label="repo-quotes", artifact_root=tmp_path
    ) == []


@pytest.mark.parametrize(
    ("locator_key", "relative_path"),
    [("quotes_path", "tables/quotes.txt"), ("record", "text/paper.txt")],
)
def test_non_source_path_locators_resolve_from_mounted_corpus(
    locator_key, relative_path, tmp_path, monkeypatch
):
    corpus_root = tmp_path / "corpus"
    repository_root = tmp_path / "repository"
    doc = _opened_payload_document(corpus_root, structured=False)
    artifact = corpus_root / relative_path
    if locator_key == "quotes_path":
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("alpha 0.24 measured\n", encoding="utf-8")
    locator = doc["fidelity_samples"][0]["locator"]
    locator.clear()
    locator[locator_key] = relative_path
    locator["page"] = 2
    locator["source_sha256"] = hashlib.sha256(artifact.read_bytes()).hexdigest()
    monkeypatch.setenv("REGOLITH_CORPUS_ROOT", str(corpus_root))

    assert vle.fidelity_source_warnings(
        doc, label=f"corpus-{locator_key}", artifact_root=repository_root
    ) == []
    assert vle.certify_extract_source_fidelity(
        doc, label=f"corpus-{locator_key}", artifact_root=repository_root
    ) == []


@pytest.mark.parametrize("digest", ["A" * 64, "a" * 63, "g" * 64, 123])
def test_source_sha256_locator_requires_lowercase_64_digit_hex(digest):
    assert not vle._locator_ok(
        {"source_path": "text/paper.txt", "source_sha256": digest}
    )
    assert not vle._locator_ok({"source_sha256": "a" * 64})


def _source_locator(root: Path, text: str) -> dict:
    artifact = root / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(text, encoding="utf-8")
    return {"source_path": "text/paper.txt", "page": 2}


def _values_pin_document(
    root: Path,
    *,
    values: object,
    pins: list[tuple[str | None, object]],
    source_text: str,
    structured: bool,
) -> dict:
    """Attested pins of ``values``. ``None`` as the field pins the whole payload."""
    locator = _source_locator(root, source_text)
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    doc["species"]["Fe"]["observations"][0]["values"] = copy.deepcopy(values)
    samples = []
    for field, value in pins:
        if structured:
            sample: dict = {
                "species": "Fe",
                "observable": "alpha",
                "observation_id": "fe_alpha_1",
                "value": copy.deepcopy(value),
                "reviewed_by": "independent reviewer",
                "reviewed_on": "2026-11-10",
                "locator": dict(locator),
            }
            if field is not None:
                if field.startswith("["):
                    # ``[0]`` indexes the values list. A dotted tail is a path pin.
                    bracket, _sep, rest = field.partition("]")
                    if rest:
                        raise AssertionError(field)
                    sample["index"] = int(bracket[1:])
                else:
                    sample["field"] = field
        else:
            path = "species.Fe.observations[fe_alpha_1].values"
            if field is not None:
                # ``[0]`` and ``[0].P_Pa`` sit on the values segment itself.
                path = f"{path}{field}" if field.startswith("[") else f"{path}.{field}"
            sample = {
                "path": path,
                "value": copy.deepcopy(value),
                "reviewed_by": "independent reviewer",
                "reviewed_on": "2026-11-10",
                "locator": dict(locator),
            }
        samples.append(sample)
    doc["fidelity_samples"] = samples
    return doc


# Literal payloads. The source text is not derived from the unchecked number.
_MEASURED_PIN_CASES = {
    "descriptive_quantity": {
        "values": {"quantity": "alpha", "alpha": 0.91},
        "pins": [("quantity", "alpha")],
        "source_text": "alpha 0.24 measured\n",
        "structured": False,
    },
    "descriptive_quantity_structured": {
        "values": {"quantity": "alpha", "alpha": 0.91},
        "pins": [("quantity", "alpha")],
        "source_text": "alpha 0.24 measured\n",
        "structured": True,
    },
    # Literal citation. The sibling is the string ".91", the spelling in
    # centolanzi-1966 figure legends. The artifact names the label only.
    "leading_decimal_label": {
        "values": {"quantity": "alpha", "alpha": ".91"},
        "pins": [("quantity", "alpha")],
        "source_text": "alpha\n",
        "structured": False,
    },
    "leading_decimal_label_structured": {
        "values": {"quantity": "alpha", "alpha": ".91"},
        "pins": [("quantity", "alpha")],
        "source_text": "alpha\n",
        "structured": True,
    },
    "partial_number": {
        "values": {"alpha": 0.91, "beta": 0.5},
        "pins": [("alpha", 0.91)],
        "source_text": "alpha 0.91 measured\n",
        "structured": False,
    },
    "partial_number_structured": {
        "values": {"alpha": 0.91, "beta": 0.5},
        "pins": [("alpha", 0.91)],
        "source_text": "alpha 0.91 measured\n",
        "structured": True,
    },
    "printed_string_beside_number": {
        "values": {"alpha": 0.91, "printed": "0.24 mol"},
        "pins": [("printed", "0.24 mol")],
        "source_text": "0.24 mol\n",
        "structured": False,
    },
    "series_element": {
        "values": {"series": [0.2, 0.5]},
        "pins": [("series[0]", 0.2)],
        "source_text": "0.2\n",
        "structured": False,
    },
    "numeric_beside_label": {
        "values": {"quantity": "alpha", "alpha": 0.91},
        "pins": [("alpha", 0.91)],
        "source_text": "alpha 0.91 measured\n",
        "structured": False,
    },
    "numeric_beside_label_structured": {
        "values": {"quantity": "alpha", "alpha": 0.91},
        "pins": [("alpha", 0.91)],
        "source_text": "alpha 0.91 measured\n",
        "structured": True,
    },
    "leading_decimal_pinned": {
        "values": {"quantity": "alpha", "alpha": ".91"},
        "pins": [("alpha", ".91")],
        "source_text": "legend .91\n",
        "structured": False,
    },
    "leading_decimal_pinned_structured": {
        "values": {"quantity": "alpha", "alpha": ".91"},
        "pins": [("alpha", ".91")],
        "source_text": "legend .91\n",
        "structured": True,
    },
    "split_two_numbers": {
        "values": {"alpha": 0.91, "beta": 0.5},
        "pins": [("alpha", 0.91), ("beta", 0.5)],
        "source_text": "0.91\n0.5\n",
        "structured": False,
    },
    # Literal citation. Both stored numbers are 0.24. The artifact names alpha
    # twice and never beta. Two alpha pins must not supply beta's occurrence.
    "duplicate_alpha_pins": {
        "values": {"alpha": 0.24, "beta": 0.24},
        "pins": [("alpha", 0.24), ("alpha", 0.24)],
        "source_text": "alpha 0.24 measured\nalpha 0.24 measured\n",
        "structured": False,
    },
    "duplicate_alpha_pins_structured": {
        "values": {"alpha": 0.24, "beta": 0.24},
        "pins": [("alpha", 0.24), ("alpha", 0.24)],
        "source_text": "alpha 0.24 measured\nalpha 0.24 measured\n",
        "structured": True,
    },
    "equal_siblings_split": {
        "values": {"alpha": 0.24, "beta": 0.24},
        "pins": [("alpha", 0.24), ("beta", 0.24)],
        "source_text": "alpha 0.24 measured\nbeta 0.24 measured\n",
        "structured": False,
    },
    "equal_siblings_split_structured": {
        "values": {"alpha": 0.24, "beta": 0.24},
        "pins": [("alpha", 0.24), ("beta", 0.24)],
        "source_text": "alpha 0.24 measured\nbeta 0.24 measured\n",
        "structured": True,
    },
    "equal_siblings_whole": {
        "values": {"alpha": 0.24, "beta": 0.24},
        "pins": [(None, {"alpha": 0.24, "beta": 0.24})],
        "source_text": "alpha 0.24 measured\nbeta 0.24 measured\n",
        "structured": False,
    },
    "equal_siblings_whole_structured": {
        "values": {"alpha": 0.24, "beta": 0.24},
        "pins": [(None, {"alpha": 0.24, "beta": 0.24})],
        "source_text": "alpha 0.24 measured\nbeta 0.24 measured\n",
        "structured": True,
    },
}


def _defect_document(pin_class: str, root: Path) -> dict:
    """One input class. Pass classes are ``_PASS_PIN_CLASSES``."""
    if pin_class in _MEASURED_PIN_CASES:
        spec = _MEASURED_PIN_CASES[pin_class]
        return _values_pin_document(root, **spec)
    if pin_class == "structured_context":
        # Structured selectors also read context rows. That pin must not cover
        # the scored observation, even when the artifact contains the text.
        doc = _opened_payload_document(root, structured=True)
        doc["species"]["Fe"]["context"] = [
            {
                "observation_id": "fe_bench_note",
                "type": "apparatus",
                "locator": {"page": 3, "section": "experimental"},
                "units": "as printed",
                "values": {"furnace": "muffle"},
            }
        ]
        sample = doc["fidelity_samples"][0]
        sample["observation_id"] = "fe_bench_note"
        sample["observable"] = "apparatus"
        sample["field"] = "furnace"
        sample["value"] = "muffle"
        sample["locator"] = {"source_path": "text/paper.txt", "page": 3}
        artifact = root / "text" / "paper.txt"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("muffle\n", encoding="utf-8")
        return doc
    doc = _opened_payload_document(root, structured=pin_class == "structured_payload")
    sample = doc["fidelity_samples"][0]
    if pin_class in ("opened_payload", "structured_payload"):
        return doc
    if pin_class == "equipment_pin":
        doc["species"]["Fe"]["observations"][0]["equipment"] = {
            "sample_mass_g": {"value": 0.24, "locator": {"page": 1}}
        }
        sample["path"] = (
            "species.Fe.observations[fe_alpha_1].equipment.sample_mass_g.value"
        )
        sample["value"] = 0.24
        return doc
    if pin_class == "metadata_id":
        sample["path"] = "species.Fe.observations[fe_alpha_1].observation_id"
        sample["value"] = "fe_alpha_1"
        artifact = root / "text" / "paper.txt"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("fe_alpha_1\n", encoding="utf-8")
        sample["locator"] = {"source_path": "text/paper.txt", "page": 2}
        return doc
    if pin_class == "numeric_index":
        sample["path"] = "species.Fe.observations[0].values.alpha"
        return doc
    if pin_class == "second_observation":
        extra = copy.deepcopy(doc["species"]["Fe"]["observations"][0])
        extra["observation_id"] = "fe_alpha_2"
        extra["values"] = {"alpha": 0.31}
        doc["species"]["Fe"]["observations"].append(extra)
        return doc
    if pin_class == "pilot_note":
        sample["note"] = (
            "auto fidelity sample from first observation payload (pilot migration)"
        )
        return doc
    if pin_class == "missing_reviewer":
        del sample["reviewed_by"]
        return doc
    if pin_class == "missing_date":
        del sample["reviewed_on"]
        return doc
    if pin_class == "missing_locator":
        del sample["locator"]
        sample["note"] = "locatable only by note"
        return doc
    if pin_class == "prose_locator":
        sample["locator"] = {"page": 2, "table": "1"}
        return doc
    if pin_class == "artifact_missing":
        sample["locator"] = {"source_path": "missing.txt", "page": 2}
        return doc
    if pin_class == "value_absent":
        artifact = root / "text" / "paper.txt"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("line 1\nno numeric payload here\n", encoding="utf-8")
        sample["locator"] = {"source_path": "text/paper.txt", "page": 2}
        return doc
    if pin_class == "pdf_artifact":
        artifact = root / "text" / "paper.txt"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(b"%PDF-1.4\nnot text\n")
        return doc
    if pin_class == "path_escape":
        sample["locator"] = {"source_path": "../paper.txt", "page": 2}
        return doc
    if pin_class == "copied_value":
        sample["value"] = 0.91
        doc["species"]["Fe"]["observations"][0]["values"]["alpha"] = 0.91
        return doc
    if pin_class == "context_pin":
        doc["species"]["Fe"]["context"] = [
            {
                "observation_id": "fe_bench_note",
                "type": "apparatus",
                "locator": {"page": 3, "section": "experimental"},
                "units": "as printed",
                "values": {"furnace": "muffle"},
            }
        ]
        sample["path"] = "species.Fe.context[fe_bench_note].values.furnace"
        sample["value"] = "muffle"
        artifact = root / "text" / "paper.txt"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("muffle\n", encoding="utf-8")
        sample["locator"] = {"source_path": "text/paper.txt", "page": 3}
        return doc
    raise AssertionError(pin_class)


_PASS_PIN_CLASSES = (
    "opened_payload",
    "structured_payload",
    "numeric_beside_label",
    "numeric_beside_label_structured",
    "split_two_numbers",
    "equal_siblings_split",
    "equal_siblings_split_structured",
    "equal_siblings_whole",
    "equal_siblings_whole_structured",
    "leading_decimal_pinned",
    "leading_decimal_pinned_structured",
)
_DEFECT_PIN_CLASSES = (
    "equipment_pin",
    "metadata_id",
    "numeric_index",
    "second_observation",
    "pilot_note",
    "missing_reviewer",
    "missing_date",
    "missing_locator",
    "prose_locator",
    "artifact_missing",
    "value_absent",
    "pdf_artifact",
    "path_escape",
    "copied_value",
    "context_pin",
    "structured_context",
    "descriptive_quantity",
    "descriptive_quantity_structured",
    "partial_number",
    "partial_number_structured",
    "printed_string_beside_number",
    "series_element",
    "duplicate_alpha_pins",
    "duplicate_alpha_pins_structured",
    "leading_decimal_label",
    "leading_decimal_label_structured",
)
_DEFECT_KIND = {
    "equipment_pin": "uncovered_observation",
    "metadata_id": "uncovered_observation",
    "numeric_index": "uncovered_observation",
    "second_observation": "uncovered_observation",
    "pilot_note": "auto_migrated_pilot_pin",
    "missing_reviewer": "unattested_sample",
    "missing_date": "unattested_sample",
    "missing_locator": "unattested_sample",
    "prose_locator": "source_blind_pin",
    "artifact_missing": "source_blind_pin",
    "value_absent": "source_blind_pin",
    "pdf_artifact": "source_blind_pin",
    "path_escape": "source_blind_pin",
    "copied_value": "source_blind_pin",
    "context_pin": "uncovered_observation",
    "structured_context": "uncovered_observation",
    "descriptive_quantity": "uncovered_observation",
    "descriptive_quantity_structured": "uncovered_observation",
    "partial_number": "uncovered_observation",
    "partial_number_structured": "uncovered_observation",
    "printed_string_beside_number": "uncovered_observation",
    "series_element": "uncovered_observation",
    "duplicate_alpha_pins": "uncovered_observation",
    "duplicate_alpha_pins_structured": "uncovered_observation",
    "leading_decimal_label": "uncovered_observation",
    "leading_decimal_label_structured": "uncovered_observation",
}
_PROMOTION_ENTRIES = (
    "certify",
    "validate",
    "load_require_valid",
    "load_skip_valid",
    "graduation",
    "index",
)


def _promotion_errors(entry: str, doc: dict, root: Path, monkeypatch) -> list[str]:
    """Every promoter. Empty means the extract was accepted as reviewed."""
    reviewed = copy.deepcopy(doc)
    reviewed["review_status"] = "reviewed"
    if entry == "certify":
        return vle.certify_extract_source_fidelity(
            reviewed, label="pin", artifact_root=root
        )
    if entry == "validate":
        return vle.validate_extract_document(
            reviewed,
            expected_source_id=reviewed["source_id"],
            artifact_root=root,
        )
    if entry in ("load_require_valid", "load_skip_valid"):
        folder = root / entry
        folder.mkdir()
        (folder / "fixture-source.yaml").write_text(
            yaml.safe_dump(reviewed), encoding="utf-8"
        )
        try:
            loaded = em.load_extracts(
                folder,
                require_valid=entry == "load_require_valid",
                artifact_root=root,
            )
        except SystemExit as exc:
            return [str(exc)]
        if any(item.get("review_status") == "reviewed" for item in loaded):
            return []
        return ["reviewed status was not propagated"]
    if entry == "graduation":
        extracts = root / "policy-extracts"
        extracts.mkdir()
        (extracts / "fixture-source.yaml").write_text(
            yaml.safe_dump(reviewed), encoding="utf-8"
        )
        policy = {
            "schema_version": "literature_extract_fidelity_policy.v1",
            "policy": "ENFORCED_FOR_NEW",
            "closed_set_source_ids": ["fixture-source"],
            "active_pre_policy_source_ids": [],
            "graduated_pre_policy_source_ids": ["fixture-source"],
        }
        ledger = {
            "schema_version": "literature_extract_fidelity_graduation_ledger.v1",
            "graduated_pre_policy_source_ids": ["fixture-source"],
        }
        policy_path = root / "policy.yaml"
        ledger_path = root / "ledger.yaml"
        policy_path.write_text(yaml.safe_dump(policy), encoding="utf-8")
        ledger_path.write_text(yaml.safe_dump(ledger), encoding="utf-8")
        monkeypatch.setattr(vle, "EXTRACTS_DIR", extracts)
        _policy, errors = vle.load_fidelity_policy(
            policy_path,
            graduated_ledger_path=ledger_path,
            artifact_root=root,
        )
        return [error for error in errors if "source certification refused" in error]
    if entry == "index":
        literature = root / "data" / "literature" / "extracts"
        literature.mkdir(parents=True, exist_ok=True)
        (literature / "fixture-source.yaml").write_text(
            yaml.safe_dump(reviewed), encoding="utf-8"
        )
        spec = importlib.util.spec_from_file_location(
            "literature_index_fidelity",
            REPO_ROOT / "data" / "literature" / "build_index.py",
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            loaded = module.load_extracts(root)
        except ValueError as exc:
            return [str(exc)]
        status = loaded["fixture-source"]["files"][0]["review_status"]
        if status == "reviewed":
            return []
        return [f"index recorded {status}"]
    raise AssertionError(entry)


@pytest.mark.parametrize("pin_class", _PASS_PIN_CLASSES)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_source_certification_accepts_only_an_opened_payload_pin(
    pin_class: str, entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Both addressing modes pass every promoter when the artifact contains the value."""
    doc = _defect_document(pin_class, tmp_path)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    assert errors == [], (pin_class, entry, errors)


@pytest.mark.parametrize("pin_class", _DEFECT_PIN_CLASSES)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_source_certification_refuses_every_unopened_or_uncovered_pin(
    pin_class: str, entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """No promoter accepts a reviewed extract that misses the payload or the source."""
    doc = _defect_document(pin_class, tmp_path)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    assert errors, (pin_class, entry)
    if entry == "certify":
        assert _DEFECT_KIND[pin_class] in "\n".join(errors)
        # A caller-supplied empty warning list is not a waiver.
        waived = vle.certify_extract_source_fidelity(
            doc,
            label="pin",
            warnings=[],
            artifact_root=tmp_path,
        )
        assert waived
        assert _DEFECT_KIND[pin_class] in "\n".join(waived)


@pytest.mark.parametrize(
    "pin_class",
    [name for name in _DEFECT_PIN_CLASSES if name != "metadata_id"],
)
def test_draft_defects_stay_schema_valid_and_warn(pin_class: str, tmp_path: Path):
    """The committed corpus may stay schema-valid. The hole is a typed warning."""
    doc = _defect_document(pin_class, tmp_path)
    doc["review_status"] = "draft"
    errors = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        artifact_root=tmp_path,
    )
    assert errors == [], (pin_class, errors)
    warnings = vle.fidelity_source_warnings(
        doc, label="draft", artifact_root=tmp_path
    )
    assert any(warning.kind == _DEFECT_KIND[pin_class] for warning in warnings)


# Every leaf class a ``values`` payload can hold. The oracle below is the
# invariant, written separately from the gate: a measured leaf is a finite
# int, a finite float, or a string that contains any digit [0-9], at its
# address under ``values``. A label with no digit is not a leaf. The
# scanner below is not the gate regex, and the expected token is the
# spelling a case constructs. A bool and a label are not leaves. A pin
# covers an address only when that address is the pin or a descendant of
# it. Repeating one address does not cover a sibling that stores the same
# number.
_ORACLE_TOKEN_SIGNS = frozenset("+-\u00b1\u2213")
_ORACLE_BEFORE_BLOCK = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.+\u00b1\u2213-"
)
# A period is not in this set. It extends a token only when a digit
# follows, which ``_oracle_after_blocks`` decides. Sentence punctuation
# must not swallow the number.
_ORACLE_AFTER_BLOCK = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
)


def _oracle_after_blocks(text: str, end: int) -> bool:
    """True when the character after a candidate token extends it.

    Independent of the gate. A period extends only when a digit follows,
    so ``1`` remains a token of ``the value is 1.``.
    """
    if end >= len(text):
        return False
    ch = text[end]
    if ch == ".":
        nxt = text[end + 1] if end + 1 < len(text) else ""
        return len(nxt) == 1 and nxt.isdigit()
    return ch in _ORACLE_AFTER_BLOCK


def _oracle_fold_signs(text: str) -> str:
    """Fold the sign catalog onto ASCII. Distinct signs stay themselves."""
    folded = text
    for _name, sign, kind in _CERTIFICATION_SIGNS:
        if kind == "minus" and sign != "-":
            folded = folded.replace(sign, "-")
        elif kind == "plus" and sign != "+":
            folded = folded.replace(sign, "+")
    return folded


def _oracle_mantissa_end(text: str, index: int) -> int | None:
    size = len(text)
    if index >= size:
        return None
    if text[index] == ".":
        cursor = index + 1
        if cursor >= size or not text[cursor].isdigit():
            return None
        cursor += 1
        while cursor < size and text[cursor].isdigit():
            cursor += 1
        return cursor
    if not text[index].isdigit():
        return None
    cursor = index + 1
    while cursor < size and text[cursor].isdigit():
        cursor += 1
    if (
        cursor < size
        and text[cursor] == "."
        and cursor + 1 < size
        and text[cursor + 1].isdigit()
    ):
        cursor += 2
        while cursor < size and text[cursor].isdigit():
            cursor += 1
    return cursor


def _oracle_exponent_end(text: str, index: int) -> int | None:
    cursor = index + 1
    size = len(text)
    if cursor < size and text[cursor] in _ORACLE_TOKEN_SIGNS:
        cursor += 1
    if cursor >= size or not text[cursor].isdigit():
        return None
    cursor += 1
    while cursor < size and text[cursor].isdigit():
        cursor += 1
    return cursor


def _oracle_numeric_tokens(text: str) -> list[str]:
    """Numeric tokens in ``text``. This scanner does not call the gate."""
    folded = _oracle_fold_signs(text)
    tokens: list[str] = []
    index = 0
    size = len(folded)
    while index < size:
        if index > 0 and folded[index - 1] in _ORACLE_BEFORE_BLOCK:
            index += 1
            continue
        start = index
        cursor = index
        if folded[cursor] in _ORACLE_TOKEN_SIGNS:
            cursor += 1
        end = _oracle_mantissa_end(folded, cursor)
        if end is None:
            index = start + 1
            continue
        if end < size and folded[end] in "eE":
            exponent = _oracle_exponent_end(folded, end)
            if exponent is None:
                index = start + 1
                continue
            end = exponent
        if _oracle_after_blocks(folded, end):
            index = start + 1
            continue
        if end == start:
            index = start + 1
            continue
        tokens.append(folded[start:end])
        index = end
    return tokens


_EVIDENCE_LEAF_CATALOG = (
    ("alpha", 0.91),
    ("count", 3),
    ("flag", True),
    ("quantity", "alpha"),
    ("printed", "0.24 mol"),
    ("legend", ".19"),
    ("series", [0.2, 0.5]),
)
_ORACLE_TEMPERATURE_KEYS = ("T_K", "T", "temperature_K", "temp_K")


def _oracle_measured_addresses(
    value: object, prefix: tuple[object, ...] = ()
) -> list[tuple[object, ...]]:
    """Independent address rule. The gate's walker is not consulted."""
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [prefix]
    if isinstance(value, float):
        if not math.isfinite(value):
            return []
        return [prefix]
    if isinstance(value, str):
        if any(ch in "0123456789" for ch in value):
            return [prefix]
        return []
    if isinstance(value, dict):
        found: list[tuple[object, ...]] = []
        for key, child in value.items():
            found.extend(_oracle_measured_addresses(child, prefix + (key,)))
        return found
    if isinstance(value, list):
        found = []
        for index, child in enumerate(value):
            found.extend(_oracle_measured_addresses(child, prefix + (index,)))
        return found
    return []


def _oracle_pin_address(field: str | None, *, structured: bool) -> tuple[object, ...]:
    """Address of one ``_values_pin_document`` field. ``None`` is the payload."""
    if field is None:
        return ()
    if structured:
        if field.startswith("["):
            bracket, _sep, rest = field.partition("]")
            if rest or not bracket[1:].isdigit():
                raise AssertionError(field)
            return (int(bracket[1:]),)
        return (field,)
    steps: list[object] = []
    text = field
    if text.startswith("["):
        end = text.find("]")
        inner = text[1:end]
        if end < 0 or not inner.isdigit():
            raise AssertionError(field)
        steps.append(int(inner))
        text = text[end + 1 :]
        if text.startswith("."):
            text = text[1:]
        elif text:
            raise AssertionError(field)
        if not text:
            return tuple(steps)
    for segment in text.split("."):
        bracket_at = segment.find("[")
        if bracket_at < 0:
            steps.append(segment)
            continue
        if segment.count("[") != 1 or not segment.endswith("]"):
            raise AssertionError(segment)
        key = segment[:bracket_at]
        inner = segment[bracket_at + 1 : -1]
        if not key or not inner.isdigit():
            raise AssertionError(segment)
        steps.append(key)
        steps.append(int(inner))
    return tuple(steps)


def _oracle_addresses_cover(
    required: list[tuple[object, ...]],
    pins: list[tuple[str | None, object]],
    *,
    structured: bool,
) -> bool:
    """True when every required address has a pin that is it or its ancestor."""
    if not required:
        return True
    covered: set[tuple[object, ...]] = set()
    for field, _pinned in pins:
        pin_address = _oracle_pin_address(field, structured=structured)
        for leaf in required:
            if leaf[: len(pin_address)] == pin_address:
                covered.add(leaf)
    return set(required) <= covered


def _source_text_for(value: object) -> list[str]:
    """Lines that contain each pinned scalar as the gate's token grammar reads it."""
    if isinstance(value, bool):
        return ["true" if value else "false"]
    if isinstance(value, (int, float)):
        return [str(value)]
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        lines: list[str] = []
        for child in value.values():
            lines.extend(_source_text_for(child))
        return lines
    if isinstance(value, (list, tuple)):
        lines = []
        for child in value:
            lines.extend(_source_text_for(child))
        return lines
    return []


def _value_at_address(
    values: object, field: str, *, structured: bool
) -> object:
    """Payload node at the oracle address of ``field``. Independent of the gate."""
    current = values
    for step in _oracle_pin_address(field, structured=structured):
        current = current[step]  # type: ignore[index]
    return current


def _oracle_temperature_index(points: object, target: object) -> int | None:
    """First point whose temperature key matches. Independent of the gate."""
    wanted = float(target)  # type: ignore[arg-type]
    if not isinstance(points, list):
        return None
    for index, point in enumerate(points):
        if not isinstance(point, dict):
            continue
        for key in _ORACLE_TEMPERATURE_KEYS:
            if key not in point:
                continue
            try:
                seen = float(point[key])
            except (TypeError, ValueError):
                continue
            if math.isclose(seen, wanted, rel_tol=0.0, abs_tol=1e-6):
                return index
    return None


def _selector_pin_address(values: object, extra: dict) -> tuple[object, ...]:
    if "index" in extra:
        address: tuple[object, ...] = (int(extra["index"]),)
    else:
        target = extra["T_K"] if "T_K" in extra else extra["T"]
        found = _oracle_temperature_index(values, target)
        if found is None:
            raise AssertionError(extra)
        address = (found,)
    if "field" in extra:
        address = address + (extra["field"],)
    return address


def _structured_selector_document(
    root: Path,
    *,
    values: object,
    pins: list[tuple[dict, object]],
    source_text: str,
) -> dict:
    """Structured index or temperature pins. ``pins`` is (selector, value)."""
    locator = _source_locator(root, source_text)
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    doc["species"]["Fe"]["observations"][0]["values"] = copy.deepcopy(values)
    samples = []
    for extra, value in pins:
        sample = {
            "species": "Fe",
            "observable": "alpha",
            "observation_id": "fe_alpha_1",
            "value": copy.deepcopy(value),
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": dict(locator),
        }
        sample.update(extra)
        samples.append(sample)
    doc["fidelity_samples"] = samples
    return doc


def _check_temperature_addresses(root: Path, failures: list[str]) -> None:
    """Equal P_Pa at two points. Repeating one point's P_Pa does not cover the other.

    The temperatures differ, so they are pinned on their own addresses. A value
    count still sees two 0.24 leaves and would accept the repeated pin.
    """
    for key in _ORACLE_TEMPERATURE_KEYS:
        values = [
            {key: 1700.0, "P_Pa": 0.24},
            {key: 1800.0, "P_Pa": 0.24},
        ]
        sample_temperature = "T" if key == "T" else "T_K"
        both_temperatures = [
            ({sample_temperature: 1700.0, "field": key}, 1700.0),
            ({sample_temperature: 1800.0, "field": key}, 1800.0),
        ]
        repeated = both_temperatures + [
            ({sample_temperature: 1700.0, "field": "P_Pa"}, 0.24),
            ({sample_temperature: 1700.0, "field": "P_Pa"}, 0.24),
        ]
        covered = both_temperatures + [
            ({sample_temperature: 1700.0, "field": "P_Pa"}, 0.24),
            ({sample_temperature: 1800.0, "field": "P_Pa"}, 0.24),
        ]
        for label, pins in (("repeat", repeated), ("each", covered)):
            required = _oracle_measured_addresses(values)
            got: set[tuple[object, ...]] = set()
            for extra, _value in pins:
                pin_address = _selector_pin_address(values, extra)
                for leaf in required:
                    if leaf[: len(pin_address)] == pin_address:
                        got.add(leaf)
            expect_cover = set(required) <= got
            source = "\n".join(
                line for _extra, value in pins for line in _source_text_for(value)
            ) + "\n"
            doc = _structured_selector_document(
                root, values=values, pins=pins, source_text=source
            )
            errors = vle.certify_extract_source_fidelity(
                doc, label="temperature", artifact_root=root
            )
            if expect_cover:
                if errors:
                    failures.append(f"temperature {key} {label} expected cover: {errors}")
                continue
            if "uncovered_observation" not in "\n".join(errors):
                failures.append(
                    f"temperature {key} {label} expected uncovered: {errors}"
                )

    # Structured index + field. Four equal numbers, three addresses.
    values = [
        {"P_Pa": 0.24, "other": 0.24},
        {"P_Pa": 0.24, "other": 0.24},
    ]
    repeated_index = [
        ({"index": 0, "field": "P_Pa"}, 0.24),
        ({"index": 0, "field": "P_Pa"}, 0.24),
        ({"index": 1, "field": "P_Pa"}, 0.24),
        ({"index": 1, "field": "other"}, 0.24),
    ]
    source = "0.24\n"
    doc = _structured_selector_document(
        root, values=values, pins=repeated_index, source_text=source
    )
    errors = vle.certify_extract_source_fidelity(
        doc, label="index-field", artifact_root=root
    )
    if "uncovered_observation" not in "\n".join(errors):
        failures.append(f"structured index field expected uncovered: {errors}")


def test_measured_number_coverage_enumerates_every_leaf_class(tmp_path: Path):
    """Invariant: a measured leaf is covered only at its own address.

    The matrix is every non-empty subset of the leaf catalog, each single
    field and the whole payload, in both addressing modes. A split pair of
    pins must cover when each measured field is pinned and must refuse when
    one measured field is left out. Equal numbers at two addresses are a
    separate class: repeating one address does not cover the other, including
    nested keys, list indexes, and a field under an index.
    """
    names = [name for name, _value in _EVIDENCE_LEAF_CATALOG]
    catalog = dict(_EVIDENCE_LEAF_CATALOG)
    failures: list[str] = []

    def check(case: str, values: object, pins: list[tuple[str | None, object]], *, structured: bool) -> None:
        required = _oracle_measured_addresses(values)
        # No measured leaf: any values pin covers, because nothing is unchecked.
        expect_cover = _oracle_addresses_cover(required, pins, structured=structured)
        source = "\n".join(
            line for _field, pinned in pins for line in _source_text_for(pinned)
        ) + "\n"
        doc = _values_pin_document(
            tmp_path,
            values=values,
            pins=pins,
            source_text=source,
            structured=structured,
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label="leaf", artifact_root=tmp_path
        )
        if expect_cover:
            if errors:
                failures.append(f"{case} structured={structured} expected cover: {errors}")
            return
        joined = "\n".join(errors)
        if "uncovered_observation" not in joined:
            failures.append(f"{case} structured={structured} expected uncovered: {errors}")

    for size in range(1, len(names) + 1):
        for chosen in itertools.combinations(names, size):
            values = {name: catalog[name] for name in chosen}
            for name in chosen:
                for structured in (False, True):
                    check(
                        f"field {chosen} pin {name}",
                        values,
                        [(name, catalog[name])],
                        structured=structured,
                    )
            for structured in (False, True):
                check(
                    f"whole {chosen}",
                    values,
                    [(None, values)],
                    structured=structured,
                )
            measured_fields = [
                name
                for name in chosen
                if _oracle_measured_addresses(catalog[name])
            ]
            if len(measured_fields) >= 2:
                check(
                    f"split {chosen}",
                    values,
                    [(name, catalog[name]) for name in measured_fields],
                    structured=False,
                )
                omitted = measured_fields[:-1]
                check(
                    f"split-omit {chosen} without {measured_fields[-1]}",
                    values,
                    [(name, catalog[name]) for name in omitted],
                    structured=False,
                )

    # One element of a series, and one index of a list payload.
    check(
        "series element",
        {"series": [0.2, 0.5]},
        [("series[0]", 0.2)],
        structured=False,
    )
    list_doc = _values_pin_document(
        tmp_path,
        values=[0.2, 0.5],
        pins=[(None, [0.2, 0.5])],
        source_text="0.2\n0.5\n",
        structured=True,
    )
    whole_list = vle.certify_extract_source_fidelity(
        list_doc, label="leaf", artifact_root=tmp_path
    )
    if whole_list:
        failures.append(f"whole list expected cover: {whole_list}")
    list_doc["fidelity_samples"] = [
        {
            "species": "Fe",
            "observable": "alpha",
            "observation_id": "fe_alpha_1",
            "index": 0,
            "value": 0.2,
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": {"source_path": "text/paper.txt", "page": 2},
        }
    ]
    (tmp_path / "text" / "paper.txt").write_text("0.2\n", encoding="utf-8")
    indexed = vle.certify_extract_source_fidelity(
        list_doc, label="leaf", artifact_root=tmp_path
    )
    if "uncovered_observation" not in "\n".join(indexed):
        failures.append(f"list index expected uncovered: {indexed}")

    # Same stored number, two addresses. The oracle refuses a repeated address
    # and accepts one pin per address or one ancestor pin.
    same = 0.24
    point = {"P_Pa": same, "other": same}
    collision_cases = (
        ("siblings", {"alpha": same, "beta": same}, ("alpha", "beta"), False),
        ("siblings-structured", {"alpha": same, "beta": same}, ("alpha", "beta"), True),
        (
            "nested",
            {"pair": {"alpha": same, "beta": same}},
            ("pair.alpha", "pair.beta"),
            False,
        ),
        ("series", {"series": [same, same]}, ("series[0]", "series[1]"), False),
        ("ints", {"count": 3, "copies": 3}, ("count", "copies"), False),
        (
            "printed",
            {"left": "0.24 mol", "right": "0.24 mol"},
            ("left", "right"),
            False,
        ),
        (
            "leading-decimal",
            {"left": ".24", "right": ".24"},
            ("left", "right"),
            False,
        ),
        (
            "triple",
            {"alpha": same, "beta": same, "gamma": same},
            ("alpha", "beta", "gamma"),
            False,
        ),
        ("list-root", [same, same], ("[0]", "[1]"), False),
        ("list-root-structured", [same, same], ("[0]", "[1]"), True),
        (
            "index-field",
            [point, dict(point)],
            ("[0].P_Pa", "[0].other", "[1].P_Pa", "[1].other"),
            False,
        ),
        (
            "label-and-equals",
            {"quantity": "alpha", "alpha": same, "beta": same},
            ("alpha", "beta"),
            False,
        ),
    )
    for case, values, fields, structured in collision_cases:
        leaves = {
            field: _value_at_address(values, field, structured=structured)
            for field in fields
        }
        # Repeat the first address once per measured leaf. A value count sees
        # enough copies; the address oracle still misses every other address.
        copies = len(_oracle_measured_addresses(values))
        first = fields[0]
        check(
            f"repeat {case}",
            values,
            [(first, leaves[first])] * copies,
            structured=structured,
        )
        check(
            f"each {case}",
            values,
            [(field, leaves[field]) for field in fields],
            structured=structured,
        )
        check(
            f"ancestor {case}",
            values,
            [(None, values)],
            structured=structured,
        )
    # Nested parent is an ancestor that is not the whole payload.
    nested = {"pair": {"alpha": same, "beta": same}}
    check(
        "nested parent",
        nested,
        [("pair", nested["pair"])],
        structured=False,
    )
    check(
        "series parent",
        {"series": [same, same]},
        [("series", [same, same])],
        structured=False,
    )
    # Two pins of the first index's first field, plus both fields of the second
    # index, still leave the first index's other field unchecked. Four equal
    # numbers would satisfy a value count.
    check(
        "index-field repeated sibling",
        [point, dict(point)],
        [
            ("[0].P_Pa", same),
            ("[0].P_Pa", same),
            ("[1].P_Pa", same),
            ("[1].other", same),
        ],
        structured=False,
    )

    _check_temperature_addresses(tmp_path, failures)

    assert failures == []


def test_duplicate_alpha_pins_leave_equal_beta_uncovered(tmp_path: Path):
    """Literal: two attested pins of ``values.alpha`` do not cover ``values.beta``.

    Both stored numbers are 0.24. The artifact cites alpha twice and does not
    cite beta. Counting the number 0.24 would accept the extract.
    """
    spec = _MEASURED_PIN_CASES["duplicate_alpha_pins"]
    assert spec["source_text"] == "alpha 0.24 measured\nalpha 0.24 measured\n"
    assert "beta" not in spec["source_text"]
    doc = _values_pin_document(tmp_path, **spec)
    errors = vle.certify_extract_source_fidelity(
        doc, label="dup-alpha", artifact_root=tmp_path
    )
    joined = "\n".join(errors)
    assert "uncovered_observation" in joined
    assert "source_blind_pin" not in joined


def _temperature_range_document(root: Path, *, pin_range: bool) -> dict:
    """Reviewer row: opened alpha pin, unpinned ``T_range_K: [2000, 2300]``.

    The artifact cites alpha and does not cite the temperature bounds.
    """
    artifact = root / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("alpha 0.24 measured\n", encoding="utf-8")
    doc = _minimal_extract()
    doc["review_status"] = "reviewed"
    observation = doc["species"]["Fe"]["observations"][0]
    observation["values"] = {"alpha": 0.24}
    observation["T_range_K"] = [2000, 2300]
    locator = {"source_path": "text/paper.txt", "line_range": "1-1", "page": 2}
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_1].values.alpha",
            "value": 0.24,
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": dict(locator),
        }
    ]
    if pin_range:
        artifact.write_text("alpha 0.24 measured\n2000\n2300\n", encoding="utf-8")
        doc["fidelity_samples"].append(
            {
                "path": "species.Fe.observations[fe_alpha_1].T_range_K",
                "value": [2000, 2300],
                "reviewed_by": "independent reviewer",
                "reviewed_on": "2026-11-10",
                "locator": {
                    "source_path": "text/paper.txt",
                    "line_range": "1-3",
                    "page": 2,
                },
            }
        )
    return doc


@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_unpinned_temperature_range_refuses_every_promoter(
    entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An opened alpha pin does not cover a sibling ``T_range_K``.

    This is the kems-008 temperature-range hole: the stored bounds can be
    wrong and every promoter still accepts the extract when coverage only
    walks ``values``.
    """
    doc = _temperature_range_document(tmp_path, pin_range=False)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    assert errors, (entry, errors)
    if entry == "certify":
        joined = "\n".join(errors)
        assert "uncovered_observation" in joined
        assert "source_blind_pin" not in joined
    draft = copy.deepcopy(doc)
    draft["review_status"] = "draft"
    draft_errors = vle.validate_extract_document(
        draft,
        expected_source_id="fixture-source",
        artifact_root=tmp_path,
    )
    assert draft_errors == [], (entry, draft_errors)
    warnings = vle.fidelity_source_warnings(
        draft, label="draft", artifact_root=tmp_path
    )
    assert any(warning.kind == "uncovered_observation" for warning in warnings)


@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_pinned_temperature_range_passes_every_promoter(
    entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A path pin of the whole range covers both bounds when the artifact has them."""
    doc = _temperature_range_document(tmp_path, pin_range=True)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    assert errors == [], (entry, errors)


def _scored_condition_document(
    root: Path,
    *,
    condition_key: str,
    condition_value: object,
    values: object,
    pins: list[tuple[str, str | None, object]],
    source_lines: tuple[str, ...],
) -> dict:
    """One Fe observation plus the listed attested pins.

    A pin is ``("path", path, value)`` or ``("structured", None, value)``.
    ``source_lines`` is the literal artifact, not a copy of an unpinned leaf.
    """
    artifact = root / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("\n".join(source_lines) + "\n", encoding="utf-8")
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    observation = doc["species"]["Fe"]["observations"][0]
    observation["values"] = copy.deepcopy(values)
    if condition_value is not None:
        observation[condition_key] = copy.deepcopy(condition_value)
    locator = {"source_path": "text/paper.txt", "page": 2}
    samples = []
    for kind, path, value in pins:
        sample: dict = {
            "value": copy.deepcopy(value),
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": dict(locator),
        }
        if kind == "structured":
            sample.update(
                {
                    "species": "Fe",
                    "observable": "alpha",
                    "observation_id": "fe_alpha_1",
                    "field": "alpha",
                }
            )
        elif kind == "path":
            sample["path"] = path
        else:
            raise AssertionError(kind)
        samples.append(sample)
    doc["fidelity_samples"] = samples
    return doc


def test_scored_condition_coverage_enumerates_every_condition(tmp_path: Path):
    """Invariant: every scored condition leaf is covered only at its address.

    The matrix is every key in ``_SCORED_NUMERIC_CONDITIONS``, each input
    class of that key (range, scalar, nested state, locator page, equal
    siblings), and both addressing modes for ``values``. Expected results
    are written on the case. A values-only oracle does not decide them.
    """
    alpha_path = "species.Fe.observations[fe_alpha_1].values.alpha"
    values_alpha = ("path", alpha_path, 0.24)
    structured_alpha = ("structured", None, 0.24)
    alpha_lines = ("alpha 0.24 measured",)
    failures: list[str] = []
    seen: set[str] = set()

    def check(
        case: str,
        key: str,
        condition: object,
        pins: list[tuple[str, str | None, object]],
        lines: tuple[str, ...],
        expect: str,
        *,
        values: object = None,
        mutate=None,
    ) -> None:
        seen.add(key)
        doc = _scored_condition_document(
            tmp_path,
            condition_key=key,
            condition_value=condition,
            values={"alpha": 0.24} if values is None else values,
            pins=pins,
            source_lines=lines,
        )
        if mutate is not None:
            mutate(doc)
        errors = vle.certify_extract_source_fidelity(
            doc, label=case, artifact_root=tmp_path
        )
        joined = "\n".join(errors)
        if expect == "cover":
            if errors:
                failures.append(f"{case} expected cover: {errors}")
            return
        if expect == "uncovered":
            if "uncovered_observation" not in joined:
                failures.append(f"{case} expected uncovered: {errors}")
            if "source_blind_pin" in joined:
                failures.append(f"{case} source_blind masked coverage: {errors}")
            return
        if expect == "source_blind":
            if "source_blind_pin" not in joined or "uncovered_observation" in joined:
                failures.append(f"{case} expected source_blind only: {errors}")
            return
        raise AssertionError(expect)

    distinct = [2000, 2300]
    whole = ("path", "species.Fe.observations[fe_alpha_1].T_range_K", distinct)
    bound0 = ("path", "species.Fe.observations[fe_alpha_1].T_range_K[0]", 2000)
    bound1 = ("path", "species.Fe.observations[fe_alpha_1].T_range_K[1]", 2300)
    check(
        "T_range values only",
        "T_range_K",
        distinct,
        [values_alpha],
        alpha_lines,
        "uncovered",
    )
    check(
        "T_range whole",
        "T_range_K",
        distinct,
        [values_alpha, whole],
        ("alpha 0.24 measured", "2000", "2300"),
        "cover",
    )
    check(
        "T_range one bound",
        "T_range_K",
        distinct,
        [values_alpha, bound0],
        ("alpha 0.24 measured", "2000"),
        "uncovered",
    )
    check(
        "T_range both bounds",
        "T_range_K",
        distinct,
        [values_alpha, bound0, bound1],
        ("alpha 0.24 measured", "2000", "2300"),
        "cover",
    )
    check(
        "T_range structured values",
        "T_range_K",
        distinct,
        [structured_alpha],
        alpha_lines,
        "uncovered",
    )
    check(
        "T_range structured plus path",
        "T_range_K",
        distinct,
        [structured_alpha, whole],
        ("alpha 0.24 measured", "2000", "2300"),
        "cover",
    )
    check(
        "T_range numeric index",
        "T_range_K",
        distinct,
        [
            values_alpha,
            ("path", "species.Fe.observations[0].T_range_K", distinct),
        ],
        ("alpha 0.24 measured", "2000", "2300"),
        "uncovered",
    )
    check(
        "T_range condition only",
        "T_range_K",
        distinct,
        [whole],
        ("2000", "2300"),
        "uncovered",
    )
    check(
        "T_range copied into values",
        "T_range_K",
        distinct,
        [
            (
                "path",
                "species.Fe.observations[fe_alpha_1].values",
                {"alpha": 0.24, "bounds": distinct},
            )
        ],
        ("alpha 0.24 measured", "2000", "2300"),
        "uncovered",
        values={"alpha": 0.24, "bounds": [2000, 2300]},
    )
    equal = [1700.0, 1700.0]
    equal0 = ("path", "species.Fe.observations[fe_alpha_1].T_range_K[0]", 1700.0)
    equal1 = ("path", "species.Fe.observations[fe_alpha_1].T_range_K[1]", 1700.0)
    check(
        "T_range equal bound repeated",
        "T_range_K",
        equal,
        [values_alpha, equal0, equal0],
        ("alpha 0.24 measured", "1700.0", "1700.0"),
        "uncovered",
    )
    check(
        "T_range equal both bounds",
        "T_range_K",
        equal,
        [values_alpha, equal0, equal1],
        ("alpha 0.24 measured", "1700.0", "1700.0"),
        "cover",
    )
    printed = ["2000", "2300"]
    check(
        "T_range printed strings unpinned",
        "T_range_K",
        printed,
        [values_alpha],
        alpha_lines,
        "uncovered",
    )
    check(
        "T_range printed strings pinned",
        "T_range_K",
        printed,
        [
            values_alpha,
            ("path", "species.Fe.observations[fe_alpha_1].T_range_K", printed),
        ],
        ("alpha 0.24 measured", "2000", "2300"),
        "cover",
    )
    check(
        "T_range copied wrong bounds",
        "T_range_K",
        distinct,
        [values_alpha, whole],
        ("alpha 0.24 measured", "1700", "1800"),
        "source_blind",
    )

    for key, number in (
        ("T_K", 1700.0),
        ("T_C", 1427),
        ("temperature_C", "1427"),
        ("temp_C", 1427.0),
    ):
        condition_pin = (
            "path",
            f"species.Fe.observations[fe_alpha_1].{key}",
            number,
        )
        number_line = str(number)
        check(
            f"{key} values only",
            key,
            number,
            [values_alpha],
            alpha_lines,
            "uncovered",
        )
        check(
            f"{key} pinned",
            key,
            number,
            [values_alpha, condition_pin],
            ("alpha 0.24 measured", number_line),
            "cover",
        )
        check(
            f"{key} structured values",
            key,
            number,
            [structured_alpha],
            alpha_lines,
            "uncovered",
        )
        check(
            f"{key} condition only",
            key,
            number,
            [condition_pin],
            (number_line,),
            "uncovered",
        )

    nested = {
        "temperature_K": {
            "state": {"tag": "value", "value": 1773},
            "locator": {"page": 4},
        }
    }
    state_pin = (
        "path",
        "species.Fe.observations[fe_alpha_1].point_conditions.temperature_K.state.value",
        1773,
    )
    page_pin = (
        "path",
        "species.Fe.observations[fe_alpha_1].point_conditions.temperature_K.locator.page",
        4,
    )
    check(
        "point_conditions values only",
        "point_conditions",
        nested,
        [values_alpha],
        alpha_lines,
        "uncovered",
    )
    check(
        "point_conditions state value",
        "point_conditions",
        nested,
        [values_alpha, state_pin],
        ("alpha 0.24 measured", "1773"),
        "cover",
    )
    check(
        "point_conditions locator page",
        "point_conditions",
        nested,
        [values_alpha, page_pin],
        ("alpha 0.24 measured", "4"),
        "uncovered",
    )
    check(
        "point_conditions whole",
        "point_conditions",
        nested,
        [
            values_alpha,
            ("path", "species.Fe.observations[fe_alpha_1].point_conditions", nested),
        ],
        ("alpha 0.24 measured", "value", "1773", "4"),
        "cover",
    )
    siblings = {
        "temperature_K": {"state": {"tag": "value", "value": 1700}},
        "reference_temperature_K": {"state": {"tag": "value", "value": 1700}},
    }
    sibling_a = (
        "path",
        "species.Fe.observations[fe_alpha_1].point_conditions.temperature_K.state.value",
        1700,
    )
    sibling_b = (
        "path",
        "species.Fe.observations[fe_alpha_1].point_conditions.reference_temperature_K.state.value",
        1700,
    )
    check(
        "point_conditions equal sibling repeated",
        "point_conditions",
        siblings,
        [values_alpha, sibling_a, sibling_a],
        ("alpha 0.24 measured", "1700", "1700"),
        "uncovered",
    )
    check(
        "point_conditions equal siblings split",
        "point_conditions",
        siblings,
        [values_alpha, sibling_a, sibling_b],
        ("alpha 0.24 measured", "1700", "1700"),
        "cover",
    )
    unknown = {
        "temperature_K": {
            "state": {"tag": "unknown", "reason": "not printed"},
            "locator": {"page": 4, "published_page": 199},
        }
    }
    check(
        "point_conditions locator is not a leaf",
        "point_conditions",
        unknown,
        [values_alpha],
        alpha_lines,
        "cover",
    )
    bare = {"temperature_K": 1773}
    check(
        "point_conditions bare number",
        "point_conditions",
        bare,
        [
            values_alpha,
            (
                "path",
                "species.Fe.observations[fe_alpha_1].point_conditions.temperature_K",
                1773,
            ),
        ],
        ("alpha 0.24 measured", "1773"),
        "cover",
    )
    check(
        "point_conditions bare number unpinned",
        "point_conditions",
        bare,
        [values_alpha],
        alpha_lines,
        "uncovered",
    )

    def add_magnesium(doc: dict) -> None:
        doc["species"]["Mg"] = {
            "observations": [
                {
                    "observation_id": "mg_alpha_1",
                    "type": "alpha",
                    "locator": {"table": "1", "page": 2},
                    "units": "dimensionless",
                    "values": {"alpha": 0.24},
                    "T_range_K": [2000, 2300],
                }
            ]
        }

    check(
        "second species",
        "T_range_K",
        distinct,
        [values_alpha, whole],
        ("alpha 0.24 measured", "2000", "2300"),
        "uncovered",
        mutate=add_magnesium,
    )

    def add_context_range(doc: dict) -> None:
        doc["species"]["Fe"]["context"] = [
            {
                "observation_id": "fe_bench_note",
                "type": "apparatus",
                "locator": {"page": 3, "section": "experimental"},
                "units": "as printed",
                "values": {"furnace": "muffle"},
                "T_range_K": [2000, 2300],
            }
        ]

    check(
        "context range does not cover scored range",
        "T_range_K",
        distinct,
        [
            values_alpha,
            (
                "path",
                "species.Fe.context[fe_bench_note].T_range_K",
                distinct,
            ),
        ],
        ("alpha 0.24 measured", "2000", "2300"),
        "uncovered",
        mutate=add_context_range,
    )

    missing = set(vle._SCORED_NUMERIC_CONDITIONS) - seen
    assert not missing, missing
    assert failures == []


# Literal source text, written independently of the pin. A helper that copies
# the pin into the artifact cannot show these refusals.
_TOKEN_CASES = (
    ("exact_float", 0.24, "alpha 0.24 measured\n", True),
    ("parens", 0.24, "alpha (0.24)\n", True),
    ("comma", 0.24, "alpha 0.24, next\n", True),
    ("leading_minus", 0.24, "alpha -0.24 measured\n", False),
    ("leading_plus", 0.24, "alpha +0.24 measured\n", False),
    # Literal U+2212. The pin is 0.24 and the artifact contains only −0.24.
    ("unicode_minus", 0.24, "alpha \u22120.24 measured\n", False),
    ("unicode_minus_same_sign", -0.24, "delta \u22120.24 measured\n", True),
    ("exponent_neg", 0.24, "alpha 0.24e-5 measured\n", False),
    ("exponent_pos", 0.24, "alpha 0.24E+2 measured\n", False),
    ("exponent_bare", 0.24, "alpha 0.24e5 measured\n", False),
    ("longer_prefix", 0.24, "alpha 10.24 measured\n", False),
    ("longer_suffix", 0.24, "alpha 0.241 measured\n", False),
    ("glued_ident", 0.24, "alpha x0.24 measured\n", False),
    ("float_one_against_bare", 1.0, "ratio 1 only\n", False),
    ("float_one_exact", 1.0, "ratio 1.0 only\n", True),
    ("float_one_exponent", 1.0, "ratio 1.0e0 only\n", False),
    ("int_exact", 1, "count 1 sample\n", True),
    ("int_leading_minus", 1, "count -1 sample\n", False),
    ("int_exponent", 1, "count 1e-5 sample\n", False),
    ("int_decimal", 1, "count 1.0 sample\n", False),
    ("int_longer_prefix", 1, "count 21 sample\n", False),
    ("int_longer_suffix", 1, "count 10 sample\n", False),
    ("neg_float_exact", -0.24, "delta -0.24 measured\n", True),
    ("neg_float_unsigned", -0.24, "delta 0.24 measured\n", False),
    ("string_exact", "0.24", "alpha 0.24 measured\n", True),
    ("string_minus", "0.24", "alpha -0.24 measured\n", False),
    ("string_exponent", "0.24", "alpha 0.24e-5 measured\n", False),
    ("string_one_against_bare", "1.0", "ratio 1 only\n", False),
    # Literal citation. ".24" is not "-.24", "10.24", or ".24e-5".
    ("leading_decimal_exact", ".24", "alpha .24 measured\n", True),
    ("leading_decimal_opposite_sign", ".24", "alpha -.24 measured\n", False),
    ("leading_decimal_unicode_minus", ".24", "alpha \u2212.24 measured\n", False),
    ("leading_decimal_unicode_same", "-.24", "delta \u2212.24 measured\n", True),
    ("leading_decimal_longer", ".24", "alpha 10.24 measured\n", False),
    ("leading_decimal_exponent_exact", ".24e-5", "alpha .24e-5 measured\n", True),
    ("leading_decimal_exponent_truncated", ".24", "alpha .24e-5 measured\n", False),
    # Literal neighbour. format(this, ".16g") is "0.24", a different float.
    ("rounded_neighbour", 0.24000000000000002, "alpha 0.24 measured\n", False),
    (
        "rounded_neighbour_exact",
        0.24000000000000002,
        "alpha 0.24000000000000002 measured\n",
        True,
    ),
    # The whole stored value. "1 K" is not "1 KPa", and 1 is not "1,000".
    ("spaced_unit_exact", "1 K", "1 K\n", True),
    ("spaced_unit_tail", "1 K", "1 KPa\n", False),
    ("grouped_int", 1, "1,000\n", False),
    ("grouped_string_exact", "1,000", "1,000\n", True),
    ("grouped_string_tail", "1,000", "1,000,000\n", False),
    ("micro_tail", "1", "1µ\n", False),
    ("degree_tail", "1", "1°\n", False),
    # Sentence punctuation. The period has no following digit, so it does
    # not extend the token. Integer 1 and the string "1" both certify.
    ("sentence_period_int", 1, "the value is 1.\n", True),
    ("sentence_period_string", "1", "the value is 1.\n", True),
    ("sentence_period_then_word", 1, "the value is 1. Next\n", True),
    ("sentence_period_float", 0.24, "alpha 0.24.\n", True),
    ("sentence_period_string_float", "0.24", "alpha 0.24.\n", True),
    # Prose keeps the digit-grouping boundary. The same bytes in a CSV
    # certify per cell; here the comma is not a delimiter.
    ("prose_adjacent_decimals", 0.91, "0.91,0.92\n", False),
    ("prose_adjacent_decimals_second", 0.92, "0.91,0.92\n", False),
    # Digit groups join only on U+2009, U+202F, or U+00A0. An ASCII space
    # is two measurements. The first group is 1-3 digits. Each group after
    # it is exactly three. Not an exponent or a fraction.
    ("digit_group_space", 1550, "from 1 550 °C to\n", False),
    ("digit_group_ascii_head", 1, "from 1 100 °C to\n", True),
    ("digit_group_ascii_tail", 100, "from 1 100 °C to\n", True),
    ("digit_group_ascii_joined", 1100, "from 1 100 °C to\n", False),
    ("digit_group_thin", 1550, "from 1\u2009550 °C to\n", True),
    ("digit_group_narrow", 1550, "from 1\u202f550 °C to\n", True),
    ("digit_group_nbsp", 1650, "from 1\u00a0650 °C to\n", True),
    ("digit_group_thin_1650", 1650, "from 1\u2009650 °C to\n", True),
    ("digit_group_longer_head", 12345, "12\u2009345\n", True),
    ("digit_group_ascii_longer", 12345, "12 345\n", False),
    ("digit_group_not_two_numbers", 1234, "12 34\n", False),
    ("digit_group_short_tail", 155, "1 55\n", False),
    ("digit_group_ascii_own_token", 1, "from 1 550 °C to\n", True),
    ("digit_group_decimal_stays", 6.98, "6.98 100\n", True),
    ("digit_group_exponent", 10, "1e0 001\n", False),
    ("digit_group_fraction", 15000, "1.5 000\n", False),
    ("digit_group_trailing_exponent", 1550000, "1 550e3\n", False),
)


def _literal_source_document(root: Path, pin: object, source_text: str) -> dict:
    """One attested pin. ``source_text`` is a literal, not derived from ``pin``."""
    artifact = root / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(source_text, encoding="utf-8")
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    doc["species"]["Fe"]["observations"][0]["values"] = {"alpha": pin}
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_1].values.alpha",
            "value": pin,
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": {"source_path": "text/paper.txt", "page": 2},
        }
    ]
    return doc


@pytest.mark.parametrize(
    ("case_name", "pin", "source_text", "accepts"),
    _TOKEN_CASES,
    ids=[row[0] for row in _TOKEN_CASES],
)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_complete_numeric_token_is_required_at_every_promoter(
    case_name: str,
    pin: object,
    source_text: str,
    accepts: bool,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Invariant: sign and exponent belong to the certified token.

    ``0.24`` is not ``-0.24`` or ``0.24e-5``. ``1.0`` is not ``1``.
    ``.24`` is not ``-.24``. ``0.24000000000000002`` is not ``0.24``.
    Every promoter calls ``certify_extract_source_fidelity``. Drafts stay
    schema-valid and carry a typed ``source_blind_pin`` warning.
    """
    doc = _literal_source_document(tmp_path, pin, source_text)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    if accepts:
        assert errors == [], (case_name, entry, errors)
        return
    assert errors, (case_name, entry)
    if entry != "certify":
        return
    assert "source_blind_pin" in "\n".join(errors)
    draft = copy.deepcopy(doc)
    draft["review_status"] = "draft"
    draft_errors = vle.validate_extract_document(
        draft,
        expected_source_id="fixture-source",
        artifact_root=tmp_path,
    )
    assert draft_errors == [], (case_name, draft_errors)
    warnings = vle.fidelity_source_warnings(
        draft, label="draft", artifact_root=tmp_path
    )
    assert any(warning.kind == "source_blind_pin" for warning in warnings)


# Mantissa classes the certification token claims to recognize. A leading
# decimal is one of them. The expected token is the spelling built here.
_NUMERIC_MANTISSAS = ("0", "24", "0.24", "1.0", "10.24", ".24", ".5", ".91")
_NUMERIC_SIGNS = ("", "-", "+")
_NUMERIC_EXPONENTS = ("", "e-5", "E+2")


def _opposite_numeric_spelling(spelling: str) -> str:
    """The other sign of ``spelling``. Independent of the gate."""
    if spelling.startswith("-"):
        return spelling[1:]
    if spelling.startswith("+"):
        return "-" + spelling[1:]
    return "-" + spelling


def _spelling_preserves_float(spelling: str, leaf: float) -> bool:
    """True when ``spelling`` is this float. Not the gate's spelling helper."""
    if "." not in spelling and "e" not in spelling.lower():
        return False
    try:
        parsed = float(spelling)
    except ValueError:
        return False
    return parsed == leaf and math.copysign(1.0, parsed) == math.copysign(1.0, leaf)


def test_measured_leaf_oracle_does_not_call_the_gate_scanner():
    """The coverage oracle has its own scanner, so a shared regex cannot hide a hole."""
    for function in (_oracle_measured_addresses, _oracle_numeric_tokens):
        source = inspect.getsource(function)
        assert "vle." not in source
        assert "_NUMERIC_TOKEN_RE" not in source
        assert "_citation_token_matches" not in source


def test_every_numeric_spelling_certifies_only_its_exact_token(tmp_path: Path):
    """Invariant: a stored number certifies only as that complete token.

    The matrix is every mantissa class (integer, fraction, leading decimal),
    every sign (none, minus, plus), and every exponent class (none, negative,
    positive). The expected token is the constructed spelling. A label pin
    does not cover a sibling leading decimal. ``.24`` is not ``-.24`` or
    ``.241``.
    """
    failures: list[str] = []
    for mantissa in _NUMERIC_MANTISSAS:
        for sign in _NUMERIC_SIGNS:
            for exponent in _NUMERIC_EXPONENTS:
                spelling = f"{sign}{mantissa}{exponent}"
                context = f"alpha {spelling} measured"
                expected = [spelling]
                oracle = _oracle_numeric_tokens(context)
                gate = [match.group(0) for match in vle._citation_token_matches(context)]
                if oracle != expected or gate != expected:
                    failures.append(
                        f"token {spelling!r} oracle={oracle} gate={gate}"
                    )
                    continue
                ended = f"alpha {spelling}."
                if (
                    _oracle_numeric_tokens(ended) != expected
                    or [
                        match.group(0)
                        for match in vle._citation_token_matches(ended)
                    ]
                    != expected
                ):
                    failures.append(
                        f"period token {spelling!r} "
                        f"oracle={_oracle_numeric_tokens(ended)} "
                        f"gate={[match.group(0) for match in vle._citation_token_matches(ended)]}"
                    )
                ended_doc = _literal_source_document(
                    tmp_path, spelling, ended + "\n"
                )
                ended_errors = vle.certify_extract_source_fidelity(
                    ended_doc, label="spell", artifact_root=tmp_path
                )
                if ended_errors:
                    failures.append(f"period {spelling!r}: {ended_errors}")
                values = {"quantity": "alpha", "alpha": spelling}
                if _oracle_measured_addresses(values) != [("alpha",)]:
                    failures.append(f"oracle address {spelling!r}")
                if list(vle._measured_leaf_addresses(values)) != [("alpha",)]:
                    failures.append(f"gate address {spelling!r}")
                exact = _literal_source_document(tmp_path, spelling, context + "\n")
                exact_errors = vle.certify_extract_source_fidelity(
                    exact, label="spell", artifact_root=tmp_path
                )
                if exact_errors:
                    failures.append(f"exact {spelling!r}: {exact_errors}")
                longer = _literal_source_document(
                    tmp_path, spelling, f"alpha {spelling}1 measured\n"
                )
                longer_errors = vle.certify_extract_source_fidelity(
                    longer, label="spell", artifact_root=tmp_path
                )
                if "source_blind_pin" not in "\n".join(longer_errors):
                    failures.append(f"longer {spelling!r}: {longer_errors}")
                opposite = _opposite_numeric_spelling(spelling)
                opposed = _literal_source_document(
                    tmp_path, spelling, f"alpha {opposite} measured\n"
                )
                opposed_errors = vle.certify_extract_source_fidelity(
                    opposed, label="spell", artifact_root=tmp_path
                )
                if "source_blind_pin" not in "\n".join(opposed_errors):
                    failures.append(f"sign {spelling!r} vs {opposite!r}: {opposed_errors}")
                if not mantissa.startswith("."):
                    continue
                for structured in (False, True):
                    hidden = _values_pin_document(
                        tmp_path,
                        values=values,
                        pins=[("quantity", "alpha")],
                        source_text="alpha\n",
                        structured=structured,
                    )
                    hidden_errors = vle.certify_extract_source_fidelity(
                        hidden, label="spell", artifact_root=tmp_path
                    )
                    joined = "\n".join(hidden_errors)
                    if "uncovered_observation" not in joined or "source_blind_pin" in joined:
                        failures.append(
                            f"label {spelling!r} structured={structured}: {hidden_errors}"
                        )
    assert failures == []


# Product of printed measurements. Expected certification is the rule below,
# not the gate's scanner: a digit-bearing leaf certifies only when the source
# carries that printed value as a complete token. An extending neighbour is
# an ASCII letter or digit, a Unicode letter, µ, or °, or a dot or comma
# followed by a digit. A sign immediately before the number refuses when it
# changes the value.
_DIGIT_LEAF_SIGNS = ("", "-", "+")
_DIGIT_LEAF_MANTISSAS = ("1", "0.91", ".91", "91.", "1e3", "1.2E-3", "1,000")
_DIGIT_LEAF_JOINS = ("", " ", "\u00a0")
_DIGIT_LEAF_UNITS = ("", "Pa", "K", "%", "wt%")
_RULE_VALUE_LETTERS = frozenset("µμ°")
_RULE_UNITS = ("wt%", "Pa", "K", "%")


def _digit_leaf_product() -> list[str]:
    leaves: list[str] = []
    for sign in _DIGIT_LEAF_SIGNS:
        for mantissa in _DIGIT_LEAF_MANTISSAS:
            for join in _DIGIT_LEAF_JOINS:
                for unit in _DIGIT_LEAF_UNITS:
                    leaves.append(f"{sign}{mantissa}{join}{unit}")
    return leaves


def _digit_leaf_case_id(leaf: str) -> str:
    return (
        leaf.replace(" ", "SP")
        .replace("\u00a0", "NBSP")
        .replace("%", "PCT")
        .replace(",", "COMMA")
    )


def _rule_char_extends(text: str, index: int, nxt: str, *, sign_attaches: bool) -> bool:
    """Independent of the gate. The certification boundary, written here."""
    if index < 0 or index >= len(text):
        return False
    ch = text[index]
    if ch.isascii() and ch.isalnum():
        return True
    if ch.isalpha() or ch in _RULE_VALUE_LETTERS:
        return True
    if ch in ".,":
        return len(nxt) == 1 and nxt.isascii() and nxt.isdigit()
    if sign_attaches and ch in "+-":
        return len(nxt) == 1 and (nxt.isdigit() or nxt == ".")
    return False


def _rule_span_complete(text: str, start: int, end: int) -> bool:
    if not (0 <= start < end <= len(text)):
        return False
    if start > 0 and _rule_char_extends(
        text, start - 1, text[start], sign_attaches=True
    ):
        return False
    if end < len(text) and _rule_char_extends(
        text,
        end,
        text[end + 1] if end + 1 < len(text) else "",
        sign_attaches=False,
    ):
        return False
    return True


def _rule_leaf_number(leaf: str) -> float | None:
    """Printed number of ``leaf``, unit stripped. Not the gate's parser."""
    body = leaf
    for unit in _RULE_UNITS:
        if body.endswith(unit) and len(body) > len(unit):
            body = body[: -len(unit)]
            break
    body = body.replace("\u00a0", "").replace(" ", "").replace(",", "")
    if not body:
        return None
    try:
        value = float(body)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value


def _rule_sign_prefix_changes_value(prefix: str, leaf: str) -> bool:
    """True when prefixing ``prefix`` changes the printed number."""
    base = _rule_leaf_number(leaf)
    signed = _rule_leaf_number(prefix + leaf)
    if base is None or signed is None:
        return False
    return signed != base or math.copysign(1.0, signed) != math.copysign(1.0, base)


def _rule_source_carries_printed_value(leaf: str, source: str) -> bool:
    """Independent of the gate.

    A digit-bearing leaf is carried only when ``leaf`` itself occurs in
    ``source`` and neither side of that occurrence extends it. A dot or
    comma extends only when the next character is a digit. A sign
    immediately before the number refuses when it changes the value.
    """
    if not any(ch in "0123456789" for ch in leaf):
        return False
    start = 0
    while True:
        index = source.find(leaf, start)
        if index < 0:
            return False
        end = index + len(leaf)
        if _rule_span_complete(source, index, end) and not (
            index > 0
            and source[index - 1] in "+-"
            and _rule_sign_prefix_changes_value(source[index - 1], leaf)
        ):
            return True
        start = index + 1


def _rule_extension_sources(leaf: str) -> list[str]:
    """Sources that extend ``leaf``. Expected carry comes from the rule."""
    sources = [
        leaf + "9",
        leaf + ",000",
        leaf + ".5",
        leaf + "Pa",
        leaf + "µ",
        leaf + "°",
        "9" + leaf,
        "1," + leaf,
        "µ" + leaf,
        "°" + leaf,
    ]
    for sign in ("-", "+"):
        if _rule_sign_prefix_changes_value(sign, leaf):
            sources.append(sign + leaf)
    return sources


def _rule_punctuation_sources(leaf: str) -> list[str]:
    """Sentence punctuation around ``leaf``. The rule decides, not the gate.

    A period or comma extends only when the next character is a digit.
    Parentheses, a semicolon, a colon, and a question mark never extend.
    ``the value is 1.`` carries ``1``. ``1.5`` and ``1,000`` do not.
    """
    return [
        f"the value is {leaf}.",
        f"the value is {leaf}. Next",
        f"({leaf})",
        f"{leaf}, next",
        f"{leaf};",
        f"{leaf}?",
    ]


@pytest.mark.parametrize("leaf", _digit_leaf_product(), ids=_digit_leaf_case_id)
def test_digit_bearing_leaf_certifies_only_when_source_carries_it(
    leaf: str, tmp_path: Path
):
    """Invariant: a digit in a measured string requires source coverage.

    The leaf certifies only when the source carries that printed value.
    The expected boolean is ``_rule_source_carries_printed_value``, which
    does not call the gate. A quantity pin against the word pressure does
    not cover the measurement. ``0.91Pa`` and ``91.`` are in this product.
    Each positive also refuses a source that extends it: a digit, ``,000``,
    ``.5``, or a unit letter on the right, and a digit, ``1,``, or a sign
    that changes the value on the left. Sentence punctuation does not
    extend the leaf: ``the value is 1.`` carries ``1``, and the same
    period, comma, parenthesis, semicolon, and question mark carry every
    other leaf in the product.
    """
    carried = f"\n{leaf}\n"
    withheld = f"\n9{leaf}\n"
    assert _rule_source_carries_printed_value(leaf, carried)
    assert not _rule_source_carries_printed_value(leaf, withheld)
    extensions = _rule_extension_sources(leaf)
    # A right-hand digit, grouped continuation, decimal, or unit letter
    # extends every leaf in this product. ``1,`` on the left extends only
    # when the comma is followed by a digit; a leading sign or decimal is
    # still the whole leaf. The expected boolean is the rule, not a blanket
    # refusal.
    for suffix in ("9", ",000", ".5", "Pa", "µ", "°"):
        assert not _rule_source_carries_printed_value(leaf, f"\n{leaf}{suffix}\n")
    for prefix in ("9", "µ", "°"):
        assert not _rule_source_carries_printed_value(leaf, f"\n{prefix}{leaf}\n")
    recognized = vle._measured_leaf_addresses(
        {"quantity": "pressure", "measured": leaf}
    )
    assert ("measured",) in recognized
    assert ("quantity",) not in recognized

    pinned = _literal_source_document(tmp_path, leaf, carried)
    pinned_errors = vle.certify_extract_source_fidelity(
        pinned, label="digit", artifact_root=tmp_path
    )
    carried_ok = _rule_source_carries_printed_value(leaf, carried)
    assert (pinned_errors == []) is carried_ok, (leaf, carried_ok, pinned_errors)

    missed = _literal_source_document(tmp_path, leaf, withheld)
    missed_errors = vle.certify_extract_source_fidelity(
        missed, label="digit", artifact_root=tmp_path
    )
    withheld_ok = _rule_source_carries_printed_value(leaf, withheld)
    assert (missed_errors == []) is withheld_ok, (leaf, withheld_ok, missed_errors)
    assert "source_blind_pin" in "\n".join(missed_errors)

    for extended in extensions:
        source = f"\n{extended}\n"
        expected = _rule_source_carries_printed_value(leaf, source)
        extended_doc = _literal_source_document(tmp_path, leaf, source)
        extended_errors = vle.certify_extract_source_fidelity(
            extended_doc, label="digit", artifact_root=tmp_path
        )
        assert (extended_errors == []) is expected, (leaf, extended, expected, extended_errors)
        if not expected:
            assert "source_blind_pin" in "\n".join(extended_errors)

    for punctuated in _rule_punctuation_sources(leaf):
        source = f"\n{punctuated}\n"
        expected = _rule_source_carries_printed_value(leaf, source)
        assert expected, (leaf, punctuated)
        punctuated_doc = _literal_source_document(tmp_path, leaf, source)
        punctuated_errors = vle.certify_extract_source_fidelity(
            punctuated_doc, label="digit", artifact_root=tmp_path
        )
        assert punctuated_errors == [], (leaf, punctuated, punctuated_errors)

    hidden = _values_pin_document(
        tmp_path,
        values={"quantity": "pressure", "measured": leaf},
        pins=[("quantity", "pressure")],
        source_text="pressure\n",
        structured=False,
    )
    hidden_errors = vle.certify_extract_source_fidelity(
        hidden, label="digit", artifact_root=tmp_path
    )
    joined = "\n".join(hidden_errors)
    assert "uncovered_observation" in joined
    assert "source_blind_pin" not in joined


def test_float_spellings_certify_only_the_stored_number(tmp_path: Path):
    """Invariant: rounding does not substitute for the stored float.

    ``format(0.24000000000000002, ".16g")`` is ``0.24``. That spelling is a
    different number and must not certify. A spelling is accepted only when
    parsing it returns the stored float, including the sign of zero. The
    predicate is float equality, not ``_numeric_spellings``.
    """
    leaves = [
        0.0,
        -0.0,
        math.nextafter(0.0, math.inf),
        math.nextafter(0.0, -math.inf),
    ]
    for base in (
        0.24,
        0.5,
        1.0,
        1.5,
        10.0,
        0.1,
        2.5,
        -0.24,
        0.91,
        3.0,
        100.0,
        1e-4,
        1e-20,
        math.pi,
    ):
        leaves.append(float(base))
        direction = math.inf if base > 0.0 else -math.inf
        leaves.append(math.nextafter(float(base), direction))
    seen: list[float] = []
    failures: list[str] = []
    for leaf in leaves:
        if any(candidate.hex() == leaf.hex() for candidate in seen):
            continue
        seen.append(leaf)
        candidates = (str(leaf), format(leaf, ".16g"))
        preserved = {
            spelling
            for spelling in candidates
            if _spelling_preserves_float(spelling, leaf)
        }
        gate = vle._numeric_spellings(leaf)
        if gate != preserved:
            failures.append(f"spellings {leaf.hex()} gate={gate} preserved={preserved}")
            continue
        for spelling in candidates:
            doc = _literal_source_document(
                tmp_path, leaf, f"alpha {spelling} measured\n"
            )
            errors = vle.certify_extract_source_fidelity(
                doc, label="round", artifact_root=tmp_path
            )
            if spelling in preserved:
                if errors:
                    failures.append(f"exact {leaf.hex()} {spelling!r}: {errors}")
                continue
            if "source_blind_pin" not in "\n".join(errors):
                failures.append(f"rounded {leaf.hex()} {spelling!r}: {errors}")
    assert failures == []


# The sign class, written here and not read from the gate. ``kind`` is the
# rule: a minus certifies only a negative token, a plus certifies only the
# string "+0.24", and a distinct sign certifies only a pin that already
# carries that same character. ASCII "+" and "-" are in the class so the
# Unicode rows are not a separate grammar.
_CERTIFICATION_SIGNS = (
    ("ascii_minus", "-", "minus"),
    ("ascii_plus", "+", "plus"),
    ("minus_sign", "\u2212", "minus"),
    ("hyphen", "\u2010", "minus"),
    ("nb_hyphen", "\u2011", "minus"),
    ("figure_dash", "\u2012", "minus"),
    ("en_dash", "\u2013", "minus"),
    ("em_dash", "\u2014", "minus"),
    ("horizontal_bar", "\u2015", "minus"),
    ("small_hyphen", "\ufe63", "minus"),
    ("fullwidth_hyphen", "\uff0d", "minus"),
    ("modifier_minus", "\u02d7", "minus"),
    ("superscript_minus", "\u207b", "minus"),
    ("subscript_minus", "\u208b", "minus"),
    ("heavy_minus", "\u2796", "minus"),
    ("fullwidth_plus", "\uff0b", "plus"),
    ("small_plus", "\ufe62", "plus"),
    ("superscript_plus", "\u207a", "plus"),
    ("subscript_plus", "\u208a", "plus"),
    ("heavy_plus", "\u2795", "plus"),
    ("plus_minus", "\u00b1", "distinct"),
    ("minus_or_plus", "\u2213", "distinct"),
)
_CERTIFICATION_SIGN_PINS = (
    "unsigned_float",
    "neg_float",
    "unsigned_string",
    "neg_string",
    "pos_string",
    "same_string",
)


def _certification_pin(pin_name: str, sign: str) -> object:
    if pin_name == "unsigned_float":
        return 0.24
    if pin_name == "neg_float":
        return -0.24
    if pin_name == "unsigned_string":
        return "0.24"
    if pin_name == "neg_string":
        return "-0.24"
    if pin_name == "pos_string":
        return "+0.24"
    if pin_name == "same_string":
        return f"{sign}0.24"
    raise AssertionError(pin_name)


def _sign_certifies(kind: str, pin_name: str) -> bool:
    """Independent of the gate. The cited text is always ``{sign}0.24``."""
    if pin_name == "same_string":
        return True
    if kind == "minus":
        return pin_name in {"neg_float", "neg_string"}
    if kind == "plus":
        return pin_name == "pos_string"
    return False


def test_certification_sign_catalog_is_the_whole_class():
    """Every sign the gate folds or treats as distinct is in the matrix."""
    catalog = {sign for _name, sign, _kind in _CERTIFICATION_SIGNS}
    gate = (
        set(vle._UNICODE_MINUS_SIGNS)
        | set(vle._UNICODE_PLUS_SIGNS)
        | set(vle._DISTINCT_NUMERIC_SIGNS)
        | set("+-")
    )
    assert catalog == gate


@pytest.mark.parametrize(
    ("sign_name", "sign", "kind"),
    _CERTIFICATION_SIGNS,
    ids=[row[0] for row in _CERTIFICATION_SIGNS],
)
@pytest.mark.parametrize("pin_name", _CERTIFICATION_SIGN_PINS)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_unicode_sign_is_part_of_the_certified_token(
    sign_name: str,
    sign: str,
    kind: str,
    pin_name: str,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Invariant: a numeric sign is part of the certified token.

    The artifact contains only ``{sign}0.24``. An unsigned pin certifies
    none of these signs. A minus certifies ``-0.24`` and not ``0.24``.
    U+2212 with pin ``0.24`` is the opposite-sign bypass. Every promoter
    calls ``certify_extract_source_fidelity``.
    """
    pin = _certification_pin(pin_name, sign)
    doc = _literal_source_document(tmp_path, pin, f"{sign}0.24\n")
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    accepts = _sign_certifies(kind, pin_name)
    if accepts:
        assert errors == [], (sign_name, pin_name, entry, errors)
        return
    assert errors, (sign_name, pin_name, entry)
    if entry != "certify":
        return
    joined = "\n".join(errors)
    assert "source_blind_pin" in joined
    assert "uncovered_observation" not in joined
    assert "ambiguous_observation_id" not in joined


@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
@pytest.mark.parametrize(
    ("pin_sign", "source_sign"),
    [("\u00b1", "\u2213"), ("\u2213", "\u00b1")],
    ids=["plusminus_vs_minusplus", "minusplus_vs_plusminus"],
)
def test_distinct_unicode_signs_do_not_certify_each_other(
    pin_sign: str,
    source_sign: str,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Plus-minus and minus-or-plus are different signs."""
    doc = _literal_source_document(tmp_path, f"{pin_sign}0.24", f"{source_sign}0.24\n")
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    assert errors, (pin_sign, source_sign, entry)
    if entry == "certify":
        assert "source_blind_pin" in "\n".join(errors)


# One id, several scored rows. ``one_row`` is the control: the same pin and
# the same artifact pass when the id names that row only. The source cites
# 0.24, so a refusal is the ambiguous id and not a missing token.
_AMBIGUOUS_ID_CASES = (
    ("one_row", (0.24,), False),
    ("two_values", (0.24, 0.91), True),
    ("equal_values", (0.24, 0.24), True),
    ("three_rows", (0.24, 0.91, 0.5), True),
)


def _ambiguous_id_document(
    root: Path, values: tuple[float, ...], addressing: str
) -> dict:
    doc = _literal_source_document(root, values[0], "0.24\n")
    row = doc["species"]["Fe"]["observations"][0]
    rows = []
    for value in values:
        cloned = copy.deepcopy(row)
        cloned["observation_id"] = "fe_alpha_1"
        cloned["values"] = {"alpha": value}
        rows.append(cloned)
    doc["species"]["Fe"]["observations"] = rows
    if addressing == "structured":
        doc["fidelity_samples"] = [
            {
                "species": "Fe",
                "observable": "alpha",
                "observation_id": "fe_alpha_1",
                "field": "alpha",
                "value": values[0],
                "reviewed_by": "independent reviewer",
                "reviewed_on": "2026-11-10",
                "locator": {"source_path": "text/paper.txt", "page": 2},
            }
        ]
    return doc


@pytest.mark.parametrize(
    ("case_name", "values", "ambiguous"),
    _AMBIGUOUS_ID_CASES,
    ids=[row[0] for row in _AMBIGUOUS_ID_CASES],
)
@pytest.mark.parametrize("addressing", ("path", "structured"))
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_ambiguous_observation_id_refuses_every_promoter(
    case_name: str,
    values: tuple[float, ...],
    ambiguous: bool,
    addressing: str,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Invariant: an observation id certifies at most one scored row.

    Two rows with id ``fe_alpha_1`` and values 0.24 and 0.91 are the
    collapse: a path pin resolves the first row and coverage used to record
    the last. Equal values still refuse. Schema validation also rejects
    duplicates; certification refuses when schema validation is skipped.
    """
    doc = _ambiguous_id_document(tmp_path, values, addressing)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    if not ambiguous:
        assert errors == [], (case_name, addressing, entry, errors)
        return
    joined = "\n".join(errors)
    assert "ambiguous_observation_id" in joined, (case_name, addressing, entry, errors)
    if entry == "certify":
        assert "source_blind_pin" not in joined
        assert "uncovered_observation" not in joined
        warnings = vle.fidelity_source_warnings(
            doc, label="dup", artifact_root=tmp_path
        )
        found = next(
            warning for warning in warnings if warning.kind == "ambiguous_observation_id"
        )
        assert found.count == 1
        assert "fe_alpha_1" in found.detail
        assert f"names {len(values)} scored rows" in found.detail
    if entry == "validate":
        assert "duplicate observation_id" in joined


def _artifact_role_document(root: Path, role: str) -> tuple[dict, bool]:
    """Pin 0.91 against one artifact role. The source text is a literal."""
    doc = _literal_source_document(root, 0.91, "alpha 0.91 measured\n")
    sample = doc["fidelity_samples"][0]
    literal = "alpha 0.91 measured\n"

    def place(relative: str, text: str | None = None, *, binary: bytes | None = None) -> None:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if binary is not None:
            path.write_bytes(binary)
        else:
            path.write_text(text if text is not None else literal, encoding="utf-8")
        sample["locator"] = {"source_path": relative, "page": 1}

    if role == "source_text":
        return doc, True
    if role == "raw_text":
        place("raw/paper.txt")
        return doc, True
    if role == "corpus_text":
        place("corpus/paper.txt")
        return doc, True
    if role == "supporting_text":
        place("supporting/note.txt")
        return doc, True
    if role == "ocr_text":
        place("text/fixture-source/mineru/page.md")
        return doc, True
    if role == "reference_note":
        place("docs/references/note.md")
        return doc, True
    if role == "quotes_table":
        place("tables/t1.csv", "alpha,0.91\n")
        sample["locator"] = {"quotes_path": "tables/t1.csv", "page": 1}
        return doc, True
    if role == "extract_self":
        sample["locator"] = {"source_path": "fixture-source.yaml", "page": 1}
        (root / "fixture-source.yaml").write_text(
            yaml.safe_dump(doc), encoding="utf-8"
        )
        return doc, False
    if role == "extract_copy_yaml":
        place("text/self.yaml", yaml.safe_dump(doc))
        return doc, False
    if role == "extract_copy_txt":
        dumped = yaml.safe_dump(doc)
        place("text/self.txt", dumped)
        return doc, False
    if role == "validator_source":
        place("tools/validate_literature_extracts.py", "alpha = 0.91\n")
        return doc, False
    if role == "gate_source":
        place("tools/extract_gate.py", "VALUE = 0.91\n")
        return doc, False
    if role == "test_module":
        place("tests/tools/test_extract_gate.py", "ALPHA = 0.91\n")
        return doc, False
    if role == "schema_doc":
        place("data/literature/extracts/SCHEMA.md", "The example alpha is 0.91.\n")
        return doc, False
    if role == "implementation_under_source_root":
        place("docs/references/reader.py", "alpha = 0.91\n")
        return doc, False
    if role == "pipeline_yaml":
        place("docs/references/doi_verification.yaml", "alpha: 0.91\n")
        return doc, False
    if role == "companion_table":
        place(
            "tables/t1.yaml",
            yaml.safe_dump(
                {"schema_version": "literature_extract_table.v1", "alpha": 0.91}
            ),
        )
        return doc, False
    if role == "path_escapes_into_code":
        place("tools/validate_literature_extracts.py", "alpha = 0.91\n")
        sample["locator"] = {
            "source_path": "text/../tools/validate_literature_extracts.py",
            "page": 1,
        }
        return doc, False
    raise AssertionError(role)


_ARTIFACT_ROLES = (
    "source_text",
    "raw_text",
    "corpus_text",
    "supporting_text",
    "ocr_text",
    "reference_note",
    "quotes_table",
    "extract_self",
    "extract_copy_yaml",
    "extract_copy_txt",
    "validator_source",
    "gate_source",
    "test_module",
    "schema_doc",
    "implementation_under_source_root",
    "pipeline_yaml",
    "companion_table",
    "path_escapes_into_code",
)
_ARTIFACT_ROLE_PASS = {
    "source_text",
    "raw_text",
    "corpus_text",
    "supporting_text",
    "ocr_text",
    "reference_note",
    "quotes_table",
}


@pytest.mark.parametrize("role", _ARTIFACT_ROLES)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_source_artifact_provenance_is_required_at_every_promoter(
    role: str,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Invariant: the opened file is source evidence, not the extract or the gate.

    Self-reference, a renamed extract, validator source, and a path that
    normalizes into program source all refuse. Drafts warn ``source_blind_pin``
    instead of failing schema validation.
    """
    doc, accepts = _artifact_role_document(tmp_path, role)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    if accepts:
        assert errors == [], (role, entry, errors)
        return
    assert errors, (role, entry)
    if entry != "certify":
        return
    assert "source_blind_pin" in "\n".join(errors)
    draft = copy.deepcopy(doc)
    draft["review_status"] = "draft"
    draft_errors = vle.validate_extract_document(
        draft,
        expected_source_id="fixture-source",
        artifact_root=tmp_path,
    )
    assert draft_errors == [], (role, draft_errors)
    warnings = vle.fidelity_source_warnings(
        draft, label="draft", artifact_root=tmp_path
    )
    assert any(warning.kind == "source_blind_pin" for warning in warnings)
    assert accepts == (role in _ARTIFACT_ROLE_PASS)


# Tabular sources. The expected result is the whole-cell rule: a CSV or TSV
# row is parsed, and a cell certifies a value only when the whole trimmed
# cell parses to that number, or equals the stored string. ``0.91,0.92``
# certifies 0.91 and 0.92. ``0.9100`` certifies 0.91. ``1e-999`` does not
# certify 0. ``9007199254740993`` does not certify ``9007199254740992``
# and does certify itself. A cell ``1/2`` does not certify 1. A quoted
# cell ``1,000`` does not certify 1 or 1000, and neither does a TSV cell
# ``1,000``. A cell ``1 KPa`` does not certify ``1 K``. NaN, Infinity, and
# an exponent Decimal rejects do not certify a number. ``91.`` certifies
# 91 because the cell is parsed with Decimal, not the prose grammar.
# The same row in a prose artifact stays digit grouping; that case lives
# in ``_TOKEN_CASES``. Twenty nines is past the Decimal exponent limit,
# so the constructor raises InvalidOperation.
_CELL_INVALID_EXPONENT = "1e" + ("9" * 20)
_TABULAR_CELL_CASES = (
    ("csv_first_cell", "csv", "0.91,0.92\n", 0.91, True),
    ("csv_second_cell", "csv", "0.91,0.92\n", 0.92, True),
    ("csv_quoted_group_refuses_one", "csv", '"1,000"\n', 1, False),
    ("csv_quoted_group_refuses_thousand", "csv", '"1,000"\n', 1000, False),
    ("csv_quoted_group_whole", "csv", '"1,000"\n', "1,000", True),
    ("csv_trailing_zeros", "csv", "0.9100\n", 0.91, True),
    ("csv_trailing_zeros_string_differs", "csv", "0.9100\n", "0.91", False),
    ("csv_trailing_zeros_string", "csv", "0.9100\n", "0.9100", True),
    ("csv_leading_decimal", "csv", ".91\n", 0.91, True),
    ("csv_decimal_certifies_int", "csv", "1.0\n", 1, True),
    ("csv_int_text_certifies_float_one", "csv", "1\n", 1.0, True),
    ("csv_trailing_dot", "csv", "91.\n", 91.0, True),
    ("csv_fraction_refuses_one", "csv", "1/2\n", 1, False),
    ("csv_fraction_refuses_string_one", "csv", "1/2\n", "1", False),
    ("csv_fraction_whole", "csv", "1/2\n", "1/2", True),
    ("csv_fraction_neighbor_refuses_one", "csv", "1/2,0.91\n", 1, False),
    ("csv_fraction_neighbor_certifies_other", "csv", "1/2,0.91\n", 0.91, True),
    ("csv_unit_exact", "csv", "1 K\n", "1 K", True),
    ("csv_unit_tail", "csv", "1 KPa\n", "1 K", False),
    ("csv_joined_row_is_not_a_cell", "csv", "0.91,0.92\n", "0.91,0.92", False),
    ("tsv_first_cell", "tsv", "0.91\t0.92\n", 0.91, True),
    ("tsv_second_cell", "tsv", "0.91\t0.92\n", 0.92, True),
    ("tsv_grouped_cell_refuses_one", "tsv", "1,000\n", 1, False),
    ("tsv_grouped_cell_refuses_thousand", "tsv", "1,000\n", 1000, False),
    ("tsv_grouped_cell_whole", "tsv", "1,000\n", "1,000", True),
    ("tsv_trailing_zeros", "tsv", "0.9100\n", 0.91, True),
    ("tsv_leading_decimal", "tsv", ".91\n", 0.91, True),
    ("tsv_trailing_dot", "tsv", "91.\n", 91.0, True),
    ("tsv_fraction_refuses_one", "tsv", "1/2\n", 1, False),
    ("tsv_fraction_whole", "tsv", "1/2\n", "1/2", True),
    ("tsv_unit_exact", "tsv", "1 K\n", "1 K", True),
    ("tsv_unit_tail", "tsv", "1 KPa\n", "1 K", False),
    ("csv_underflow_refuses_zero", "csv", "1e-999\n", 0, False),
    ("csv_underflow_refuses_zero_float", "csv", "1e-999\n", 0.0, False),
    ("tsv_underflow_refuses_zero", "tsv", "1e-999\n", 0, False),
    ("tsv_underflow_refuses_zero_float", "tsv", "1e-999\n", 0.0, False),
    ("csv_int_precision_refuses_neighbor", "csv", "9007199254740993\n", 9007199254740992, False),
    ("tsv_int_precision_refuses_neighbor", "tsv", "9007199254740993\n", 9007199254740992, False),
    ("csv_int_precision_exact", "csv", "9007199254740993\n", 9007199254740993, True),
    ("tsv_int_precision_exact", "tsv", "9007199254740993\n", 9007199254740993, True),
    ("tsv_nan_cell_refuses_zero", "tsv", "NaN\n", 0, False),
    ("csv_infinity_cell_refuses_zero", "csv", "Infinity\n", 0, False),
    ("tsv_invalid_exponent_refuses_zero", "tsv", _CELL_INVALID_EXPONENT + "\n", 0, False),
)


def _tabular_source_document(
    root: Path,
    pin: object,
    suffix: str,
    source_text: str,
    *,
    line_range: str | None = None,
) -> dict:
    """One attested pin. ``source_text`` is the table literal, not derived from ``pin``."""
    relative = f"tables/t1.{suffix}"
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source_text, encoding="utf-8")
    locator: dict = {"quotes_path": relative, "page": 1}
    if line_range is not None:
        locator["line_range"] = line_range
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    doc["species"]["Fe"]["observations"][0]["values"] = {"alpha": pin}
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_1].values.alpha",
            "value": pin,
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": locator,
        }
    ]
    return doc


@pytest.mark.parametrize(
    ("case_name", "suffix", "source_text", "pin", "accepts"),
    _TABULAR_CELL_CASES,
    ids=[row[0] for row in _TABULAR_CELL_CASES],
)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_tabular_source_matches_each_cell(
    case_name: str,
    suffix: str,
    source_text: str,
    pin: object,
    accepts: bool,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Invariant: a table cell certifies a value only when the whole cell is that value.

    The row ``0.91,0.92`` certifies 0.91 and 0.92, each as its own cell.
    ``0.9100`` certifies 0.91 because the parsed Decimals are equal, and
    the string ``0.91`` does not. ``1e-999`` does not certify 0.
    ``9007199254740993`` does not certify ``9007199254740992``. A cell
    ``1/2`` does not certify 1. A quoted cell ``1,000`` certifies that
    printed value and not 1 or 1000. A TSV cell ``1,000`` does the same.
    ``91.`` certifies 91. ``1 K`` is not
    ``1 KPa`` inside a cell. NaN, Infinity, and an exponent Decimal
    rejects do not certify 0. Every promoter calls
    ``certify_extract_source_fidelity``.
    """
    doc = _tabular_source_document(tmp_path, pin, suffix, source_text)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    if accepts:
        assert errors == [], (case_name, entry, errors)
        return
    assert errors, (case_name, entry)
    if entry != "certify":
        return
    assert "source_blind_pin" in "\n".join(errors)
    draft = copy.deepcopy(doc)
    draft["review_status"] = "draft"
    draft_errors = vle.validate_extract_document(
        draft,
        expected_source_id="fixture-source",
        artifact_root=tmp_path,
    )
    assert draft_errors == [], (case_name, draft_errors)
    warnings = vle.fidelity_source_warnings(
        draft, label="draft", artifact_root=tmp_path
    )
    assert any(warning.kind == "source_blind_pin" for warning in warnings)


# Locator against a parsed table. ``cuts`` is the rule that a line_range
# overlapping a record without covering it is source-blind. Expected
# acceptance of a covered cell is whole-cell equality, not a substring.
# name, suffix, text, line_range, pin, accepts, cuts
_TABLE_SPAN_CASES = (
    ("csv_line2_refuses_one", "csv", '"note\n1,000"\n', "2", 1, False, True),
    ("csv_line2_refuses_grouped_text", "csv", '"note\n1,000"\n', "2", "1,000", False, True),
    ("csv_line2_refuses_whole_cell", "csv", '"note\n1,000"\n', "2", "note\n1,000", False, True),
    ("csv_covered_span_whole_cell", "csv", '"note\n1,000"\n', "1-2", "note\n1,000", True, False),
    ("csv_covered_span_refuses_one", "csv", '"note\n1,000"\n', "1-2", 1, False, False),
    ("csv_covered_span_refuses_grouped", "csv", '"note\n1,000"\n', "1-2", "1,000", False, False),
    ("csv_covered_note_one_refuses_one", "csv", '"note\n1"\n', "1-2", 1, False, False),
    ("csv_covered_note_one_whole", "csv", '"note\n1"\n', "1-2", "note\n1", True, False),
    ("tsv_line2_refuses_one", "tsv", '"note\n1,000"\n', "2", 1, False, True),
    ("tsv_line2_refuses_whole_cell", "tsv", '"note\n1,000"\n', "2", "note\n1,000", False, True),
    ("tsv_covered_span_whole_cell", "tsv", '"note\n1,000"\n', "1-2", "note\n1,000", True, False),
    ("csv_cut_blocks_following_cell", "csv", '"note\n1,000"\n0.91\n', "2-3", 0.91, False, True),
    ("tsv_cut_blocks_following_cell", "tsv", '"note\n1,000"\n0.91\n', "2-3", 0.91, False, True),
    ("csv_following_line_certifies", "csv", '"note\n1,000"\n0.91\n', "3", 0.91, True, False),
    ("csv_following_line_refuses_one", "csv", '"note\n1,000"\n0.91\n', "3", 1, False, False),
    ("csv_covered_file_certifies_following", "csv", '"note\n1,000"\n0.91\n', "1-3", 0.91, True, False),
    ("csv_second_row", "csv", "0.91,0.92\n1.5,2.5\n", "2", 1.5, True, False),
    ("csv_second_row_misses_first", "csv", "0.91,0.92\n1.5,2.5\n", "2", 0.91, False, False),
    ("tsv_second_row", "tsv", "0.91\t0.92\n1.5\t2.5\n", "2", 1.5, True, False),
)


@pytest.mark.parametrize(
    ("case_name", "suffix", "source_text", "line_range", "pin", "accepts", "cuts"),
    _TABLE_SPAN_CASES,
    ids=[row[0] for row in _TABLE_SPAN_CASES],
)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_table_locator_selects_parsed_cells(
    case_name: str,
    suffix: str,
    source_text: str,
    line_range: str,
    pin: object,
    accepts: bool,
    cuts: bool,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Invariant: parse the complete table, then select cited records.

    A locator on line 2 of ``\"note\\n1,000\"`` cuts through the quoted cell.
    That span is source-blind. It is not re-parsed, so the fragment cell
    ``1`` does not certify 1, and the whole cell is not cited either. The
    span ``1-2`` cites the cell ``note\\n1,000`` and not the digit inside it.
    A cell ``1/2`` is covered by the whole-cell cases above. Every promoter
    calls ``certify_extract_source_fidelity``.
    """
    assert not (accepts and cuts)
    doc = _tabular_source_document(
        tmp_path, pin, suffix, source_text, line_range=line_range
    )
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    if accepts:
        assert errors == [], (case_name, entry, errors)
        return
    assert errors, (case_name, entry)
    if entry != "certify":
        return
    joined = "\n".join(errors)
    assert "source_blind_pin" in joined
    if cuts:
        assert "cuts through" in joined, (case_name, errors)
    draft = copy.deepcopy(doc)
    draft["review_status"] = "draft"
    draft_errors = vle.validate_extract_document(
        draft,
        expected_source_id="fixture-source",
        artifact_root=tmp_path,
    )
    assert draft_errors == [], (case_name, draft_errors)
    warnings = vle.fidelity_source_warnings(
        draft, label="draft", artifact_root=tmp_path
    )
    assert any(warning.kind == "source_blind_pin" for warning in warnings)


# Embeddings that put a probe inside a larger cell. The expected boolean is
# the oracle below, which does not call the gate. ``exact`` is the only
# embedding that can certify the probe.
_TABLE_CELL_PROBES = ("1", "0.91", "1,000", ".91", "1 K", "1/2")
_TABLE_CELL_EMBEDDINGS = (
    "exact",
    "fraction",
    "grouped",
    "unit",
    "prefix",
    "slash_lead",
    "doubled",
)
_TABLE_CELL_SUFFIXES = ("csv", "tsv")


def _embedded_table_cell(probe: str, embedding: str) -> str:
    """One cell built from ``probe``. Independent of the gate."""
    if embedding == "exact":
        return probe
    if embedding == "fraction":
        return f"{probe}/2"
    if embedding == "grouped":
        return f"{probe},000"
    if embedding == "unit":
        return f"{probe}Pa"
    if embedding == "prefix":
        return f"note {probe}"
    if embedding == "slash_lead":
        return f"1/{probe}"
    if embedding == "doubled":
        return f"{probe} {probe}"
    raise AssertionError(embedding)


def _one_cell_table(cell: str, suffix: str) -> str:
    """A one-cell CSV or TSV whose parsed cell is ``cell``."""
    delimiter = "," if suffix == "csv" else "\t"
    buffer = io.StringIO(newline="")
    csv.writer(buffer, delimiter=delimiter, lineterminator="\n").writerow([cell])
    return buffer.getvalue()


def _oracle_finite_decimal(text: str) -> Decimal | None:
    """One finite Decimal, or None. Independent of the gate."""
    try:
        parsed = Decimal(text)
    except DecimalException:
        return None
    if not parsed.is_finite():
        return None
    return parsed


def _oracle_parse_whole_cell(cell: str) -> Decimal | None:
    """Parse the whole trimmed cell with Decimal. Not the gate's grammar.

    The cell is the token. A trailing dot parses: ``91.`` is 91.
    ``1e-999`` stays that Decimal. ``9007199254740993`` stays that
    integer. NaN, Infinity, and InvalidOperation are refusals. A slash,
    a grouping comma, and a unit do not parse.
    """
    return _oracle_finite_decimal(cell.strip())


def _oracle_stored_decimal(leaf: int | float) -> Decimal | None:
    """Exact Decimal of a stored int or float. Independent of the gate.

    A float uses ``repr``. An int uses ``str``. A non-finite value refuses.
    """
    if isinstance(leaf, bool):
        return None
    if isinstance(leaf, float):
        text = repr(leaf)
    elif isinstance(leaf, int):
        text = str(leaf)
    else:
        return None
    return _oracle_finite_decimal(text)


def _oracle_whole_cell_certifies(leaf: object, cell: str) -> bool:
    """The table rule, written here. It does not call the gate.

    Trim the cell. A string certifies only when the cell equals it. A
    number certifies only when ``Decimal`` of the whole cell equals
    ``Decimal`` of the stored spelling: ``0.9100`` and ``.91`` are 0.91,
    ``1.0`` is 1, ``91.`` is 91, ``1e-999`` is not 0, and
    ``9007199254740993`` is not ``9007199254740992``. A slash, a grouping
    comma, a unit, NaN, Infinity, or InvalidOperation refuses. The sign of zero
    is part of the value. ``Decimal`` equality drops that sign, so the
    sign bits are compared when the value is zero.
    """
    trimmed = cell.strip()
    if isinstance(leaf, str):
        return trimmed == leaf
    if isinstance(leaf, bool):
        return trimmed.lower() == ("true" if leaf else "false")
    if isinstance(leaf, (int, float)):
        parsed = _oracle_parse_whole_cell(trimmed)
        stored = _oracle_stored_decimal(leaf)
        if parsed is None or stored is None:
            return False
        if parsed != stored:
            return False
        if parsed.is_zero():
            return parsed.as_tuple().sign == stored.as_tuple().sign
        return True
    return False


def _exact_stored_leaf(number: Decimal) -> int | float | None:
    """A Python number that is exactly ``number``, or None.

    This builds a stored leaf. It is not the certification decision.
    An int is exact. A float is kept only when ``Decimal(repr(candidate))``
    equals ``number``, so ``1e-999`` is not stored as 0 and
    ``9007199254740993`` is not stored as ``9007199254740992``.
    """
    if not number.is_finite():
        return None
    exponent = number.as_tuple().exponent
    if abs(exponent) > 10000 or len(number.as_tuple().digits) > 10000:
        return None
    if number == number.to_integral_value():
        if number.is_zero():
            return -0.0 if number.as_tuple().sign else 0
        return int(number)
    try:
        candidate = float(number)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(candidate):
        return None
    stored = Decimal(repr(candidate))
    if stored != number:
        return None
    if number.is_zero() and stored.as_tuple().sign != number.as_tuple().sign:
        return None
    return candidate


def _remember_exact_leaf(leaves: list[object], leaf: object) -> None:
    """Append ``leaf`` unless the same value and zero-sign are already present."""
    if isinstance(leaf, float) and leaf == 0.0:
        for item in leaves:
            if (
                isinstance(item, float)
                and item == 0.0
                and math.copysign(1.0, item) == math.copysign(1.0, leaf)
            ):
                return
        leaves.append(leaf)
        return
    if leaf not in leaves:
        leaves.append(leaf)


def _table_cell_leaves(probe: str, cell: str) -> list[object]:
    """Leaves this cell is asked to certify. The oracle decides each one."""
    leaves: list[object] = [probe, cell, 1, "1"]
    if probe == "0.91":
        leaves.append(0.91)
    elif probe == ".91":
        leaves.append(float(".91"))
    unique: list[object] = []
    for leaf in leaves:
        if leaf not in unique:
            unique.append(leaf)
    return unique


def _whole_cell_cases() -> list[tuple[str, str, str, str]]:
    cases = []
    for probe in _TABLE_CELL_PROBES:
        for embedding in _TABLE_CELL_EMBEDDINGS:
            for suffix in _TABLE_CELL_SUFFIXES:
                ident = (
                    f"{suffix}-{embedding}-"
                    f"{probe.replace(' ', 'SP').replace(',', 'COMMA').replace('/', 'SLASH').replace('.', 'DOT')}"
                )
                cases.append((ident, suffix, probe, embedding))
    return cases


@pytest.mark.parametrize(
    ("case_name", "suffix", "probe", "embedding"),
    _whole_cell_cases(),
    ids=[row[0] for row in _whole_cell_cases()],
)
def test_table_cell_certifies_only_the_whole_cell(
    case_name: str,
    suffix: str,
    probe: str,
    embedding: str,
    tmp_path: Path,
):
    """Invariant: no substring of a table cell certifies.

    The product is every probe (``1``, ``0.91``, ``1,000``, ``.91``,
    ``1 K``, ``1/2``) embedded as the whole cell, a fraction, a grouped
    continuation, a unit, a word prefix, a slash prefix, or a doubled
    token, in both CSV and TSV. The expected boolean is
    ``_oracle_whole_cell_certifies``, which parses the cell. A cell
    ``1/2`` does not certify 1. A cell ``1,000`` does not certify 1 and
    does certify the string ``1,000``. A cell ``.91`` certifies 0.91.
    """
    assert "vle." not in inspect.getsource(_oracle_whole_cell_certifies)
    assert "vle." not in inspect.getsource(_oracle_parse_whole_cell)
    assert "vle." not in inspect.getsource(_oracle_stored_decimal)
    assert "_numeric_spellings" not in inspect.getsource(_oracle_whole_cell_certifies)
    assert "_numeric_spellings" not in inspect.getsource(vle._cell_certifies_leaf)
    assert "_numeric_spellings" not in inspect.getsource(vle._whole_cell_number)
    assert "_NUMERIC_TOKEN_RE" not in inspect.getsource(vle._whole_cell_number)
    assert "_NUMERIC_TOKEN_RE" not in inspect.getsource(_oracle_parse_whole_cell)
    assert "_ORACLE_CELL_NUMBER_RE" not in inspect.getsource(_oracle_parse_whole_cell)
    for function in (
        _oracle_finite_decimal,
        _oracle_parse_whole_cell,
        _oracle_stored_decimal,
        _oracle_whole_cell_certifies,
        vle._finite_decimal,
        vle._whole_cell_number,
        vle._stored_number_decimal,
        vle._cell_certifies_leaf,
        vle._leaf_in_table,
    ):
        assert "float(" not in inspect.getsource(function), function.__name__
    assert "_cell_certifies_leaf" in inspect.getsource(vle._leaf_in_table)
    assert not _oracle_whole_cell_certifies(1, "1/2")
    assert not _oracle_whole_cell_certifies(1, "1,000")
    assert not _oracle_whole_cell_certifies(1000, "1,000")
    assert _oracle_whole_cell_certifies("1,000", "1,000")
    assert _oracle_whole_cell_certifies(1, "1")
    assert _oracle_whole_cell_certifies(0.91, "0.91")
    assert _oracle_whole_cell_certifies(0.91, "0.9100")
    assert _oracle_whole_cell_certifies(0.91, ".91")
    assert _oracle_whole_cell_certifies(1, "1.0")
    assert _oracle_whole_cell_certifies(1.0, "1")
    assert not _oracle_whole_cell_certifies("0.91", "0.9100")
    assert _oracle_whole_cell_certifies(91.0, "91.")
    assert _oracle_whole_cell_certifies(1.0, "1.")
    assert _oracle_whole_cell_certifies(1, "1.")
    cell = _embedded_table_cell(probe, embedding)
    text = _one_cell_table(cell, suffix)
    delimiter = "," if suffix == "csv" else "\t"
    parsed = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    assert parsed == [[cell]], (case_name, parsed, text)
    for leaf in _table_cell_leaves(probe, cell):
        expected = _oracle_whole_cell_certifies(leaf, cell)
        doc = _tabular_source_document(tmp_path, leaf, suffix, text)
        errors = vle.certify_extract_source_fidelity(
            doc, label="cell", artifact_root=tmp_path
        )
        if expected:
            assert errors == [], (case_name, leaf, cell, errors)
            continue
        assert errors, (case_name, leaf, cell)
        assert "source_blind_pin" in "\n".join(errors)


# Spellings of one number, and strings that are not that number. The
# expected boolean is the whole-cell parse, not a list of spellings.
_CELL_PARSE_SIGNS = ("", "+", "-")
_CELL_PARSE_BODIES = (
    "0",
    "0.0",
    "0.91",
    "0.9100",
    "0.910000",
    ".91",
    "9.1e-1",
    "91e-2",
    "9.10E-1",
    "1",
    "1.0",
    "1.00",
    "1e0",
    "1.0e0",
    "1e3",
    "1.2E-3",
    "1000",
    "1000.0",
    "01",
    "00.91",
    "1,000",
    "1/2",
    "91.",
    "1.",
    "0.911",
    "10.91",
    "1 K",
    "0.91Pa",
    "1e-999",
    "0e-999",
    "9007199254740993",
    "9007199254740992",
    _CELL_INVALID_EXPONENT,
    "NaN",
    "Infinity",
)
_CELL_PARSE_PROBES = (
    0.91,
    -0.91,
    1,
    1.0,
    1000,
    1000.0,
    91.0,
    0.0,
    -0.0,
    0.0012,
    0,
    9007199254740993,
    9007199254740992,
    float("nan"),
    float("inf"),
    float("-inf"),
)


def _cell_parse_product() -> list[str]:
    return [
        f"{sign}{body}"
        for sign in _CELL_PARSE_SIGNS
        for body in _CELL_PARSE_BODIES
    ]


def test_numeric_table_cell_certifies_only_when_the_whole_cell_parses_equal(
    tmp_path: Path,
):
    """Invariant: a numeric table cell certifies iff the whole cell parses equal.

    The product is every sign and every mantissa class: trailing zeros,
    leading decimal, exponent, integer, grouping, fraction, trailing dot,
    unit, underflow (``1e-999``), integer past the float mantissa, NaN,
    Infinity, and an exponent Decimal rejects. Both CSV and TSV. The
    expected boolean is ``_oracle_whole_cell_certifies``, which compares
    Decimals and does not use a spelling list or a float conversion.
    ``0.9100`` certifies 0.91. ``1e-999`` does not certify 0.
    ``9007199254740993`` does not certify ``9007199254740992``. ``1/2``
    does not certify 1. ``1,000`` does not certify 1 or 1000. A string
    certifies only the same string. ``91.`` certifies 91.0. ``1.`` certifies 1.
    """
    literal_pins = (
        (0.91, "0.9100", True),
        (0, "1e-999", False),
        (0.0, "1e-999", False),
        (9007199254740992, "9007199254740993", False),
        (9007199254740993, "9007199254740993", True),
        (0, _CELL_INVALID_EXPONENT, False),
        (float("nan"), "NaN", False),
        (float("inf"), "Infinity", False),
        (float("-inf"), "-Infinity", False),
        (0, "0e-999", True),
        (-0.0, "-0e-999", True),
        (0.0, "-0e-999", False),
        (0.0, "-0.0", False),
        (-0.0, "-0.0", True),
        (91.0, "91.", True),
        (1.0, "1.", True),
        (1, "1.", True),
    )
    for leaf, cell, expected in literal_pins:
        assert _oracle_whole_cell_certifies(leaf, cell) is expected, (leaf, cell)
        assert vle._cell_certifies_leaf(leaf, cell) is expected, (leaf, cell)
    assert _exact_stored_leaf(Decimal("1e-999")) is None
    assert _exact_stored_leaf(Decimal("9007199254740993")) == 9007199254740993
    assert _oracle_whole_cell_certifies(0.91, ".91")
    assert _oracle_whole_cell_certifies(1, "1.0")
    assert _oracle_whole_cell_certifies(1.0, "1")
    assert _oracle_whole_cell_certifies(1000, "1e3")
    assert _oracle_whole_cell_certifies(1000.0, "1e3")
    assert not _oracle_whole_cell_certifies(1, "1/2")
    assert not _oracle_whole_cell_certifies(1, "1,000")
    assert not _oracle_whole_cell_certifies(1000, "1,000")
    assert _oracle_whole_cell_certifies(91.0, "91.")
    assert _oracle_whole_cell_certifies(1.0, "1.")
    assert _oracle_whole_cell_certifies(1, "1.")
    assert not _oracle_whole_cell_certifies(0.91, "0.911")
    assert not _oracle_whole_cell_certifies("0.91", "0.9100")
    assert _oracle_whole_cell_certifies("1,000", "1,000")
    assert _oracle_whole_cell_certifies("1/2", "1/2")
    # A Unicode minus folds onto ASCII before the cell is parsed.
    assert vle._cell_certifies_leaf(-0.91, "\u22120.91")
    assert not vle._cell_certifies_leaf(0.91, "\u22120.91")
    assert vle._cell_certifies_leaf("-0.91", "\u22120.91")
    failures: list[str] = []
    for cell in _cell_parse_product():
        leaves: list[object] = [*_CELL_PARSE_PROBES, cell]
        parsed = _oracle_parse_whole_cell(cell)
        exact = _exact_stored_leaf(parsed) if parsed is not None else None
        if exact is not None:
            _remember_exact_leaf(leaves, exact)
        for leaf in leaves:
            expected = _oracle_whole_cell_certifies(leaf, cell)
            got = vle._cell_certifies_leaf(leaf, cell)
            if got != expected:
                failures.append(f"{cell!r} {leaf!r} gate={got} oracle={expected}")
        if failures:
            continue
        for suffix in _TABLE_CELL_SUFFIXES:
            text = _one_cell_table(cell, suffix)
            public_leaves: list[object] = [0.91, 1, cell]
            if exact is not None:
                _remember_exact_leaf(public_leaves, exact)
            for leaf in public_leaves:
                expected = _oracle_whole_cell_certifies(leaf, cell)
                doc = _tabular_source_document(tmp_path, leaf, suffix, text)
                errors = vle.certify_extract_source_fidelity(
                    doc, label="parse", artifact_root=tmp_path
                )
                if expected:
                    if errors:
                        failures.append(f"certify {suffix} {cell!r} {leaf!r}: {errors}")
                    continue
                if not errors or "source_blind_pin" not in "\n".join(errors):
                    failures.append(
                        f"refuse {suffix} {cell!r} {leaf!r}: {errors}"
                    )
    assert failures == []


_TABLE_CUT_INNERS = ("1,000", "1", "1/2", "0.91")
_TABLE_CUT_MODES = ("cut_line2", "cut_line1", "cover")


def _multiline_cell_table(inner: str, suffix: str) -> tuple[str, str]:
    """A quoted cell ``note\\n<inner>``. Returns the file text and the cell."""
    cell = "note\n" + inner
    delimiter = "," if suffix == "csv" else "\t"
    buffer = io.StringIO(newline="")
    csv.writer(buffer, delimiter=delimiter, lineterminator="\n").writerow([cell])
    return buffer.getvalue(), cell


def _table_cut_cases() -> list[tuple[str, str, str, str]]:
    cases = []
    for inner in _TABLE_CUT_INNERS:
        for suffix in _TABLE_CELL_SUFFIXES:
            for mode in _TABLE_CUT_MODES:
                label = inner.replace(",", "COMMA").replace("/", "SLASH").replace(".", "DOT")
                cases.append((f"{suffix}-{mode}-{label}", suffix, inner, mode))
    return cases


@pytest.mark.parametrize(
    ("case_name", "suffix", "inner", "mode"),
    _table_cut_cases(),
    ids=[row[0] for row in _table_cut_cases()],
)
def test_table_locator_that_cuts_a_cell_is_source_blind(
    case_name: str,
    suffix: str,
    inner: str,
    mode: str,
    tmp_path: Path,
):
    """Invariant: a locator that cuts a quoted cell never certifies.

    The table is one quoted cell ``note\\n<inner>``. Citing line 1 or line 2
    cuts that cell, so every leaf refuses, including a leaf the sliced line
    would certify. Citing lines 1-2 selects the whole cell, which certifies
    only when ``_oracle_whole_cell_certifies`` says the cell is that leaf.
    For inner ``1,000``, a CSV line 2 parses as a cell ``1``; the gate
    still refuses 1. A TSV line 2 stays the one cell ``1,000"`` and does
    not certify 1. The cut refuses either way.
    """
    text, cell = _multiline_cell_table(inner, suffix)
    assert text.splitlines() == ['"note', inner + '"'], (case_name, text)
    delimiter = "," if suffix == "csv" else "\t"
    parsed = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    assert parsed == [[cell]], (case_name, parsed)
    if mode == "cut_line2" and inner == "1,000":
        fragment = text.splitlines()[1]
        fragment_rows = list(
            csv.reader(io.StringIO(fragment + "\n", newline=""), delimiter=delimiter)
        )
        fragment_cells = [item for row in fragment_rows for item in row]
        fragment_certifies_one = any(
            _oracle_whole_cell_certifies(1, item) for item in fragment_cells
        )
        if suffix == "csv":
            # A comma splits the sliced line, so a re-parse would see a
            # cell that is the number 1. The gate must still refuse.
            assert fragment_certifies_one, fragment_cells
        else:
            # A tab does not split ``1,000"``. The fragment stays one cell
            # and does not certify 1. The cut refusal is checked below.
            assert fragment_cells == ['1,000"'], fragment_cells
            assert not fragment_certifies_one, fragment_cells
    if mode == "cover":
        line_range = "1-2"
    elif mode == "cut_line1":
        line_range = "1"
    elif mode == "cut_line2":
        line_range = "2"
    else:
        raise AssertionError(mode)
    leaves: list[object] = [1, "1", inner, cell]
    if inner == "0.91":
        leaves.append(0.91)
    seen: list[object] = []
    for leaf in leaves:
        if leaf not in seen:
            seen.append(leaf)
    for leaf in seen:
        if mode == "cover":
            expected = _oracle_whole_cell_certifies(leaf, cell)
        else:
            expected = False
        doc = _tabular_source_document(
            tmp_path, leaf, suffix, text, line_range=line_range
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label="cut", artifact_root=tmp_path
        )
        if expected:
            assert errors == [], (case_name, leaf, errors)
            continue
        assert errors, (case_name, leaf)
        joined = "\n".join(errors)
        assert "source_blind_pin" in joined
        if mode != "cover":
            assert "cuts through" in joined, (case_name, leaf, errors)


# One MinerU line. 6.98 is in two cells, and 16.98 contains those digits.
_HTML_CROSS_ROW = (
    "<table>"
    "<tr><td>SiO2</td><td>6.98</td><td>16.98</td></tr>"
    "<tr><td>MgO</td><td>1.10</td><td>6.98</td></tr>"
    "</table>\n"
)
_HTML_CROSS_ROW_GRID = (
    ("SiO2", "6.98", "16.98"),
    ("MgO", "1.10", "6.98"),
)
_HTML_ROWSPAN = (
    '<table><tr><td rowspan="2">1650</td><td>257</td><td>6.98</td></tr>'
    "<tr><td>265</td><td>1.10</td></tr></table>\n"
)
_HTML_ROWSPAN_GRID = (
    ("1650", "257", "6.98"),
    ("1650", "265", "1.10"),
)
_HTML_COLSPAN = '<table><tr><td colspan="2">6.98</td><td>1</td></tr></table>\n'
_HTML_COLSPAN_GRID = (("6.98", "6.98", "1"),)
_FORMULA_MARKUPS = (
    ("SiO2", "SiO_{2}"),
    ("SiO2", "SiO₂"),
    ("Fe2O3", "Fe_{2}O_{3}"),
    ("Al2O3", "Al_2O_3"),
    ("Fe2O3", "Fe₂O₃"),
    ("SiO2", "$SiO_{2}$"),
    ("SiO2", " $SiO_{2}$ "),
    ("Al2O3", r"${\mathrm{{Al}}}_{2}{\mathrm{O}}_{3}$"),
)
_SUBSCRIPT_DIGITS = "₀₁₂₃₄₅₆₇₈₉"


def _html_source_document(
    root: Path,
    pin: object,
    source_text: str,
    *,
    key: str = "alpha",
    relative: str = "text/paper.md",
    locator_extra: dict | None = None,
    addressing: str = "path",
) -> dict:
    """One attested pin. ``source_text`` is the artifact, not derived from ``pin``."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source_text, encoding="utf-8")
    locator: dict = {"source_path": relative, "page": 1}
    if locator_extra:
        locator.update(locator_extra)
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    doc["species"]["Fe"]["observations"][0]["values"] = {key: pin}
    sample: dict = {
        "value": pin,
        "reviewed_by": "independent reviewer",
        "reviewed_on": "2026-11-10",
        "locator": locator,
    }
    if addressing == "path":
        sample["path"] = f"species.Fe.observations[fe_alpha_1].values.{key}"
    elif addressing == "field":
        sample["species"] = "Fe"
        sample["observable"] = "alpha"
        sample["observation_id"] = "fe_alpha_1"
        sample["field"] = key
    elif addressing == "value_key":
        sample["species"] = "Fe"
        sample["observable"] = "alpha"
        sample["observation_id"] = "fe_alpha_1"
        sample["value_key"] = key
    else:
        raise AssertionError(addressing)
    doc["fidelity_samples"] = [sample]
    return doc


def _assert_cell_certification(
    root: Path,
    source_text: str,
    grid: tuple[tuple[str, ...], ...],
    *,
    failures: list[str],
    label: str,
) -> None:
    """Each cell certifies its own text, and 6.98 only when that cell is 6.98."""
    for row_index, row in enumerate(grid, start=1):
        for column_index, cell in enumerate(row, start=1):
            for pin in (cell, 6.98):
                expected = _oracle_whole_cell_certifies(pin, cell)
                doc = _html_source_document(
                    root,
                    pin,
                    source_text,
                    locator_extra={
                        "table_row": row_index,
                        "table_column": column_index,
                    },
                )
                errors = vle.certify_extract_source_fidelity(
                    doc, label=label, artifact_root=root
                )
                where = f"{label} r{row_index}c{column_index} {cell!r} pin {pin!r}"
                if expected:
                    if errors:
                        failures.append(f"accept {where}: {errors}")
                elif not errors or "source_blind_pin" not in "\n".join(errors):
                    failures.append(f"refuse {where}: {errors}")


def test_html_cell_refuses_a_value_from_another_row(tmp_path: Path):
    """A token in another cell of the same ``<table>`` line does not certify.

    The grid is independent of the parser. 6.98 occupies row 1 column 2 and
    row 2 column 3. 16.98 contains those digits and still refuses 6.98.
    ``table_row_number`` and ``table_column_number`` are the same indexes.
    """
    assert "vle." not in inspect.getsource(_oracle_whole_cell_certifies)
    failures: list[str] = []
    _assert_cell_certification(
        tmp_path,
        _HTML_CROSS_ROW,
        _HTML_CROSS_ROW_GRID,
        failures=failures,
        label="cross-row",
    )
    doc = _html_source_document(
        tmp_path,
        6.98,
        _HTML_CROSS_ROW,
        locator_extra={"table_row_number": 1, "table_column_number": 2},
    )
    errors = vle.certify_extract_source_fidelity(
        doc, label="alias", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"alias row 1 column 2: {errors}")
    doc = _html_source_document(
        tmp_path,
        6.98,
        _HTML_CROSS_ROW,
        locator_extra={
            "table_row": "2",
            "table_column": "3",
            "table_row_number": 2,
            "table_column_number": 3,
        },
    )
    errors = vle.certify_extract_source_fidelity(
        doc, label="agree", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"agreeing indexes: {errors}")
    doc = _html_source_document(
        tmp_path,
        6.98,
        _HTML_CROSS_ROW,
        locator_extra={"table_row": 1, "table_column": 1},
    )
    errors = vle.certify_extract_source_fidelity(
        doc, label="other-row", artifact_root=tmp_path
    )
    joined = "\n".join(errors)
    if "source_blind_pin" not in joined:
        failures.append(f"SiO2 cell must refuse 6.98: {errors}")
    assert failures == []


def test_html_cell_expands_rowspan_and_colspan(tmp_path: Path):
    """A spanned slot keeps the origin cell. The neighbour's value stays there."""
    assert "vle." not in inspect.getsource(_oracle_whole_cell_certifies)
    failures: list[str] = []
    _assert_cell_certification(
        tmp_path,
        _HTML_ROWSPAN,
        _HTML_ROWSPAN_GRID,
        failures=failures,
        label="rowspan",
    )
    _assert_cell_certification(
        tmp_path,
        _HTML_COLSPAN,
        _HTML_COLSPAN_GRID,
        failures=failures,
        label="colspan",
    )
    covered = _html_source_document(
        tmp_path,
        1650,
        _HTML_ROWSPAN,
        locator_extra={"table_row": 2, "table_column": 1},
    )
    errors = vle.certify_extract_source_fidelity(
        covered, label="rowspan-origin", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"row 2 column 1 is 1650: {errors}")
    neighbour = _html_source_document(
        tmp_path,
        6.98,
        _HTML_ROWSPAN,
        locator_extra={"table_row": 2, "table_column": 3},
    )
    errors = vle.certify_extract_source_fidelity(
        neighbour, label="rowspan-neighbour", artifact_root=tmp_path
    )
    if not errors or "source_blind_pin" not in "\n".join(errors):
        failures.append(f"row 2 column 3 refuses 6.98: {errors}")
    spanned = _html_source_document(
        tmp_path,
        6.98,
        _HTML_COLSPAN,
        locator_extra={"table_row": 1, "table_column": 2},
    )
    errors = vle.certify_extract_source_fidelity(
        spanned, label="colspan-span", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"column 2 keeps 6.98: {errors}")
    edge = _html_source_document(
        tmp_path,
        1,
        _HTML_COLSPAN,
        locator_extra={"table_row": 1, "table_column": 2},
    )
    errors = vle.certify_extract_source_fidelity(
        edge, label="colspan-edge", artifact_root=tmp_path
    )
    if not errors or "source_blind_pin" not in "\n".join(errors):
        failures.append(f"column 2 refuses 1: {errors}")
    # A table line without table_row and table_column is not prose.
    # 6.98 sits beside 265 on that line and refuses.
    unaddressed = _html_source_document(tmp_path, 6.98, _HTML_ROWSPAN)
    errors = vle.certify_extract_source_fidelity(
        unaddressed, label="rowspan-prose", artifact_root=tmp_path
    )
    joined = "\n".join(errors)
    if (
        "source_blind_pin" not in joined
        or "html_table_requires_cell_address" not in joined
    ):
        failures.append(f"unaddressed rowspan line refuses 6.98: {errors}")
    mixed = "the oxide is 9.5 percent\n" + _HTML_ROWSPAN
    prose_only = _html_source_document(
        tmp_path,
        9.5,
        mixed,
        locator_extra={"line_range": "1-2"},
    )
    errors = vle.certify_extract_source_fidelity(
        prose_only, label="mixed-prose", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"prose beside a table accepts 9.5: {errors}")
    table_only = _html_source_document(
        tmp_path,
        6.98,
        mixed,
        locator_extra={"line_range": "1-2"},
    )
    errors = vle.certify_extract_source_fidelity(
        table_only, label="mixed-table", artifact_root=tmp_path
    )
    joined = "\n".join(errors)
    if (
        "source_blind_pin" not in joined
        or "html_table_requires_cell_address" not in joined
    ):
        failures.append(f"table value in a mixed span refuses 6.98: {errors}")
    assert failures == []


def test_html_cell_cache_reparses_source_rewritten_during_fidelity_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A later pin uses the rewritten artifact's grid, not the first grid."""
    relative = "text/replaced-table.md"
    artifact = tmp_path / relative
    artifact.parent.mkdir(parents=True)
    original_text = (
        "<table><tr><td>0.24</td><td>0.99</td></tr></table>"
    )
    rewritten_text = (
        "<table><tr><td>0.24</td><td>0.250</td></tr></table>"
    )
    artifact.write_text(original_text, encoding="utf-8")

    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    observations = doc["species"]["Fe"]["observations"]
    later = copy.deepcopy(observations[0])
    later["observation_id"] = "fe_alpha_2"
    later["values"] = {"alpha": 0.25}
    observations[0]["values"] = {"alpha": 0.24}
    observations.append(later)

    def pin(observation_id: str, value: float, column: int) -> dict:
        return {
            "path": (
                f"species.Fe.observations[{observation_id}].values.alpha"
            ),
            "value": value,
            "reviewed_by": "independent fixture reviewer",
            "reviewed_on": "2026-12-06",
            "locator": {
                "source_path": relative,
                "page": 1,
                "table_row": 1,
                "table_column": column,
            },
        }

    doc["fidelity_samples"] = [
        pin("fe_alpha_1", 0.24, 1),
        pin("fe_alpha_2", 0.25, 2),
    ]
    parsed_tables: list[str] = []
    original_parse = vle.parse_table_html

    def parse_then_rewrite(table_html: str):
        parsed_tables.append(table_html)
        grid = original_parse(table_html)
        if len(parsed_tables) == 1:
            artifact.write_text(rewritten_text, encoding="utf-8")
        return grid

    monkeypatch.setattr(vle, "parse_table_html", parse_then_rewrite)

    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []
    assert parsed_tables == [original_text, rewritten_text]


def test_citation_text_cache_uses_rewritten_artifact_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A later numeric pin indexes the rewritten bytes under their new digest."""
    relative = "text/replaced-values.txt"
    artifact = tmp_path / relative
    artifact.parent.mkdir(parents=True)
    original_text = "alpha 0.24 beta 0.99\n"
    rewritten_text = "alpha 0.99 beta 0.25\n"
    artifact.write_text(original_text, encoding="utf-8")

    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    observations = doc["species"]["Fe"]["observations"]
    later = copy.deepcopy(observations[0])
    later["observation_id"] = "fe_alpha_2"
    later["values"] = {"alpha": 0.25}
    observations[0]["values"] = {"alpha": 0.24}
    observations.append(later)

    def pin(observation_id: str, value: float) -> dict:
        return {
            "path": (
                f"species.Fe.observations[{observation_id}].values.alpha"
            ),
            "value": value,
            "reviewed_by": "independent fixture reviewer",
            "reviewed_on": "2026-12-06",
            "locator": {"source_path": relative, "page": 1},
        }

    doc["fidelity_samples"] = [
        pin("fe_alpha_1", 0.24),
        pin("fe_alpha_2", 0.25),
    ]
    indexed: list[tuple[tuple[Path, str], str]] = []
    original_index = vle._cached_citation_text_index

    def track_index(text, artifact_key, cache):
        indexed.append((artifact_key, text))
        return original_index(text, artifact_key, cache)

    original_certify = vle._pinned_leaf_certifies
    rewritten = False

    def certify_then_rewrite(*args, **kwargs):
        nonlocal rewritten
        result = original_certify(*args, **kwargs)
        if result and not rewritten:
            metadata = artifact.stat()
            artifact.write_text(rewritten_text, encoding="utf-8")
            os.utime(
                artifact,
                ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000_000),
            )
            rewritten = True
        return result

    monkeypatch.setattr(vle, "_cached_citation_text_index", track_index)
    monkeypatch.setattr(vle, "_pinned_leaf_certifies", certify_then_rewrite)

    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []
    assert [text for _key, text in indexed] == [original_text, rewritten_text]
    assert indexed[0][0] != indexed[1][0]


def test_decimal_spelling_source_fidelity_matches_canonical_decimal(tmp_path: Path):
    """Decimal comma and trailing-zero tokens attest canonical values."""
    artifact = tmp_path / "tables" / "residue.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("| SiO2 | 45,66 |\n", encoding="utf-8")

    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    observation = doc["species"]["Fe"]["observations"][0]
    observation["values"] = {
        "quantity": "residue_composition_vs_time",
        "series": [{"SiO2_wt_pct": 45.66}],
    }
    doc["fidelity_samples"] = [
        {
            "path": (
                "species.Fe.observations[fe_alpha_1].values.series"
                "[0].SiO2_wt_pct"
            ),
            "value": 45.66,
            "reviewed_by": "independent fixture reviewer",
            "reviewed_on": "2026-12-10",
            "locator": {
                "source_path": "tables/residue.md",
                "source_sha256": hashlib.sha256(
                    artifact.read_bytes()
                ).hexdigest(),
                "line_range": "1",
            },
        }
    ]

    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []

    observation["values"]["series"][0]["SiO2_wt_pct"] = 45.67
    warnings = vle.fidelity_source_warnings(doc, artifact_root=tmp_path)
    assert any(warning.kind == "source_blind_pin" for warning in warnings)

    artifact.write_text("| SiO2 | 43,00 |\n", encoding="utf-8")
    observation["values"]["series"][0]["SiO2_wt_pct"] = 43.0
    doc["fidelity_samples"][0]["value"] = 43.0
    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []

    artifact.write_text("| SiO2 | 1,000 |\n", encoding="utf-8")
    observation["values"]["series"][0]["SiO2_wt_pct"] = 1.0
    doc["fidelity_samples"][0]["value"] = 1.0
    warnings = vle.fidelity_source_warnings(doc, artifact_root=tmp_path)
    assert any(warning.kind == "source_blind_pin" for warning in warnings)

    artifact.write_text("| SiO2 | 0,005 |\n", encoding="utf-8")
    observation["values"]["series"][0]["SiO2_wt_pct"] = 0.005
    doc["fidelity_samples"][0]["value"] = 0.005
    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []

    artifact.write_text("| SiO2 | 43.00 |\n", encoding="utf-8")
    observation["values"]["series"][0]["SiO2_wt_pct"] = 43.0
    doc["fidelity_samples"][0]["value"] = 43.0
    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []

    artifact.write_text("| SiO2 | 0.20 |\n", encoding="utf-8")
    observation["values"]["series"][0]["SiO2_wt_pct"] = 0.2
    doc["fidelity_samples"][0]["value"] = 0.2
    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []


def test_power_notation_source_fidelity_matches_canonical_pressure(tmp_path: Path):
    """Canonical pressure values attest to their complete printed powers."""
    artifact = tmp_path / "tables" / "pressure.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("P=5·10^-1 Torr; background P=10^-5 Torr.\n", encoding="utf-8")

    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    observation = doc["species"]["Fe"]["observations"][0]
    observation["values"] = {"Po_Torr": 0.5, "Pbar_Torr": 1e-5}
    doc["fidelity_samples"] = [
        {
            "path": "species.Fe.observations[fe_alpha_1].values",
            "value": {"Po_Torr": 0.5, "Pbar_Torr": 1e-5},
            "reviewed_by": "independent fixture reviewer",
            "reviewed_on": "2026-12-10",
            "locator": {
                "source_path": "tables/pressure.md",
                "source_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                "line_range": "1",
            },
        }
    ]

    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []

    observation["values"]["Po_Torr"] = 0.51
    doc["fidelity_samples"][0]["value"]["Po_Torr"] = 0.51
    warnings = vle.fidelity_source_warnings(doc, artifact_root=tmp_path)
    assert any(warning.kind == "source_blind_pin" for warning in warnings)

    artifact.write_text("P=-10^-5 Torr.\n", encoding="utf-8")
    pin = doc["fidelity_samples"][0]
    pin["locator"]["source_sha256"] = hashlib.sha256(artifact.read_bytes()).hexdigest()
    observation["values"] = {"Pbar_Torr": -1e-5}
    pin["value"] = {"Pbar_Torr": -1e-5}
    assert vle.fidelity_source_warnings(doc, artifact_root=tmp_path) == []

    observation["values"]["Pbar_Torr"] = 1e-5
    pin["value"]["Pbar_Torr"] = 1e-5
    warnings = vle.fidelity_source_warnings(doc, artifact_root=tmp_path)
    assert any(warning.kind == "source_blind_pin" for warning in warnings)


def test_field_matched_temperature_duration_and_coordinate_tokens_certify():
    """Source forms that combine units or coordinate members stay typed."""
    celsius = vle._PinnedLeaf(
        1400, False, unit="celsius", field_path=("T_C",)
    )
    untyped = vle._PinnedLeaf(1400, False)
    assert vle._pinned_leaf_certifies(celsius, "residue 1400°")
    assert vle._pinned_leaf_certifies(celsius, "residue 1400°C")
    assert not vle._pinned_leaf_certifies(celsius, "residue 1401°")
    assert not vle._pinned_leaf_certifies(untyped, "residue 1400°")

    ten_minutes = vle._PinnedLeaf(10, False, field_path=("t_min",))
    five_minutes = vle._PinnedLeaf(5, False, field_path=("t_min",))
    assignment = "a and b—10 min; for c and d—5 min"
    assert vle._pinned_leaf_certifies(ten_minutes, assignment)
    assert vle._pinned_leaf_certifies(five_minutes, assignment)
    assert not vle._pinned_leaf_certifies(
        ten_minutes, "a and b—-10 min; for c and d—5 min"
    )
    mass_losses = "a—6,6%, b—10,6%, c—6,9%, d—23,4%"
    for value in (6.6, 10.6, 6.9, 23.4):
        assert vle._pinned_leaf_certifies(
            vle._PinnedLeaf(value, False, field_path=("mass_loss_pct",)),
            mass_losses,
        )
    assert not vle._pinned_leaf_certifies(
        vle._PinnedLeaf(6.6, False, field_path=("SiO2_wt_pct",)),
        mass_losses,
    )
    assert not vle._pinned_leaf_certifies(
        vle._PinnedLeaf(6.6, False, field_path=("mass_loss_pct",)),
        "a—-6,6%",
    )

    mass_loss = vle._PinnedLeaf(5, False, field_path=("mass_loss_pct",))
    residue = vle._PinnedLeaf(51.2, False, field_path=("SiO2_wt_pct",))
    assert vle._pinned_leaf_certifies(mass_loss, "SiO2 (5,51.2)")
    assert vle._pinned_leaf_certifies(residue, "SiO2 (5,51.2)")
    assert not vle._pinned_leaf_certifies(
        vle._PinnedLeaf(51.2, False, field_path=("mass_loss_pct",)),
        "SiO2 (5,51.2)",
    )
    assert not vle._pinned_leaf_certifies(
        vle._PinnedLeaf(5, False, field_path=("SiO2_wt_pct",)),
        "SiO2 (5,51.2)",
    )


def test_locator_metadata_inside_values_is_not_measured_evidence():
    """Series locators stay provenance while digit-bearing notes stay evidence."""
    row_locator = {
        "source_path": "tables/markova-1984-paper.pdf",
        "source_sha256": "0123456789abcdef",
        "page": 2,
        "pdf_page_index": 1,
        "line_range": "7-25",
    }
    observation = {"values": {"series": [{"locator": row_locator}]}}
    assert vle._scored_evidence_leaves(observation) == ([], [])
    assert not vle._observation_has_digit_bearing_string(observation)

    row_locator["note"] = "row T=1400 C"
    assert vle._scored_evidence_leaves(observation)[0] == [
        ("values", "series", 0, "locator", "note")
    ]
    assert vle._observation_has_digit_bearing_string(observation)


_W1210_SERIES_CASES = (
    ("yakovlev-kosolapov-1972-basalt-fractional-vaporization", 1, 2),
    ("yakovlev-parfenova-1980-impactite-melt-vaporization", 6, 27),
    ("ulyanov-nazarov-1980-basalt-start-composition", 0, 0),
    ("ulyanov-yakovlev-1981-basalt-isothermal-vacuum", 9, 159),
    ("gibson-hubbard-1973-lunar-soils-volatilization", 2, 7),
    ("nagahara-1996-mgo-sio2-isothermal-evaporation", 4, 18),
)


@pytest.mark.parametrize(
    ("source_id", "expected_observations", "expected_points"),
    _W1210_SERIES_CASES,
    ids=[case[0] for case in _W1210_SERIES_CASES],
)
def test_w1210_starting_composition_time_series_extracts(
    source_id: str, expected_observations: int, expected_points: int
) -> None:
    """Pin each landed source and migrate its time-series rows in isolation."""
    from simulator.battery.enums import Quantity

    source = EXTRACTS / f"{source_id}.yaml"
    doc = yaml.load(source.read_text(encoding="utf-8"), Loader=_DuplicateRejectingLoader)
    observations = [
        row
        for block in doc["species"].values()
        for row in block.get("observations", [])
    ]
    assert len(observations) == expected_observations
    assert sum(len((row.get("values") or {}).get("series") or []) for row in observations) == expected_points
    assert vle.check_all_fidelity_samples_match(doc, label=source_id) == []
    warnings = vle.fidelity_source_warnings(
        doc, label=source_id, artifact_root=REPO_ROOT
    )
    source_blind = [
        warning for warning in warnings if warning.kind == "source_blind_pin"
    ]
    uncovered = [
        warning
        for warning in warnings
        if warning.kind in {"unattested_sample", "uncovered_observation"}
    ]
    assert not uncovered, [warning.render() for warning in uncovered]
    assert all(
        len(warning.reason_codes_by_pin) == warning.count
        and all(
            vle._mount_absence_only(reason_codes)
            for reason_codes in warning.reason_codes_by_pin
        )
        for warning in source_blind
    ), [warning.render() for warning in source_blind]

    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT, source, index={}, aliases={}
    )
    migrator.finalize()
    assert migrator.result.validation is not None
    assert migrator.result.validation.hard_issues == ()

    if source_id == "ulyanov-nazarov-1980-basalt-start-composition":
        assert not migrator.result.observations
        start_components = doc["experiments"][0]["sample"]["initial_composition"][
            "state"
        ]["value"]["components"]
        assert dict(start_components) == {
            "SiO2": 50.01,
            "TiO2": 0.95,
            "Al2O3": 18.29,
            "Fe2O3": 5.59,
            "FeO": 3.93,
            "MnO": 0.20,
            "CaO": 12.36,
            "MgO": 5.97,
            "K2O": 0.42,
            "Na2O": 2.39,
            "P2O5": 0.21,
        }
        return

    if source_id == "ulyanov-yakovlev-1981-basalt-isothermal-vacuum":
        for row in observations:
            assert row["values"]["estimated"] is True
            assert row["values"]["method_class"] == "figure_only"
            assert row["values"]["admission_status"] == "figure_only"
            assert row["values"]["marker_association_as_published"] == (
                "unassigned to a specific run or pressure"
            )

    if source_id == "yakovlev-parfenova-1980-impactite-melt-vaporization":
        for row in observations:
            for point in row["values"]["series"]:
                assert "t_min" not in point
                elapsed = point["point_conditions"]["time_min"]
                assert elapsed["state"]["tag"] == "value"
                assert isinstance(elapsed["state"]["value"], (int, float))
                assert elapsed["locator"]["source_sha256"]
                assert elapsed["locator"]["line_range"]

    if source_id == "gibson-hubbard-1973-lunar-soils-volatilization":
        for row in observations:
            base_id = f"{source_id}::{row['observation_id']}"
            migrated = [
                observation
                for key, observation in migrator.result.observations.items()
                if key == base_id or key.startswith(f"{base_id}::")
            ]
            assert len(migrated) == len(row["values"]["series"])
            for point, observation in zip(row["values"]["series"], migrated):
                assert "duration_h" not in point
                conditions = observation.point_conditions or {}
                duration = conditions.get("duration_h")
                oxygen = conditions.get("fO2_Pa")
                assert duration is not None and duration.state.is_value
                assert duration.locator is not None
                assert oxygen is not None and oxygen.state.is_unknown
                assert oxygen.locator is not None

    if source_id == "nagahara-1996-mgo-sio2-isothermal-evaporation":
        assert all(
            row["values"]["estimated"] is True
            and row["values"]["method_class"] == "figure_only"
            and row["values"]["admission_status"] == "figure_only"
            for row in observations
        )
        for experiment, start_si in zip(doc["experiments"], (60, 62, 64, 68)):
            sample = experiment["sample"]
            start = dict(
                sample["initial_composition"]["state"]["value"]["components"]
            )
            assert start == {"SiO2": start_si, "MgO": 100 - start_si}
            assert sample["starting_composition_inference"]["derived_component"] == "MgO"
        anomalous = next(
            row for row in observations
            if row["observation_id"].endswith("start_sio2_62_residue_series")
        )
        assert next(
            point["SiO2_wt_pct"]
            for point in anomalous["values"]["series"]
            if point["t_min"] == 60
        ) == 66.2
        ambiguous = doc["source_caveats"][0]
        assert ambiguous["locator"]["line_range"] == "31"
        assert "1000 min" in ambiguous["note"]
        assert "47.8–48.5" in ambiguous["note"]
        assert all(
            "ambiguous_marker_cluster" not in key
            for key in migrator.result.observations
        )

    composition_sources = {
        "yakovlev-kosolapov-1972-basalt-fractional-vaporization": {
            "yakovlev_kosolapov_1972_table1_basalt_residual_glasses"
        },
        "yakovlev-parfenova-1980-impactite-melt-vaporization": {
            "yakovlev_parfenova_1980_table3_amphib-gneiss_residue_series",
            "yakovlev_parfenova_1980_table3_granite_residue_series",
        },
        "ulyanov-yakovlev-1981-basalt-isothermal-vacuum": {
            row["observation_id"] for row in observations
        },
        "nagahara-1996-mgo-sio2-isothermal-evaporation": {
            row["observation_id"] for row in observations
        },
    }
    expected_start_ids = composition_sources.get(source_id, set())
    for row in observations:
        if row.get("type") != "composition_series":
            continue
        series = row["values"]["series"]
        assert all(
            point.get("locator", {}).get("source_path")
            and point["locator"].get("source_sha256")
            and point["locator"].get("line_range")
            for point in series
        ), row["observation_id"]
        base_id = f"{source_id}::{row['observation_id']}"
        migrated = [
            observation
            for key, observation in migrator.result.observations.items()
            if key == base_id or key.startswith(f"{base_id}::")
        ]
        assert migrated, row["observation_id"]
        missing_temperatures = [
            observation.observation_id
            for observation in migrated
            if not observation.identity.temperature_K.is_value
        ]
        assert not missing_temperatures, (
            row["observation_id"], missing_temperatures[:8]
        )
        for observation in migrated:
            conditions = observation.point_conditions or {}
            assert conditions, row["observation_id"]
            missing_locators = [
                key
                for key, condition in conditions.items()
                if condition.locator is None
            ]
            assert not missing_locators, (
                row["observation_id"], observation.observation_id,
                missing_locators,
            )
        if source_id in {
            "yakovlev-parfenova-1980-impactite-melt-vaporization",
            "nagahara-1996-mgo-sio2-isothermal-evaporation",
        }:
            for observation in migrated:
                elapsed = (observation.point_conditions or {}).get("time_min")
                assert elapsed is not None, (
                    "missing elapsed condition", row["observation_id"],
                    observation.observation_id, observation.point_conditions,
                )
                assert elapsed.state.is_value, (
                    row["observation_id"], observation.observation_id,
                    observation.point_conditions,
                )
                assert elapsed.locator is not None, (
                    "elapsed condition lacks locator", row["observation_id"],
                    observation.observation_id,
                )
        if source_id in {
            "yakovlev-kosolapov-1972-basalt-fractional-vaporization",
            "ulyanov-yakovlev-1981-basalt-isothermal-vacuum",
        }:
            for observation in migrated:
                elapsed = (observation.point_conditions or {}).get("time_min")
                assert elapsed is not None, (
                    "missing elapsed condition", row["observation_id"],
                    observation.observation_id, observation.point_conditions,
                )
                assert elapsed.state.is_unknown, (
                    row["observation_id"], observation.observation_id,
                    observation.point_conditions,
                )
                assert elapsed.locator is not None, (
                    "elapsed condition lacks locator", row["observation_id"],
                    observation.observation_id,
                )
        if row["observation_id"] in expected_start_ids:
            residue_observations = [
                observation
                for observation in migrated
                if observation.identity.quantity.is_value
                and observation.identity.quantity.value
                is Quantity.RESIDUE_COMPONENT_COMPOSITION
            ]
            assert residue_observations, row["observation_id"]
            for observation in residue_observations:
                conditions = observation.point_conditions or {}
                starting = conditions.get("starting_composition")
                assert starting is not None and starting.state.is_value, (
                    source_id, row["observation_id"], observation.observation_id,
                    conditions,
                )
                assert starting.locator is not None
        elif source_id == "yakovlev-parfenova-1980-impactite-melt-vaporization":
            assert row["values"].get("partial_analysis_not_full_start") is True


def test_w1210_gibson_hubbard_1972_audit_remains_held_not_duplicated() -> None:
    """The distinct abstract is checked against its artifact without a new extract."""
    source_id = "gibson-hubbard-1972-lunar-basalt-volatilization"
    artifact = (
        regolith_corpus_root()
        / "tables"
        / source_id
        / "duplicate-audit.md"
    )
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == (
        "3d6cad3f1f4eeba7447c54bd88a1945f2c370fe38f6c0f7aefa2e2eeb512e71a"
    )
    assert "K=538 ppm" in artifact.read_text(encoding="utf-8")
    assert "Li=9.2 ppm" in artifact.read_text(encoding="utf-8")
    assert not (EXTRACTS / f"{source_id}.yaml").exists()
    held = EXTRACTS / "kems-024-gibson-hubbard-1972.yaml"
    assert held.is_file()
    assert yaml.safe_load(held.read_text(encoding="utf-8"))["source_id"] == (
        "kems-024-gibson-hubbard-1972"
    )
    held_v2 = REPO_ROOT / "data/literature/extracts-v2/kems-024-gibson-hubbard-1972.yaml"
    assert held_v2.is_file()
    assert yaml.safe_load(held_v2.read_text(encoding="utf-8"))["sources"] == [
        "data/literature/extracts/kems-024-gibson-hubbard-1972.yaml"
    ]


@pytest.mark.parametrize(
    ("stored_value", "source_text", "certifies"),
    [
        ("１６５０", "１\u2009６５０", False),
        ("１\u2009６５０", "１\u2009６５０", True),
    ],
)
def test_indexed_fidelity_string_leaf_keeps_digitless_group_boundary(
    stored_value: str,
    source_text: str,
    certifies: bool,
    tmp_path: Path,
):
    """The fidelity gate does not group fullwidth digits as an ASCII number."""
    artifact = tmp_path / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(source_text, encoding="utf-8")

    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    doc["review_status"] = "reviewed"
    doc["species"]["Fe"]["observations"][0]["values"] = {
        "alpha": stored_value
    }
    sample = doc["fidelity_samples"][0]
    sample["value"] = stored_value
    sample["reviewed_by"] = "independent fixture reviewer"
    sample["reviewed_on"] = "2026-12-06"
    sample["locator"] = {"source_path": "text/paper.txt", "page": 1}

    warnings = vle.fidelity_source_warnings(doc, artifact_root=tmp_path)
    source_blind = next(
        (warning for warning in warnings if warning.kind == "source_blind_pin"),
        None,
    )
    assert (source_blind is None) is certifies
    if certifies:
        assert warnings == []
        assert vle.certify_extract_source_fidelity(doc, artifact_root=tmp_path) == []
    else:
        assert source_blind is not None
        assert source_blind.reason_codes_by_pin == (frozenset({"cited_token_absent"}),)
        assert any(
            "source certification refused" in refusal
            for refusal in vle.certify_extract_source_fidelity(
                doc, artifact_root=tmp_path
            )
        )


@pytest.mark.parametrize(
    ("leaf", "text", "expected"),
    [
        ("１６５０", "１\u2009６５０", False),
        ("１\u2009６５０", "１\u2009６５０", True),
        ("1650", "1\u2009650", True),
        ("1100", "1 100", False),
        ("100", "1 100", True),
        ("12345", "12\u2009345", True),
        ("34567", "12\u200934\u2009567", False),
    ],
)
def test_indexed_string_leaf_matches_uncached_digit_group_verdict(
    leaf: str, text: str, expected: bool
):
    """Indexing preserves the uncached matcher across digit-group shapes."""
    citation_index = vle._CitationTextIndex(text)

    indexed = vle._string_leaf_in_text(leaf, text, citation_index)
    uncached = vle._string_leaf_in_text(leaf, text)

    assert indexed is uncached
    assert indexed is expected


def test_html_cell_address_is_a_typed_refusal(tmp_path: Path):
    """An address that does not select one cell refuses, including when the
    digits sit in the file.
    """
    prose = "the oxide is 6.98 percent\n"
    two_tables = (
        "<table><tr><td>1.10</td></tr></table>\n"
        "<table><tr><td>6.98</td></tr></table>\n"
    )
    cut_table = "<table>\n<tr><td>6.98</td></tr></table>\n"
    bad_span = '<table><tr><td rowspan="0">6.98</td></tr></table>\n'
    cases = (
        ("absent", prose, {"table_row": 1, "table_column": 1}, "html_table_absent"),
        ("row-only", _HTML_CROSS_ROW, {"table_row": 1}, "html_cell_address_incomplete"),
        (
            "column-only",
            _HTML_CROSS_ROW,
            {"table_column": 1},
            "html_cell_address_incomplete",
        ),
        (
            "zero",
            _HTML_CROSS_ROW,
            {"table_row": 0, "table_column": 1},
            "html_cell_address_invalid",
        ),
        (
            "bool",
            _HTML_CROSS_ROW,
            {"table_row": True, "table_column": 1},
            "html_cell_address_invalid",
        ),
        (
            "float",
            _HTML_CROSS_ROW,
            {"table_row": 1.0, "table_column": 1},
            "html_cell_address_invalid",
        ),
        (
            "dotted",
            _HTML_CROSS_ROW,
            {"table_row": "2.0", "table_column": "1"},
            "html_cell_address_invalid",
        ),
        (
            "disagree",
            _HTML_CROSS_ROW,
            {"table_row": 1, "table_row_number": 2, "table_column": 2},
            "html_cell_address_invalid",
        ),
        ("ambiguous", two_tables, {"table_row": 1, "table_column": 1}, "html_table_ambiguous"),
        (
            "both-covered",
            two_tables,
            {"table_row": 1, "table_column": 1, "line_range": "1-2"},
            "html_table_ambiguous",
        ),
        (
            "outside",
            _HTML_CROSS_ROW,
            {"table_row": 9, "table_column": 1},
            "html_cell_outside_table",
        ),
        (
            "bad-span",
            bad_span,
            {"table_row": 1, "table_column": 1},
            "html_table_span_invalid",
        ),
        (
            "cut-first",
            cut_table,
            {"table_row": 1, "table_column": 1, "line_range": "1"},
            "cuts through",
        ),
        (
            "cut-second",
            cut_table,
            {"table_row": 1, "table_column": 1, "line_range": "2"},
            "cuts through",
        ),
    )
    failures: list[str] = []
    for name, source, extra, needle in cases:
        doc = _html_source_document(
            tmp_path, 6.98, source, locator_extra=extra
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=name, artifact_root=tmp_path
        )
        joined = "\n".join(errors)
        if "source_blind_pin" not in joined or needle not in joined:
            failures.append(f"{name}: {errors}")
    selected = _html_source_document(
        tmp_path,
        6.98,
        two_tables,
        locator_extra={"table_row": 1, "table_column": 1, "line_range": "2"},
    )
    errors = vle.certify_extract_source_fidelity(
        selected, label="second-table", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"line 2 selects 6.98: {errors}")
    other = _html_source_document(
        tmp_path,
        1.10,
        two_tables,
        locator_extra={"table_row": 1, "table_column": 1, "line_range": "2"},
    )
    errors = vle.certify_extract_source_fidelity(
        other, label="second-table-other", artifact_root=tmp_path
    )
    if not errors or "source_blind_pin" not in "\n".join(errors):
        failures.append(f"line 2 refuses 1.10: {errors}")
    covered = _html_source_document(
        tmp_path,
        6.98,
        cut_table,
        locator_extra={"table_row": 1, "table_column": 1, "line_range": "1-2"},
    )
    errors = vle.certify_extract_source_fidelity(
        covered, label="cut-covered", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"covering span accepts 6.98: {errors}")
    unaddressed = _html_source_document(tmp_path, 6.98, prose)
    errors = vle.certify_extract_source_fidelity(
        unaddressed, label="prose", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"prose without a cell address accepts 6.98: {errors}")
    power_cell = "<table><tr><td>10<sup>3</sup></td></tr></table>\n"
    power_pins = (
        (103, False),
        (1000, True),
        (1e3, True),
        ("1e3", True),
        ("10^3", True),
        ("1×10^3", True),
    )
    for pin, accepts in power_pins:
        doc = _html_source_document(
            tmp_path,
            pin,
            power_cell,
            locator_extra={"table_row": 1, "table_column": 1},
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"power-{pin!r}", artifact_root=tmp_path
        )
        joined = "\n".join(errors)
        if accepts and errors:
            failures.append(f"power accept {pin!r}: {errors}")
        if not accepts and (
            "source_blind_pin" not in joined or "superscript_in_cell" not in joined
        ):
            failures.append(f"power refuse {pin!r}: {errors}")
    structured = (
        ("<table><tr><td>10<sup>3</sup>2</td></tr></table>\n", 1e3, False),
        ("<table><tr><td>2 10<sup>3</sup></td></tr></table>\n", 1e3, False),
        ("<table><tr><td>1.5\u00d710<sup>3</sup></td></tr></table>\n", 1.5e3, True),
        ("<table><tr><td>1.5\u00d710<sup>3</sup></td></tr></table>\n", "1.5e3", True),
        (
            "<table><tr><td>1.5\u00d710<sup>3</sup></td></tr></table>\n",
            "1.5\u00d710^3",
            True,
        ),
        ("<table><tr><td>1.5\u00d710<sup>3</sup></td></tr></table>\n", 1500, True),
        ("<table><tr><td>1.5x10<sup>3</sup></td></tr></table>\n", 1.5e3, True),
        ("<table><tr><td>1.5\u00b710<sup>3</sup></td></tr></table>\n", 1.5e3, True),
        ("<table><tr><td>-10<sup>2</sup></td></tr></table>\n", -100.0, True),
        ("<table><tr><td>-10<sup>2</sup></td></tr></table>\n", 100.0, False),
        ("<table><tr><td>-10<sup>2</sup></td></tr></table>\n", "-10^2", True),
        ("<table><tr><td>--10<sup>2</sup></td></tr></table>\n", -100.0, False),
        ("<table><tr><td>--10<sup>2</sup></td></tr></table>\n", 100.0, False),
        ("<table><tr><td>+-10<sup>2</sup></td></tr></table>\n", -100.0, False),
        ("<table><tr><td>+-10<sup>2</sup></td></tr></table>\n", 100.0, False),
        (
            "<table><tr><td>-\u221210<sup>2</sup></td></tr></table>\n",
            -100.0,
            False,
        ),
        (
            "<table><tr><td>-\u221210<sup>2</sup></td></tr></table>\n",
            100.0,
            False,
        ),
        (
            "<table><tr><td>-1.5\u00d710<sup>3</sup></td></tr></table>\n",
            -1500.0,
            True,
        ),
        (
            "<table><tr><td>-1.5\u00d710<sup>3</sup></td></tr></table>\n",
            1500.0,
            False,
        ),
    )
    for cell, pin, accepts in structured:
        doc = _html_source_document(
            tmp_path,
            pin,
            cell,
            locator_extra={"table_row": 1, "table_column": 1},
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"power-struct-{pin!r}", artifact_root=tmp_path
        )
        joined = "\n".join(errors)
        if accepts and errors:
            failures.append(f"power structure accept {pin!r}: {errors}")
        if not accepts and (
            "source_blind_pin" not in joined or "superscript_in_cell" not in joined
        ):
            failures.append(f"power structure refuse {pin!r}: {errors}")
    assert failures == []


# The superscript-cell family. Each axis is a branch of the power grammar:
# one leading sign (or a second sign), a base (or none), a times mark (or
# none), and a superscript exponent (or none). The product is every shape.
_SUPERSCRIPT_CELL_SIGNS = ("", "+", "-", "--", "+-", "-\u2212")
_SUPERSCRIPT_CELL_BASES = ("", "0", "10", "1.5", ".5")
_SUPERSCRIPT_CELL_TIMES = ("", "\u00d7", "x", "\u00b7")
_SUPERSCRIPT_CELL_EXPONENTS = ("", "2", "-2", "+3")


def _superscript_cell_family() -> list[str]:
    """Every superscript cell in the grammar product, as one HTML table."""
    cells: list[str] = []
    for sign, base, times, exponent in itertools.product(
        _SUPERSCRIPT_CELL_SIGNS,
        _SUPERSCRIPT_CELL_BASES,
        _SUPERSCRIPT_CELL_TIMES,
        _SUPERSCRIPT_CELL_EXPONENTS,
    ):
        marked = f"{times}10" if times else ""
        inner = f"{sign}{base}{marked}<sup>{exponent}</sup>"
        cells.append(f"<table><tr><td>{inner}</td></tr></table>\n")
    cells.append("<table><tr><td>10<sup>3</sup>2</td></tr></table>\n")
    return cells


def test_superscript_cell_family_certifies_or_refuses(tmp_path: Path):
    """A superscript cell returns a certification result. It does not raise.

    ``<sup>2</sup>`` has an empty base. That cell refuses with
    ``superscript_in_cell``. ``0<sup>2</sup>`` is ``0**2``, which is
    positive zero, so ``0.0`` certifies and ``-0.0`` refuses.
    ``-0<sup>2</sup>`` is that power negated with ``copy_negate``, so
    ``-0.0`` certifies and ``0.0`` refuses. The product is one context
    that traps an inexact result. ``12345678901234567890123456789<sup>1</sup>``
    refuses the rounded spelling ``1.2345678901234567890123456790e28``.
    ``10<sup>-1000</sup>`` refuses 0. ``1.5×10<sup>3</sup>`` certifies
    1500. The sign comparison is ``_same_signed_decimal`` on both the
    plain-cell path and the two superscript equalities. The expected
    sign bits come from ``Decimal``, not from the gate. Pin 1 certifies
    none of the product. A leading ``x`` with an empty base is an element
    letter, so that cell refuses with ``charged_species_unsupported``.
    Every other shape refuses with ``superscript_in_cell``.
    """
    reader = inspect.getsource(vle._read_superscript_power)
    assert 'prefix[:1] in {"+", "-"}' in reader
    assert "with localcontext() as ctx:" in reader
    assert "value.copy_negate()" in reader
    for trap in (
        "Inexact",
        "Rounded",
        "Underflow",
        "Overflow",
        "Subnormal",
        "InvalidOperation",
    ):
        assert f"ctx.traps[{trap}] = True" in reader
    assert not hasattr(vle, "_power_product")
    leaf = inspect.getsource(vle._superscript_leaf_certifies)
    assert leaf.count("and _same_signed_decimal") == 2
    assert "_same_signed_decimal" in inspect.getsource(vle._cell_certifies_leaf)
    assert vle._superscript_power_decimal("2", ((0, 1),)) is None
    positive_zero = Decimal(0) ** 2
    negative_zero = Decimal(repr(-0.0))
    assert positive_zero.as_tuple().sign == 0
    assert negative_zero.as_tuple().sign == 1
    negated = vle._superscript_power_decimal("-02", ((2, 3),))
    assert negated is not None and negated.is_zero()
    assert negated.as_tuple().sign == 1
    long_base = "12345678901234567890123456789"
    assert (
        vle._superscript_power_decimal(
            long_base + "1", ((len(long_base), len(long_base) + 1))
        )
        is None
    )
    tiny = vle._superscript_power_decimal("10-1000", ((2, 7),))
    assert tiny is None or not tiny.is_zero()
    assert vle._superscript_power_decimal("1.5\u00d7103", ((6, 7),)) == Decimal(1500)
    pins = (
        ("<table><tr><td><sup>2</sup></td></tr></table>\n", 2, False),
        ("<table><tr><td>0<sup>2</sup></td></tr></table>\n", 0.0, True),
        ("<table><tr><td>0<sup>2</sup></td></tr></table>\n", -0.0, False),
        ("<table><tr><td>-0<sup>2</sup></td></tr></table>\n", -0.0, True),
        ("<table><tr><td>-0<sup>2</sup></td></tr></table>\n", 0.0, False),
        (
            "<table><tr><td>12345678901234567890123456789<sup>1</sup></td></tr></table>\n",
            "1.2345678901234567890123456790e28",
            False,
        ),
        (
            "<table><tr><td>12345678901234567890123456789<sup>1</sup></td></tr></table>\n",
            1.2345678901234567890123456790e28,
            False,
        ),
        ("<table><tr><td>10<sup>-1000</sup></td></tr></table>\n", 0, False),
        ("<table><tr><td>10<sup>-1000</sup></td></tr></table>\n", 0.0, False),
        (
            "<table><tr><td>1.5\u00d710<sup>3</sup></td></tr></table>\n",
            1500,
            True,
        ),
    )
    for cell, pin, accepts in pins:
        doc = _html_source_document(
            tmp_path,
            pin,
            cell,
            locator_extra={"table_row": 1, "table_column": 1},
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"sup-pin-{pin!r}", artifact_root=tmp_path
        )
        if accepts:
            assert errors == [], (cell, pin, errors)
            continue
        joined = "\n".join(errors)
        assert "source_blind_pin" in joined, (cell, pin, errors)
        assert "superscript_in_cell" in joined, (cell, pin, errors)
    family = _superscript_cell_family()
    assert "<table><tr><td><sup>2</sup></td></tr></table>\n" in family
    assert "<table><tr><td>0<sup>2</sup></td></tr></table>\n" in family
    # Pin 1 is not a power in this product. The typed reason is structural:
    # a leading x and an empty base is an element letter; everything else
    # is a superscript cell. 6 signs * 4 exponents = 24 charged cells.
    # The product is 6*5*4*4 = 480. The other 456, plus ``10<sup>3</sup>2``,
    # are 457.
    built: list[str] = []
    charged_count = 0
    superscript_count = 0
    family_failures: list[str] = []
    shapes = list(
        itertools.product(
            _SUPERSCRIPT_CELL_SIGNS,
            _SUPERSCRIPT_CELL_BASES,
            _SUPERSCRIPT_CELL_TIMES,
            _SUPERSCRIPT_CELL_EXPONENTS,
        )
    )
    shapes.append(("", "10", "", "3-trailing"))
    for sign, base, times, exponent in shapes:
        if exponent == "3-trailing":
            cell = "<table><tr><td>10<sup>3</sup>2</td></tr></table>\n"
            expected = "superscript_in_cell"
        else:
            marked = f"{times}10" if times else ""
            inner = f"{sign}{base}{marked}<sup>{exponent}</sup>"
            cell = f"<table><tr><td>{inner}</td></tr></table>\n"
            expected = (
                "charged_species_unsupported"
                if times == "x" and base == ""
                else "superscript_in_cell"
            )
        built.append(cell)
        if expected == "charged_species_unsupported":
            charged_count += 1
        else:
            superscript_count += 1
        other = (
            "superscript_in_cell"
            if expected == "charged_species_unsupported"
            else "charged_species_unsupported"
        )
        doc = _html_source_document(
            tmp_path,
            1,
            cell,
            locator_extra={"table_row": 1, "table_column": 1},
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label="sup-family", artifact_root=tmp_path
        )
        joined = "\n".join(errors)
        if (
            not errors
            or expected not in joined
            or other in joined
            or "source_blind_pin" not in joined
        ):
            family_failures.append(f"{expected} {cell!r}: {errors}")
    assert built == family
    assert family_failures == []
    assert charged_count == 24
    assert superscript_count == 457


def test_formula_label_matches_markup_and_refuses_numbers(tmp_path: Path):
    """Formula and species labels fold subscript markup. Numbers do not.

    The product is each printed markup against ``formula`` and ``species``,
    in running text and as one HTML cell. A value key, a longer formula,
    and a numeric leaf against Unicode-only digits or a formula cell refuse.
    """
    assert "_normalize_formula_label" not in inspect.getsource(vle._leaf_in_text)
    assert "_normalize_formula_label" not in inspect.getsource(vle._cell_certifies_leaf)
    formula_text = inspect.getsource(vle._formula_label_in_text)
    assert "_fold_digit_groups" not in formula_text
    assert "_printed_value_carried" not in formula_text
    assert "_formula_run_char" in formula_text
    normalizer = inspect.getsource(vle._normalize_formula_label)
    assert "fold_subscript_digits" in normalizer
    assert "_fold_digit_groups" not in normalizer
    assert "_fold_digit_groups" not in inspect.getsource(vle._formula_cell_matches)
    assert not hasattr(vle, "_SUBSCRIPT_DIGIT_FOLD")
    score_text = (REPO_ROOT / "simulator/battery/score.py").read_text(encoding="utf-8")
    assert "fold_subscript_digits" in score_text
    assert 'maketrans("₀₁₂₃₄₅₆₇₈₉"' not in score_text
    assert vle._formula_label_in_text("SiO2", "SiO2 100") is True
    assert vle._formula_label_in_text("SiO2100", "SiO2 100") is False
    assert vle._leaf_in_text(100, "SiO2 100") is True
    assert vle._leaf_in_text(1550, "1 550") is False
    assert vle._fold_digit_groups("SiO2 100") == "SiO2 100"
    dispatch = inspect.getsource(vle._pinned_leaf_certifies)
    assert dispatch.index("formula_label") < dispatch.index("_formula_label_in_text")
    assert dispatch.index("formula_label") < dispatch.index("_formula_cell_matches")
    assert dispatch.index("_formula_cell_matches") < dispatch.index("_cell_certifies_leaf")
    assert dispatch.index("_formula_label_in_text") < dispatch.index("_leaf_in_text")
    reason = inspect.getsource(vle._locator_source_blind_reason)
    assert reason.count("_pinned_leaf_certifies") == 5
    assert reason.count("_charged_formula_miss(") == 1
    assert "_pinned_leaf_in_text" not in reason
    assert "_pinned_leaf_in_cells" not in reason
    mineru_text = (REPO_ROOT / "tools/mineru_table_draft.py").read_text(encoding="utf-8")
    validator_text = (REPO_ROOT / "tools/validate_literature_extracts.py").read_text(
        encoding="utf-8"
    )
    assert mineru_text.count("⁺⁻⁰¹²³⁴⁵⁶⁷⁸⁹") == 1
    assert "⁺⁻⁰¹²³⁴⁵⁶⁷⁸⁹" not in validator_text
    assert "UNICODE_SUPERSCRIPTS" not in validator_text
    assert "is_superscripted" in validator_text
    assert vle._explicit_power_decimal("-10^2") == Decimal("-100")
    assert vle._explicit_power_decimal("-10^2") != Decimal("100")
    assert vle._explicit_power_decimal("--10^2") is None
    assert vle._explicit_power_decimal("+-10^2") is None
    assert vle._explicit_power_decimal("-\u221210^2") is None
    assert vle._superscript_power_decimal("-102", ((3, 4),)) == Decimal("-100")
    assert vle._superscript_power_decimal("--102", ((4, 5),)) is None
    assert vle._superscript_power_decimal("+-102", ((4, 5),)) is None
    assert vle._superscript_power_decimal("-\u2212102", ((4, 5),)) is None
    for numeric in ("2", "2.0", "6.98", "1e-999"):
        assert vle._formula_label_in_text(numeric, "SiO_{2}") is False
        assert vle._formula_label_in_text(numeric, "SiO₂") is False
        assert vle._formula_cell_matches(numeric, " $SiO_{2}$ ") is False
        assert vle._formula_cell_matches(numeric, "₂") is False
        assert vle._formula_cell_matches(numeric, "_{2}") is False
    failures: list[str] = []
    for label, markup in _FORMULA_MARKUPS:
        for key in ("formula", "species"):
            prose = _html_source_document(
                tmp_path,
                label,
                f"oxide {markup} end\n",
                key=key,
            )
            errors = vle.certify_extract_source_fidelity(
                prose, label=f"prose-{key}", artifact_root=tmp_path
            )
            if errors:
                failures.append(f"prose {key} {label} ~ {markup!r}: {errors}")
            cell = (
                "<table><tr>"
                f"<td>{markup}</td>"
                "</tr></table>\n"
            )
            cited = _html_source_document(
                tmp_path,
                label,
                cell,
                key=key,
                locator_extra={"table_row": 1, "table_column": 1},
            )
            errors = vle.certify_extract_source_fidelity(
                cited, label=f"cell-{key}", artifact_root=tmp_path
            )
            if errors:
                failures.append(f"cell {key} {label} ~ {markup!r}: {errors}")
    for addressing in ("field", "value_key"):
        doc = _html_source_document(
            tmp_path,
            "SiO2",
            "oxide SiO_{2} end\n",
            key="formula",
            addressing=addressing,
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=addressing, artifact_root=tmp_path
        )
        if errors:
            failures.append(f"{addressing}: {errors}")
    alpha = _html_source_document(
        tmp_path,
        "SiO2",
        "oxide SiO_{2} end\n",
        key="alpha",
    )
    errors = vle.certify_extract_source_fidelity(
        alpha, label="alpha-key", artifact_root=tmp_path
    )
    if not errors or "source_blind_pin" not in "\n".join(errors):
        failures.append(f"alpha key refuses SiO_{{2}}: {errors}")
    longer = _html_source_document(
        tmp_path,
        "SiO2",
        "oxide SiO_{22} end\n",
        key="formula",
    )
    errors = vle.certify_extract_source_fidelity(
        longer, label="longer", artifact_root=tmp_path
    )
    if not errors or "source_blind_pin" not in "\n".join(errors):
        failures.append(f"SiO_{{22}} refuses SiO2: {errors}")
    extra = _html_source_document(
        tmp_path,
        "SiO2",
        "<table><tr><td>SiO_{2} extra</td></tr></table>\n",
        key="formula",
        locator_extra={"table_row": 1, "table_column": 1},
    )
    errors = vle.certify_extract_source_fidelity(
        extra, label="extra", artifact_root=tmp_path
    )
    if not errors or "source_blind_pin" not in "\n".join(errors):
        failures.append(f"longer cell refuses SiO2: {errors}")
    numeric_leaves = (2, 2.0, 3, "2", 6.98)
    unicode_sources = {
        2: "oxide SiO₂ end\n",
        2.0: "oxide SiO₂ end\n",
        3: "oxide Fe₂O₃ end\n",
        "2": "standalone ₂\n",
        6.98: "oxide SiO₂ end\n",
    }
    for pin in numeric_leaves:
        doc = _html_source_document(
            tmp_path,
            pin,
            unicode_sources[pin],
            key="formula",
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"unicode-{pin!r}", artifact_root=tmp_path
        )
        if not errors or "source_blind_pin" not in "\n".join(errors):
            failures.append(f"unicode numeric {pin!r}: {errors}")
        for markup in (" $SiO_{2}$ ", "_{2}", "₂"):
            cell = f"<table><tr><td>{markup}</td></tr></table>\n"
            doc = _html_source_document(
                tmp_path,
                pin,
                cell,
                key="formula",
                locator_extra={"table_row": 1, "table_column": 1},
            )
            errors = vle.certify_extract_source_fidelity(
                doc, label=f"formula-cell-{pin!r}", artifact_root=tmp_path
            )
            if not errors or "source_blind_pin" not in "\n".join(errors):
                failures.append(f"formula cell {markup!r} numeric {pin!r}: {errors}")
    for index, subscript in enumerate(_SUBSCRIPT_DIGITS):
        prose = _html_source_document(
            tmp_path,
            index,
            f"label SiO{subscript} end\n",
            key="formula",
        )
        errors = vle.certify_extract_source_fidelity(
            prose, label=f"digit-{index}", artifact_root=tmp_path
        )
        if not errors or "source_blind_pin" not in "\n".join(errors):
            failures.append(f"subscript {subscript} refuses {index}: {errors}")
        label = _html_source_document(
            tmp_path,
            f"SiO{index}",
            f"label SiO{subscript} end\n",
            key="formula",
        )
        errors = vle.certify_extract_source_fidelity(
            label, label=f"formula-digit-{index}", artifact_root=tmp_path
        )
        if errors:
            failures.append(f"SiO{index} accepts SiO{subscript}: {errors}")
    csv_doc = _html_source_document(
        tmp_path,
        "SiO2",
        "SiO_{2}\n",
        key="formula",
        relative="tables/formula.csv",
    )
    errors = vle.certify_extract_source_fidelity(
        csv_doc, label="csv-formula", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"csv formula cell: {errors}")
    csv_number = _html_source_document(
        tmp_path,
        2,
        "SiO_{2}\n",
        key="formula",
        relative="tables/formula.csv",
    )
    errors = vle.certify_extract_source_fidelity(
        csv_number, label="csv-number", artifact_root=tmp_path
    )
    if not errors or "source_blind_pin" not in "\n".join(errors):
        failures.append(f"csv formula cell refuses 2: {errors}")
    folded = {
        "SiO $_{2}$": "SiO 2",
        "SiO $_2$": "SiO 2",
        "CaO/SiO $_{2}$ ratio": "CaO/SiO 2 ratio",
        "\\mathrm{SiO}_{2}": "SiO2",
        r"${\mathrm{{Al}}}_{2}{\mathrm{O}}_{3}$": "Al2O3",
        r"{\mathrm{{Al}}}_{2}{\mathrm{O}}_{3}": "Al2O3",
        "6.98 Fe_{2}O_{3}": "6.98 Fe2O3",
        "10 Al_{2}O_{3}": "10 Al2O3",
        "0.5 H_{2}O": "0.5 H2O",
        "page 2 stays": "page 2 stays",
        "Table 2 stays": "Table 2 stays",
        "Fe 2 O 3": "Fe 2 O 3",
        "Fe2 O3": "Fe2 O3",
        "H2 O2": "H2 O2",
        "oxide SiO 2 N2 end": "oxide SiO 2 N2 end",
        "CO2 N2": "CO2 N2",
        "SiO 2": "SiO 2",
        "(OH) 2": "(OH) 2",
        "SiO2 Al2O3": "SiO2 Al2O3",
        "SiO2Al2O3": "SiO2Al2O3",
    }
    for raw, expected in folded.items():
        got = vle._normalize_formula_label(raw)
        if got != expected:
            failures.append(f"fold {raw!r}: {got!r} != {expected!r}")
    prose_pins = (
        ("formula", "SiO2", "SiO $_{2}$", False),
        ("formula", "SiO2", "SiO $_2$", False),
        ("formula", "SiO2", "CaO/SiO $_{2}$ ratio", False),
        ("formula", "SiO2", "\\mathrm{SiO}_{2}", True),
        ("formula", "Al2O3", r"${\mathrm{{Al}}}_{2}{\mathrm{O}}_{3}$", True),
        ("formula", "Fe2O3", "6.98 Fe_{2}O_{3}", True),
        ("alpha", 6.98, "6.98 Fe_{2}O_{3}", True),
        ("alpha", 2, "6.98 Fe_{2}O_{3}", False),
        ("alpha", "2", "SiO_{2}", False),
        ("alpha", 2, "SiO_{2}", False),
        ("alpha", 2, "Fe_{2}O_{3}", False),
        ("alpha", "2", "Fe_{2}O_{3}", False),
        ("alpha", 3, "Fe_{2}O_{3}", False),
        ("alpha", 2, "SiO₂", False),
        ("alpha", "2", "SiO₂", False),
        ("alpha", 100, "SiO_{2} 100", True),
        ("alpha", 2, "SiO_{2} 100", False),
        ("alpha", 2, "SiO 2", True),
        ("formula", "Al2O3", "10 Al_{2}O_{3}", True),
        ("alpha", 10, "10 Al_{2}O_{3}", True),
        ("formula", "H2O", "0.5 H_{2}O", True),
        ("alpha", 0.5, "0.5 H_{2}O", True),
        ("species", "CO", "oxide CO₂ only\n", False),
        ("species", "CO", "the gas CO end\n", True),
        ("formula", "SiO₂", "oxide SiO₂₂ end\n", False),
        ("formula", "SiO₂", "oxide SiO₂ end\n", True),
        ("formula", "SiO2", "SiO2 Al2O3", True),
        ("formula", "Al2O3", "SiO2 Al2O3", True),
        ("formula", "SiO2", "SiO2Al2O3", False),
        ("formula", "Al2O3", "SiO2Al2O3", False),
        ("formula", "H2O2", "H2 O2", False),
        ("formula", "H2", "H2 O2", True),
        ("formula", "O2", "H2 O2", True),
        ("formula", "Fe2O3", "Fe 2 O 3", False),
        ("formula", "SiO2", "SiO 2", False),
        ("formula", "Fe", "Fe 6.98", True),
        ("species", "Fe", "Fe 6.98", True),
        ("alpha", 6.98, "Fe 6.98", True),
        ("formula", "Fe6", "Fe 6.98", False),
        ("formula", "Ca(OH)2", "Ca(OH) 2", False),
        ("formula", "(OH)2", "(OH) 2", False),
        ("formula", "SiO2", "oxide SiO 2 N2 end", False),
        ("formula", "SiO2N2", "oxide SiO 2 N2 end", False),
        ("formula", "CO2N2", "CO2 N2", False),
        ("formula", "CO2", "CO2 N2", True),
        ("formula", "N2", "CO2 N2", True),
        ("formula", "SiO2", "SiO2 100", True),
        ("formula", "SiO2100", "SiO2 100", False),
        ("alpha", 100, "SiO2 100", True),
    )
    for key, pin, source, accepts in prose_pins:
        doc = _html_source_document(tmp_path, pin, source + "\n", key=key)
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"review-{key}-{pin!r}", artifact_root=tmp_path
        )
        if accepts and errors:
            failures.append(f"accept {key} {pin!r} ~ {source!r}: {errors}")
        if not accepts and (
            not errors or "source_blind_pin" not in "\n".join(errors)
        ):
            failures.append(f"refuse {key} {pin!r} ~ {source!r}: {errors}")
    cell_pins = (
        ("formula", "SiO2", "SiO $_{2}$", False),
        ("formula", "SiO2", "SiO $_2$", False),
        ("formula", "SiO2", "\\mathrm{SiO}_{2}", True),
        ("formula", "Al2O3", r"${\mathrm{{Al}}}_{2}{\mathrm{O}}_{3}$", True),
        ("species", "CO", "CO₂", False),
        ("formula", "SiO₂", "SiO₂₂", False),
        ("formula", "SiO2", "SiO₂₂", False),
        ("formula", "H2O2", "H2 O2", False),
        ("formula", "CO2N2", "CO2 N2", False),
        ("formula", "SiO2N2", "SiO 2 N2", False),
    )
    for key, pin, cell_text, accepts in cell_pins:
        cell = f"<table><tr><td>{cell_text}</td></tr></table>\n"
        doc = _html_source_document(
            tmp_path,
            pin,
            cell,
            key=key,
            locator_extra={"table_row": 1, "table_column": 1},
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"review-cell-{key}-{pin!r}", artifact_root=tmp_path
        )
        if accepts and errors:
            failures.append(f"cell accept {key} {pin!r} ~ {cell_text!r}: {errors}")
        if not accepts and (
            not errors or "source_blind_pin" not in "\n".join(errors)
        ):
            failures.append(f"cell refuse {key} {pin!r} ~ {cell_text!r}: {errors}")
    assert failures == []


def test_printed_phase_row_formula_fields_use_formula_label_matching():
    for field in ("sample", "analyte", "species_as_printed"):
        sample = {
            "path": (
                "species.CaO.observations[phase-row].values.rows[3]."
                f"{field}"
            )
        }
        assert vle._sample_root_is_formula_label(sample)
        leaf = vle._pinned_leaves("Al2O3", formula_label=True)[0]
        assert vle._pinned_leaf_certifies(leaf, r"$Al_2O_3$")


# Cartesian product of the token-boundary invariant. Layout "apart" is
# W(A) W(B). Layout "together" is W(A B), one wrapper with a space inside
# it. Plain, Unicode, and _{n} have no outer delimiter, so the two layouts
# are the same string and both still have to keep the space.
_FORMULA_TOKEN_PAIRS = (
    ("H2", "O2"),
    ("SiO2", "Al2O3"),
    ("SiO2", "100"),
    ("Fe2O3", "6.98"),
    ("Fe2", "O3"),
    ("CO", "CO2"),
    # A count after a space is its own token. Nothing joins it back.
    ("SiO", "2"),
    ("Fe", "6.98"),
    ("(OH)", "2"),
)
# Spaces the deleted symbol-count join used to remove.
_FORMULA_GAPS = (" ", "\u00a0", "\u2009", "\u202f")
# A caret is a superscript. The plain formula is what deleting ``^`` would
# invent. The number is the superscript's own digit.
_SUPERSCRIPT_TOKENS = (
    ("$O^{2-}$", "O2", 2),
    ("$Fe^{2+}$", "Fe2", 2),
    ("$SiO^{2}$", "SiO2", 2),
)
_FORMULA_TOKEN_WRAPPERS = (
    "plain",
    "dollar",
    "mathrm",
    "nested",
    "unicode",
    "brace",
)
# Sub-formula inside a compound. The stored label must be the whole run.
# Parentheses and the charge mark · stay inside that run.
_FORMULA_COMPOUNDS = (
    ("Fe2(SO4)3", ("SO4",)),
    ("CaO\u00b7SiO2", ("SiO2",)),
)
# Charged species are unsupported. Each source is one raw token. Fe, Fe2,
# and Fe^{2+} all refuse. A separate neutral Fe in the same text still
# certifies Fe. The mathrm form closes the brace before the charge.
_CHARGED_SPECIES_LABELS = ("Fe", "Fe2", "Fe^{2+}")
# Unicode charge signs. Each source refuses its neutral label.
_UNICODE_CHARGE_SOURCES = (
    ("Cl", "Cl\u2212"),
    ("Cl", "Cl\u207b"),
    ("Na", "Na\u207a"),
    ("SO4", "SO\u2084\u00b2\u207b"),
)
_CHARGED_SPECIES_SOURCES = (
    ("dollar", "$Fe^{2+}$"),
    ("mathrm", "$\\mathrm{Fe}^{2+}$"),
    ("nested", "${\\mathrm{{Fe}}^{2+}}$"),
    ("sup", "Fe<sup>2+</sup>"),
    ("unicode-plus", "Fe\u207a"),
    ("unicode-two", "Fe\u00b2\u207a"),
    ("caret", "Fe^{2+}"),
)
_FORMULA_UNICODE_DIGITS = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")


def _formula_count_body(token: str, kind: str) -> str:
    """Spell one token's own digits. A plain number stays contiguous."""
    if re.fullmatch(r"\d+(?:\.\d+)?", token):
        return token
    if kind == "unicode":
        return re.sub(
            r"\d+",
            lambda match: match.group(0).translate(_FORMULA_UNICODE_DIGITS),
            token,
        )
    if kind == "plain":
        return token
    return re.sub(r"\d+", lambda match: "_{" + match.group(0) + "}", token)


def _formula_wrap_body(body: str, kind: str) -> str:
    if kind == "dollar":
        return f"${body}$"
    if kind == "mathrm":
        return f"$\\mathrm{{{body}}}$"
    if kind == "nested":
        return "${\\mathrm{{" + body + "}}}$"
    return body


def _formula_pair_text(
    left: str, right: str, kind: str, layout: str, gap: str = " "
) -> str:
    """``apart`` wraps each token. ``together`` wraps both around ``gap``."""
    left_body = _formula_count_body(left, kind)
    right_body = _formula_count_body(right, kind)
    if layout == "together" and kind in ("dollar", "mathrm", "nested"):
        return _formula_wrap_body(f"{left_body}{gap}{right_body}", kind)
    return (
        f"{_formula_wrap_body(left_body, kind)}{gap}"
        f"{_formula_wrap_body(right_body, kind)}"
    )


def _formula_citation(token: str) -> tuple[str, object]:
    """Formula key for a formula. A plain number certifies as a number."""
    if re.fullmatch(r"\d+", token):
        return "alpha", int(token)
    if re.fullmatch(r"\d+\.\d+", token):
        return "alpha", float(token)
    return "formula", token


def test_formula_fold_preserves_whitespace_tokens(tmp_path: Path):
    """Label folding keeps a space between tokens.

    Invariant: folding does not change how many whitespace-separated
    tokens the cited text has. A space always separates tokens. No
    wrapper or spacing joins a token across a space. Markup is removed
    inside each token. For every wrapper and every pair, ``W(A) W(B)``
    and ``W(A B)`` certify A and certify B and do not certify AB.
    ``SiO 2`` does not certify ``SiO2``. ``Fe 6.98`` certifies ``Fe``
    and ``6.98`` and does not certify ``Fe6``. ``(OH) 2`` does not
    certify ``(OH)2``.
    A token that contains ``^`` does not certify as that plain formula
    or as a plain number. A neighbour token still certifies. A subscript
    digit inside a formula token does not certify as a number, for every
    wrapper. A separate number token still certifies. A sub-formula inside
    a compound is not the compound: ``SO4`` is not ``Fe2(SO4)3``, and
    ``SiO2`` is not ``CaO·SiO2``. A raw token with a caret, ``<sup>``,
    a Unicode superscript, or a charge sign beside an uppercase element
    letter is unsupported. ``Fe``, ``Fe2``, and ``Fe^{2+}`` refuse with
    ``charged_species_unsupported``, including a CSV cell. A neutral
    ``Fe`` elsewhere still certifies. Every sign in the certification
    class does that, anywhere in the raw token: ``Cl−,``, ``SO₄−``,
    ``SO_{4}−``, and ``Fe-rich`` refuse the neutral label on prose, an
    HTML cell, CSV, and TSV. ``Cl`` certifies ``Cl``. ``-6.98``
    certifies ``-6.98``. A charge sign that is not a superscript types
    only the matching element symbols, lowercase letters included.
    ``SO₄−`` does not type ``SiO2``, ``F−`` does not type ``Fe``, and
    ``MnO−`` does not type ``MgO``: each is ``cited_token_absent``.
    An empty ``<sup></sup>`` is still a superscript. A superscripted
    token or cell certifies no formula label. The decision is the raw
    text, before spans are stripped. ``SiO<sup></sup>2``,
    ``<sup>SiO2</sup>``, ``SiO2ⁿ``, ``SiO2ᵃ``, and ``Fe^{x}`` are
    ``charged_species_unsupported`` for every formula label on that
    token or cell, including an unrelated one. A superscript in another
    token of the same cited span does not type that miss. ``Fe<sup>2</sup>`` is
    ``charged_species_unsupported`` for ``Fe``, ``Fe2``, and ``SiO2``,
    not ``superscript_in_cell``.
    """
    assert _formula_pair_text("H2", "O2", "dollar", "together") == "$H_{2} O_{2}$"
    assert (
        _formula_pair_text("SiO2", "100", "dollar", "together") == "$SiO_{2} 100$"
    )
    # The emitter still strips every space in one species cell.
    assert draft_printed_formula("$H_{2} O_{2}$") == "H2O2"
    assert (
        draft_printed_formula(r"${\mathrm{{Al}}}_{2}{\mathrm{O}}_{3}$") == "Al2O3"
    )
    assert draft_printed_formula("$O^{2-}$") == "O2-"
    failures: list[str] = []
    for kind in _FORMULA_TOKEN_WRAPPERS:
        for left, right in _FORMULA_TOKEN_PAIRS:
            for layout in ("apart", "together"):
                source = _formula_pair_text(left, right, kind, layout)
                folded = vle._normalize_formula_label(source)
                where = f"{kind} {layout} {source!r}"
                if folded.split() != [left, right]:
                    failures.append(f"tokens {where}: {folded!r}")
                    continue
                for token in (left, right):
                    key, pin = _formula_citation(token)
                    doc = _html_source_document(
                        tmp_path, pin, source + "\n", key=key
                    )
                    errors = vle.certify_extract_source_fidelity(
                        doc,
                        label=f"keep-{kind}-{layout}-{token}",
                        artifact_root=tmp_path,
                    )
                    if errors:
                        failures.append(
                            f"accept {key} {pin!r} {where}: {errors}"
                        )
                    if re.fullmatch(r"\d+(?:\.\d+)?", token):
                        continue
                    for count in re.findall(r"\d+", token):
                        for pin in (int(count), count):
                            doc = _html_source_document(
                                tmp_path, pin, source + "\n", key="alpha"
                            )
                            errors = vle.certify_extract_source_fidelity(
                                doc,
                                label=f"count-{kind}-{layout}-{count}",
                                artifact_root=tmp_path,
                            )
                            joined = "\n".join(errors)
                            if not errors or "source_blind_pin" not in joined:
                                failures.append(
                                    f"count {pin!r} {where}: {errors}"
                                )
                refused = [left + right]
                if (left, right) == ("Fe", "6.98"):
                    refused.append("Fe6")
                for glued in refused:
                    doc = _html_source_document(
                        tmp_path, glued, source + "\n", key="formula"
                    )
                    errors = vle.certify_extract_source_fidelity(
                        doc,
                        label=f"glue-{kind}-{layout}-{glued}",
                        artifact_root=tmp_path,
                    )
                    if not errors or "source_blind_pin" not in "\n".join(errors):
                        failures.append(f"refuse {glued!r} {where}: {errors}")
                    if vle._formula_cell_matches(glued, source):
                        failures.append(f"cell glued {glued!r} {where}")
    for gap in _FORMULA_GAPS:
        for kind in _FORMULA_TOKEN_WRAPPERS:
            for left, right in _FORMULA_TOKEN_PAIRS:
                for layout in ("apart", "together"):
                    source = _formula_pair_text(left, right, kind, layout, gap)
                    folded = vle._normalize_formula_label(source)
                    where = f"gap {gap!r} {kind} {layout} {source!r}"
                    if folded.split() != [left, right]:
                        failures.append(f"gap tokens {where}: {folded!r}")
                        continue
                    refused = [left + right]
                    if (left, right) == ("Fe", "6.98"):
                        refused.append("Fe6")
                    for glued in refused:
                        if vle._formula_label_in_text(glued, source):
                            failures.append(f"gap join {glued!r} {where}")
    for source, plain, number in _SUPERSCRIPT_TOKENS:
        folded = vle._normalize_formula_label(source)
        if "^" not in folded or plain in folded.split():
            failures.append(f"superscript fold {source!r}: {folded!r}")
        neighbour = f"H2 {source}"
        for key, pin, accepts in (
            ("formula", plain, False),
            ("alpha", number, False),
            ("formula", "H2", True),
        ):
            text = source if pin != "H2" else neighbour
            doc = _html_source_document(tmp_path, pin, text + "\n", key=key)
            errors = vle.certify_extract_source_fidelity(
                doc, label=f"sup-{plain}-{pin!r}", artifact_root=tmp_path
            )
            if accepts and errors:
                failures.append(f"superscript accept {pin!r} ~ {text!r}: {errors}")
            if not accepts and (
                not errors or "source_blind_pin" not in "\n".join(errors)
            ):
                failures.append(f"superscript refuse {pin!r} ~ {text!r}: {errors}")
        if vle._formula_cell_matches(plain, source):
            failures.append(f"superscript cell {plain!r} ~ {source!r}")
    assert vle._formula_label_in_text("SO4", "Fe₂(SO₄)₃") is False
    assert vle._formula_label_in_text("Fe2(SO4)3", "Fe₂(SO₄)₃") is True
    assert vle._formula_label_in_text("SiO2", "CaO\u00b7SiO2") is False
    assert vle._formula_label_in_text("CaO\u00b7SiO2", "CaO\u00b7SiO2") is True
    assert vle._formula_label_in_text("SO4", "phase Fe₂(SO₄)₃, next") is False
    assert vle._formula_label_in_text(
        "Fe2(SO4)3", "phase Fe₂(SO₄)₃, next"
    ) is True
    for kind in _FORMULA_TOKEN_WRAPPERS:
        for whole, parts in _FORMULA_COMPOUNDS:
            source = _formula_wrap_body(_formula_count_body(whole, kind), kind)
            folded = vle._normalize_formula_label(source)
            where = f"compound {kind} {source!r}"
            if folded != whole:
                failures.append(f"compound fold {where}: {folded!r}")
                continue
            doc = _html_source_document(
                tmp_path, whole, source + "\n", key="formula"
            )
            errors = vle.certify_extract_source_fidelity(
                doc, label=f"compound-{kind}-{whole}", artifact_root=tmp_path
            )
            if errors:
                failures.append(f"compound accept {whole!r} {where}: {errors}")
            for part in parts:
                doc = _html_source_document(
                    tmp_path, part, source + "\n", key="formula"
                )
                errors = vle.certify_extract_source_fidelity(
                    doc,
                    label=f"compound-part-{kind}-{part}",
                    artifact_root=tmp_path,
                )
                joined = "\n".join(errors)
                if not errors or "source_blind_pin" not in joined:
                    failures.append(f"compound refuse {part!r} {where}: {errors}")
    assert vle._formula_label_in_text("Fe", r"$\mathrm{Fe}^{2+}$") is False
    assert vle._formula_label_in_text("Fe2", r"$\mathrm{Fe}^{2+}$") is False
    assert vle._formula_label_in_text("Fe^{2+}", r"$\mathrm{Fe}^{2+}$") is False
    assert vle._formula_label_in_text("Fe", r"Fe $\mathrm{Fe}^{2+}$") is True
    assert vle._formula_label_in_text("Fe^{2+}", "$Fe^{2+}$") is False
    assert vle._html_cell_is_charged_species("Fe2+", ((2, 4),)) is True
    assert vle._html_cell_is_charged_species("103", ((2, 3),)) is False
    assert vle._html_cell_is_charged_species("1.5x103", ((6, 7),)) is False
    assert (
        vle._html_cell_is_charged_species("SiO2", (), has_superscript=True) is True
    )
    assert vle._html_cell_is_charged_species("10", (), has_superscript=True) is False
    empty_sup = parse_table_html(
        "<table><tr><td>SiO<sup></sup>2</td></tr></table>"
    )[0][0]
    assert empty_sup.text == "SiO2"
    assert empty_sup.superscript_spans == ()
    assert empty_sup.has_superscript is True
    powered_fe = parse_table_html(
        "<table><tr><td>Fe<sup>2</sup></td></tr></table>"
    )[0][0]
    assert powered_fe.text == "Fe2"
    assert powered_fe.superscript_spans == ((2, 3),)
    assert powered_fe.has_superscript is True
    fe_leaf = vle._PinnedLeaf("Fe", True)
    fe2_leaf = vle._PinnedLeaf("Fe2", True)
    sio_leaf = vle._PinnedLeaf("SiO2", True)
    assert (
        vle._charged_formula_miss(
            [fe_leaf], "Fe2", ((2, 3),), has_superscript=True
        )
        is True
    )
    assert (
        vle._charged_formula_miss(
            [fe2_leaf], "Fe2", ((2, 3),), has_superscript=True
        )
        is True
    )
    assert (
        vle._charged_formula_miss(
            [sio_leaf], "Fe2", ((2, 3),), has_superscript=True
        )
        is True
    )
    assert (
        vle._charged_formula_miss([sio_leaf], "SiO2", (), has_superscript=True)
        is True
    )
    assert (
        vle._charged_formula_miss([fe_leaf], "SiO2", (), has_superscript=True)
        is True
    )
    # The flattened cell without superscript metadata is not that refusal.
    assert vle._charged_formula_miss([fe_leaf], "Fe2") is False
    for kind, source in _CHARGED_SPECIES_SOURCES:
        for key in ("formula", "species"):
            for label in _CHARGED_SPECIES_LABELS:
                doc = _html_source_document(
                    tmp_path, label, source + "\n", key=key
                )
                errors = vle.certify_extract_source_fidelity(
                    doc,
                    label=f"charged-{key}-{kind}-{label}",
                    artifact_root=tmp_path,
                )
                joined = "\n".join(errors)
                if (
                    "charged_species_unsupported" not in joined
                    or "source_blind_pin" not in joined
                ):
                    failures.append(
                        f"charged refuse {key} {label!r} {kind} {source!r}: {errors}"
                    )
        neighbour = f"Fe {source}\n"
        doc = _html_source_document(
            tmp_path, "Fe", neighbour, key="formula"
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"charged-neutral-{kind}", artifact_root=tmp_path
        )
        if errors:
            failures.append(f"neutral Fe {kind} {source!r}: {errors}")
        for label in ("Fe2", "Fe^{2+}"):
            doc = _html_source_document(
                tmp_path, label, neighbour, key="formula"
            )
            errors = vle.certify_extract_source_fidelity(
                doc,
                label=f"charged-neighbour-{kind}-{label}",
                artifact_root=tmp_path,
            )
            joined = "\n".join(errors)
            if "charged_species_unsupported" not in joined:
                failures.append(
                    f"charged neighbour {label!r} {kind}: {errors}"
                )
    cell = "<table><tr><td>Fe<sup>2+</sup></td></tr></table>\n"
    for key in ("formula", "species"):
        for label in _CHARGED_SPECIES_LABELS:
            doc = _html_source_document(
                tmp_path,
                label,
                cell,
                key=key,
                locator_extra={"table_row": 1, "table_column": 1},
            )
            errors = vle.certify_extract_source_fidelity(
                doc, label=f"charged-cell-{key}-{label}", artifact_root=tmp_path
            )
            joined = "\n".join(errors)
            if (
                "charged_species_unsupported" not in joined
                or "superscript_in_cell" in joined
            ):
                failures.append(f"charged cell {key} {label!r}: {errors}")
    for kind, source in _CHARGED_SPECIES_SOURCES:
        for key in ("formula", "species"):
            for label in _CHARGED_SPECIES_LABELS:
                doc = _html_source_document(
                    tmp_path,
                    label,
                    source + "\n",
                    key=key,
                    relative="tables/charged.csv",
                )
                errors = vle.certify_extract_source_fidelity(
                    doc,
                    label=f"charged-csv-{key}-{kind}-{label}",
                    artifact_root=tmp_path,
                )
                joined = "\n".join(errors)
                if (
                    "charged_species_unsupported" not in joined
                    or "source_blind_pin" not in joined
                ):
                    failures.append(
                        f"charged csv {key} {label!r} {kind} {source!r}: {errors}"
                    )
        neighbour = f"Fe,{source}\n"
        doc = _html_source_document(
            tmp_path,
            "Fe",
            neighbour,
            key="formula",
            relative="tables/charged.csv",
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"charged-csv-neutral-{kind}", artifact_root=tmp_path
        )
        if errors:
            failures.append(f"csv neutral Fe {kind} {source!r}: {errors}")
        for label in ("Fe2", "Fe^{2+}"):
            doc = _html_source_document(
                tmp_path,
                label,
                neighbour,
                key="formula",
                relative="tables/charged.csv",
            )
            errors = vle.certify_extract_source_fidelity(
                doc,
                label=f"charged-csv-neighbour-{kind}-{label}",
                artifact_root=tmp_path,
            )
            joined = "\n".join(errors)
            if "charged_species_unsupported" not in joined:
                failures.append(
                    f"charged csv neighbour {label!r} {kind}: {errors}"
                )
    assert vle._UNICODE_MINUS_SIGNS is UNICODE_MINUS_SIGNS
    assert vle._UNICODE_PLUS_SIGNS is UNICODE_PLUS_SIGNS
    assert "FORMULA_CHARGE_SIGNS" not in inspect.getsource(vle)
    assert not hasattr(vle, "_TRAILING_FORMULA_CHARGE_RE")
    charge_signs = "+-" + UNICODE_MINUS_SIGNS + UNICODE_PLUS_SIGNS
    for sign in charge_signs:
        if not vle._raw_token_is_charged_species(f"Cl{sign}"):
            failures.append(f"charge sign {sign!r} does not charge Cl")
        if vle._formula_label_in_text("Cl", f"Cl{sign}"):
            failures.append(f"charge sign {sign!r} certifies Cl")
    assert vle._raw_token_is_charged_species("Cl") is False
    assert vle._raw_token_is_charged_species("-6.98") is False
    assert vle._raw_token_is_charged_species("1.2E-3") is False
    assert vle._raw_token_is_charged_species("0.24E+2.") is False
    assert vle._raw_token_is_charged_species("1.2E\u22123") is False
    assert vle._formula_label_in_text("Cl", "Cl\u2212,") is False
    assert vle._formula_label_in_text("SO4", "SO\u2084\u2212") is False
    assert vle._formula_label_in_text("SO4", "SO_{4}\u2212") is False
    assert vle._formula_label_in_text("Fe", "Fe-rich") is False
    assert vle._formula_label_in_text("Fe", "Fe-Ti") is False
    assert vle._formula_label_in_text("Cl", "Cl") is True
    assert vle._formula_label_in_text("Fe", "Fe Fe-rich") is True
    assert vle._leaf_in_text(-6.98, "-6.98") is True
    charge_sources = [("Cl", f"Cl{sign}") for sign in charge_signs]
    charge_sources.extend(_UNICODE_CHARGE_SOURCES)
    charge_sources.extend(
        (
            ("Cl", "Cl\u2212,"),
            ("SO4", "SO\u2084\u2212"),
            ("SO4", "SO_{4}\u2212"),
            ("Fe", "Fe-rich"),
        )
    )
    for neutral, source in charge_sources:
        # A comma stays inside the CSV cell. ``Cl−,`` is one cell.
        csv_cell = source
        if any(ch in source for ch in ",\"\n"):
            csv_cell = '"' + source.replace('"', '""') + '"'
        surfaces = (
            ("prose", source + "\n", "text/unicode-charge.md", None),
            (
                "html",
                f"<table><tr><td>{source}</td></tr></table>\n",
                "text/unicode-charge.html",
                {"table_row": 1, "table_column": 1},
            ),
            ("csv", csv_cell + "\n", "tables/unicode-charge.csv", None),
            ("tsv", source + "\n", "tables/unicode-charge.tsv", None),
        )
        for kind, text, relative, locator_extra in surfaces:
            for key in ("formula", "species"):
                doc = _html_source_document(
                    tmp_path,
                    neutral,
                    text,
                    key=key,
                    relative=relative,
                    locator_extra=locator_extra,
                )
                errors = vle.certify_extract_source_fidelity(
                    doc,
                    label=f"unicode-charge-{kind}-{key}-{neutral}",
                    artifact_root=tmp_path,
                )
                joined = "\n".join(errors)
                if "charged_species_unsupported" not in joined:
                    failures.append(
                        f"unicode charge {kind} {key} {neutral!r} ~ {source!r}: {errors}"
                    )
                if kind == "html" and "superscript_in_cell" in joined:
                    failures.append(
                        f"unicode charge html power {neutral!r} ~ {source!r}: {errors}"
                    )
                if kind != "html" and "source_blind_pin" not in joined:
                    failures.append(
                        f"unicode charge {kind} blind {neutral!r}: {errors}"
                    )
    neutral_surfaces = (
        ("prose", "Cl\n", "text/neutral-cl.md", None),
        (
            "html",
            "<table><tr><td>Cl</td></tr></table>\n",
            "text/neutral-cl.html",
            {"table_row": 1, "table_column": 1},
        ),
        ("csv", "Cl\n", "tables/neutral-cl.csv", None),
        ("tsv", "Cl\n", "tables/neutral-cl.tsv", None),
    )
    for kind, text, relative, locator_extra in neutral_surfaces:
        for key in ("formula", "species"):
            doc = _html_source_document(
                tmp_path,
                "Cl",
                text,
                key=key,
                relative=relative,
                locator_extra=locator_extra,
            )
            errors = vle.certify_extract_source_fidelity(
                doc, label=f"neutral-cl-{kind}-{key}", artifact_root=tmp_path
            )
            if errors:
                failures.append(f"neutral Cl {kind} {key}: {errors}")
    number_surfaces = (
        ("prose", "-6.98\n", "text/signed-number.md", None),
        (
            "html",
            "<table><tr><td>-6.98</td></tr></table>\n",
            "text/signed-number.html",
            {"table_row": 1, "table_column": 1},
        ),
        ("csv", "-6.98\n", "tables/signed-number.csv", None),
        ("tsv", "-6.98\n", "tables/signed-number.tsv", None),
    )
    for kind, text, relative, locator_extra in number_surfaces:
        doc = _html_source_document(
            tmp_path,
            -6.98,
            text,
            relative=relative,
            locator_extra=locator_extra,
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"signed-number-{kind}", artifact_root=tmp_path
        )
        if errors:
            failures.append(f"number -6.98 {kind}: {errors}")
    neighbour = _html_source_document(
        tmp_path, "Fe", "Fe Fe-rich\n", key="formula"
    )
    errors = vle.certify_extract_source_fidelity(
        neighbour, label="fe-rich-neighbour", artifact_root=tmp_path
    )
    if errors:
        failures.append(f"neutral Fe beside Fe-rich: {errors}")
    unrelated = _html_source_document(
        tmp_path, "SiO2", "Fe-rich measured\n", key="formula"
    )
    errors = vle.certify_extract_source_fidelity(
        unrelated, label="fe-rich-unrelated", artifact_root=tmp_path
    )
    joined = "\n".join(errors)
    if (
        "source_blind_pin" not in joined
        or "charged_species_unsupported" in joined
    ):
        failures.append(f"unrelated SiO2 beside Fe-rich: {errors}")
    assert vle._formula_element_symbols("SiO2") == ("Si", "O")
    assert vle._formula_element_symbols("SO\u2084\u2212") == ("S", "O")
    assert vle._formula_element_symbols("Fe") == ("Fe",)
    assert vle._formula_element_symbols("F\u2212") == ("F",)
    assert vle._formula_element_symbols("MgO") == ("Mg", "O")
    assert vle._formula_element_symbols("MnO\u2212") == ("Mn", "O")
    assert vle._formula_element_symbols("SO4") == ("S", "O")
    assert vle._formula_element_symbols("Fe-rich") == ("Fe",)
    assert vle._formula_element_symbols("Fe2") == ("Fe",)
    assert vle._formula_element_symbols("Fe^{2+}") == ("Fe",)
    assert vle._charged_token_carries_label("SO\u2084\u2212", "SiO2") is False
    assert vle._charged_token_carries_label("F\u2212", "Fe") is False
    assert vle._charged_token_carries_label("MnO\u2212", "MgO") is False
    assert vle._charged_token_carries_label("SO\u2084\u2212", "SO4") is True
    assert vle._charged_token_carries_label("Fe-rich", "Fe") is True
    assert vle._charged_token_carries_label("Cl\u2212,", "Cl") is True
    assert not hasattr(vle, "_uppercase_element_letters")
    # A shared uppercase skeleton is not the charged reason.
    skeleton_misses = (
        ("SiO2", "SO\u2084\u2212"),
        ("Fe", "F\u2212"),
        ("MgO", "MnO\u2212"),
    )
    for label, source in skeleton_misses:
        csv_cell = source
        surfaces = (
            ("prose", source + "\n", "text/skeleton-miss.md", None),
            (
                "html",
                f"<table><tr><td>{source}</td></tr></table>\n",
                "text/skeleton-miss.html",
                {"table_row": 1, "table_column": 1},
            ),
            ("csv", csv_cell + "\n", "tables/skeleton-miss.csv", None),
            ("tsv", source + "\n", "tables/skeleton-miss.tsv", None),
        )
        for kind, text, relative, locator_extra in surfaces:
            for key in ("formula", "species"):
                doc = _html_source_document(
                    tmp_path,
                    label,
                    text,
                    key=key,
                    relative=relative,
                    locator_extra=locator_extra,
                )
                warnings = vle.fidelity_source_warnings(
                    doc, label=f"skeleton-{kind}-{key}", artifact_root=tmp_path
                )
                blind = [
                    warning
                    for warning in warnings
                    if warning.kind == "source_blind_pin"
                ]
                codes = (
                    set().union(*(warning.reason_codes_by_pin[0] for warning in blind))
                    if blind and blind[0].reason_codes_by_pin
                    else set()
                )
                if codes != {"cited_token_absent"}:
                    failures.append(
                        f"skeleton {kind} {key} {label!r} ~ {source!r}: {codes}"
                    )
                errors = vle.certify_extract_source_fidelity(
                    doc,
                    label=f"skeleton-cert-{kind}-{key}",
                    artifact_root=tmp_path,
                )
                joined = "\n".join(errors)
                if (
                    "source_blind_pin" not in joined
                    or "charged_species_unsupported" in joined
                ):
                    failures.append(
                        f"skeleton certify {kind} {key} {label!r}: {errors}"
                    )
    # A superscripted cell certifies no formula label. An unrelated label
    # on that cell is charged, not cited. A charge sign without a
    # superscript still uses the symbol comparison above.
    html_sup_pins = (
        (
            "<table><tr><td>SiO<sup></sup>2</td></tr></table>\n",
            "SiO2",
            "charged_species_unsupported",
        ),
        (
            "<table><tr><td>SiO<sup></sup>2</td></tr></table>\n",
            "Fe",
            "charged_species_unsupported",
        ),
        (
            "<table><tr><td>Fe<sup>2</sup></td></tr></table>\n",
            "Fe",
            "charged_species_unsupported",
        ),
        (
            "<table><tr><td>Fe<sup>2</sup></td></tr></table>\n",
            "Fe2",
            "charged_species_unsupported",
        ),
        (
            "<table><tr><td>Fe<sup>2</sup></td></tr></table>\n",
            "SiO2",
            "charged_species_unsupported",
        ),
    )
    for source, label, expected in html_sup_pins:
        for key in ("formula", "species"):
            doc = _html_source_document(
                tmp_path,
                label,
                source,
                key=key,
                relative="text/empty-sup.html",
                locator_extra={"table_row": 1, "table_column": 1},
            )
            warnings = vle.fidelity_source_warnings(
                doc, label=f"sup-meta-{key}-{label}", artifact_root=tmp_path
            )
            blind = [
                warning
                for warning in warnings
                if warning.kind == "source_blind_pin"
            ]
            codes = (
                set().union(*(warning.reason_codes_by_pin[0] for warning in blind))
                if blind and blind[0].reason_codes_by_pin
                else set()
            )
            if codes != {expected}:
                failures.append(
                    f"sup meta {key} {label!r} ~ {source!r}: {codes} != {expected}"
                )
            errors = vle.certify_extract_source_fidelity(
                doc,
                label=f"sup-meta-cert-{key}-{label}",
                artifact_root=tmp_path,
            )
            joined = "\n".join(errors)
            if "source_blind_pin" not in joined or "superscript_in_cell" in joined:
                failures.append(f"sup meta certify {key} {label!r}: {errors}")
            if (
                expected == "charged_species_unsupported"
                and "charged_species_unsupported" not in joined
            ):
                failures.append(f"sup meta charged {key} {label!r}: {errors}")
            if (
                expected == "cited_token_absent"
                and "charged_species_unsupported" in joined
            ):
                failures.append(f"sup meta cited {key} {label!r}: {errors}")
    assert failures == []


def test_superscripted_token_or_cell_certifies_no_formula(tmp_path: Path):
    """A superscript on the raw token or cell certifies no formula.

    ``<sup>SiO2</sup>``, ``SiO2ⁿ``, ``SiO2ᵃ``, and ``Fe^{x}`` refuse.
    Plain ``SiO2`` still certifies. Every code point whose Unicode name
    contains SUPERSCRIPT, appended to ``SiO2``, refuses. That walk is
    ``unicodedata.name``, not ``is_superscripted``. A numeric power stays
    on the power path: ``10<sup>3</sup>`` certifies 1000.
    """
    letter = parse_table_html(
        "<table><tr><td><sup>SiO2</sup></td></tr></table>"
    )[0][0]
    assert letter.text == "SiO2"
    assert letter.raw_text == "<sup>SiO2</sup>"
    assert letter.has_superscript is True
    assert is_superscripted(letter.raw_text) is True
    assert is_superscripted(letter.text) is False
    assert is_superscripted("SiO2") is False
    assert is_superscripted("SiO₂") is False
    assert vle._formula_cell_matches("SiO2", "SiO2") is True
    assert vle._formula_cell_matches("SiO2", "SiO2ⁿ") is False
    assert vle._formula_cell_matches("SiO2", "SiO2ᵃ") is False
    assert vle._formula_cell_matches("Fe", "Fe^{x}") is False
    assert vle._formula_label_in_text("SiO2", "SiO2ⁿ") is False
    assert vle._formula_label_in_text("SiO2", "SiO2") is True
    assert vle._formula_label_in_text("SiO2", "SiO₂") is True

    failures: list[str] = []
    html_address = {"table_row": 1, "table_column": 1}

    def certify(label, source, relative, locator_extra, key):
        doc = _html_source_document(
            tmp_path,
            label,
            source,
            key=key,
            relative=relative,
            locator_extra=locator_extra,
        )
        return vle.certify_extract_source_fidelity(
            doc, label=f"{key}-{label}", artifact_root=tmp_path
        )

    def expect_charged(kind, label, source, relative, locator_extra):
        for key in ("formula", "species"):
            errors = certify(label, source, relative, locator_extra, key)
            joined = "\n".join(errors)
            if (
                "charged_species_unsupported" not in joined
                or "source_blind_pin" not in joined
                or "superscript_in_cell" in joined
            ):
                failures.append(f"{kind} {key} {label!r}: {errors}")

    def expect_accept(kind, label, source, relative, locator_extra, key):
        errors = certify(label, source, relative, locator_extra, key)
        if errors:
            failures.append(f"accept {kind} {key} {label!r}: {errors}")

    def surfaces(body: str, stem: str):
        return (
            ("prose", body + "\n", f"text/{stem}.md", None),
            (
                "html",
                f"<table><tr><td>{body}</td></tr></table>\n",
                f"text/{stem}.html",
                html_address,
            ),
            ("csv", body + "\n", f"tables/{stem}.csv", None),
            ("tsv", body + "\n", f"tables/{stem}.tsv", None),
        )

    for kind, source, relative, locator_extra in surfaces(
        "<sup>SiO2</sup>", "letter-sup"
    ):
        expect_charged(kind, "SiO2", source, relative, locator_extra)
    expect_charged(
        "letter-sup-unrelated",
        "Fe",
        "<table><tr><td><sup>SiO2</sup></td></tr></table>\n",
        "text/letter-sup-fe.html",
        html_address,
    )
    for body, label, stem in (
        ("SiO2ⁿ", "SiO2", "sio2-n"),
        ("SiO2ᵃ", "SiO2", "sio2-mod"),
        ("Fe^{x}", "Fe", "fe-caret"),
    ):
        for kind, source, relative, locator_extra in surfaces(body, stem):
            expect_charged(kind, label, source, relative, locator_extra)
    for kind, source, relative, locator_extra in surfaces("SiO2", "plain-sio2"):
        for key in ("formula", "species"):
            expect_accept(kind, "SiO2", source, relative, locator_extra, key)
    expect_accept(
        "neighbour",
        "Fe",
        "Fe SiO2ⁿ\n",
        "text/neighbour-fe.md",
        None,
        "formula",
    )
    expect_accept(
        "power",
        1000,
        "<table><tr><td>10<sup>3</sup></td></tr></table>\n",
        "text/power-1000.html",
        html_address,
        "alpha",
    )
    empty_power = certify(
        10,
        "<table><tr><td>10<sup></sup></td></tr></table>\n",
        "text/power-empty.html",
        html_address,
        "alpha",
    )
    empty_joined = "\n".join(empty_power)
    if (
        "superscript_in_cell" not in empty_joined
        or "source_blind_pin" not in empty_joined
        or "charged_species_unsupported" in empty_joined
    ):
        failures.append(f"empty power: {empty_power}")

    characters: list[tuple[str, str]] = []
    for code in range(sys.maxunicode + 1):
        character = chr(code)
        try:
            name = unicodedata.name(character)
        except ValueError:
            continue
        if "SUPERSCRIPT" in name:
            characters.append((character, name))
    assert any(character == "ⁿ" for character, _name in characters)
    for character, name in characters:
        source = "SiO2" + character
        assert is_superscripted(source) is True
        errors = certify(
            "SiO2",
            source + "\n",
            "text/superscript-family.md",
            None,
            "formula",
        )
        joined = "\n".join(errors)
        if (
            "charged_species_unsupported" not in joined
            or "source_blind_pin" not in joined
        ):
            failures.append(f"family {name}: {errors}")
    assert failures == []


def test_decimal_stoichiometry_is_part_of_the_formula_run(tmp_path: Path):
    """A decimal count stays inside one formula run.

    ``SiO2.5`` and ``SiO_{2.5}`` are the token ``SiO2.5`` and do not
    certify ``SiO2``. ``FeO1.5`` does not certify ``FeO``. A period
    that is not followed by a digit is still a boundary, so ``SiO2.``
    at the end of a sentence certifies ``SiO2``.
    """
    assert vle._formula_label_in_text("SiO2", "SiO2.5") is False
    assert vle._formula_label_in_text("SiO2", "SiO_{2.5}") is False
    assert vle._formula_label_in_text("SiO2.5", "SiO2.5") is True
    assert vle._formula_label_in_text("SiO2.5", "SiO_{2.5}") is True
    assert vle._formula_label_in_text("FeO", "FeO1.5") is False
    assert vle._formula_label_in_text("SiO2", "The oxide is SiO2.") is True
    assert vle._formula_label_in_text("SiO2", "SiO2. Next") is True
    assert vle._formula_label_in_text("Fe2O3", "6.98 Fe_{2}O_{3}") is True
    failures: list[str] = []
    refusals = (
        ("SiO2.5\n", "SiO2", "text/sio2-decimal.md"),
        ("SiO_{2.5}\n", "SiO2", "text/sio2-latex-decimal.md"),
        ("FeO1.5\n", "FeO", "text/feo-decimal.md"),
    )
    for source, label, relative in refusals:
        for key in ("formula", "species"):
            doc = _html_source_document(
                tmp_path, label, source, key=key, relative=relative
            )
            warnings = vle.fidelity_source_warnings(
                doc, label=f"decimal-{key}-{label}", artifact_root=tmp_path
            )
            blind = [
                warning
                for warning in warnings
                if warning.kind == "source_blind_pin"
            ]
            codes = (
                set().union(*(warning.reason_codes_by_pin[0] for warning in blind))
                if blind and blind[0].reason_codes_by_pin
                else set()
            )
            if codes != {"cited_token_absent"}:
                failures.append(f"refuse {key} {label!r} ~ {source!r}: {codes}")
            errors = vle.certify_extract_source_fidelity(
                doc, label=f"decimal-cert-{key}-{label}", artifact_root=tmp_path
            )
            joined = "\n".join(errors)
            if (
                "source_blind_pin" not in joined
                or "charged_species_unsupported" in joined
            ):
                failures.append(f"certify {key} {label!r}: {errors}")
    for key in ("formula", "species"):
        doc = _html_source_document(
            tmp_path,
            "SiO2",
            "The oxide is SiO2.\n",
            key=key,
            relative="text/sio2-sentence.md",
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"sentence-{key}", artifact_root=tmp_path
        )
        if errors:
            failures.append(f"sentence {key}: {errors}")
    assert failures == []


def test_leading_decimal_count_is_part_of_the_formula_run(tmp_path: Path):
    """A fractional count with no leading digit stays in the formula run.

    ``FeO.5``, ``FeO_{.5}``, and ``FeO_{0.5}`` do not certify ``FeO``.
    ``_{.5}`` folds to ``.5`` and certifies ``FeO.5``. ``_{0.5}`` folds
    to ``FeO0.5``. A period that is not followed by a digit is still a
    boundary, so ``FeO.`` at the end of a sentence certifies ``FeO``.
    An ordinary underscore is not a subscript count.
    """
    assert vle._normalize_formula_label("FeO_{.5}") == "FeO.5"
    assert vle._normalize_formula_label("FeO_.5") == "FeO.5"
    assert vle._normalize_formula_label("FeO_{0.5}") == "FeO0.5"
    assert vle._normalize_formula_label("FeO_{2.5}") == "FeO2.5"
    assert vle._normalize_formula_label("FeO_bar") == "FeO_bar"
    assert vle._formula_label_in_text("FeO", "FeO.5") is False
    assert vle._formula_label_in_text("FeO", "FeO_{.5}") is False
    assert vle._formula_label_in_text("FeO", "FeO_{0.5}") is False
    assert vle._formula_label_in_text("FeO.5", "FeO.5") is True
    assert vle._formula_label_in_text("FeO.5", "FeO_{.5}") is True
    assert vle._formula_label_in_text("FeO0.5", "FeO_{0.5}") is True
    assert vle._formula_label_in_text("FeO", "(FeO).5") is False
    assert vle._formula_label_in_text("(FeO).5", "(FeO).5") is True
    assert vle._formula_label_in_text("FeO", "FeO.") is True
    assert vle._formula_label_in_text("FeO", "The oxide is FeO.") is True
    assert vle._formula_label_in_text("FeO", "FeO. Next") is True
    failures: list[str] = []
    refusals = (
        ("FeO.5\n", "FeO", "text/feo-leading-decimal.md"),
        ("FeO_{.5}\n", "FeO", "text/feo-latex-leading.md"),
        ("FeO_{0.5}\n", "FeO", "text/feo-latex-zero-decimal.md"),
    )
    for source, label, relative in refusals:
        for key in ("formula", "species"):
            doc = _html_source_document(
                tmp_path, label, source, key=key, relative=relative
            )
            warnings = vle.fidelity_source_warnings(
                doc, label=f"leading-{key}-{relative}", artifact_root=tmp_path
            )
            blind = [
                warning
                for warning in warnings
                if warning.kind == "source_blind_pin"
            ]
            codes = (
                set().union(*(warning.reason_codes_by_pin[0] for warning in blind))
                if blind and blind[0].reason_codes_by_pin
                else set()
            )
            if codes != {"cited_token_absent"}:
                failures.append(f"refuse {key} {source!r}: {codes}")
            errors = vle.certify_extract_source_fidelity(
                doc, label=f"leading-cert-{key}-{relative}", artifact_root=tmp_path
            )
            joined = "\n".join(errors)
            if (
                "source_blind_pin" not in joined
                or "charged_species_unsupported" in joined
            ):
                failures.append(f"certify {key} {source!r}: {errors}")
    for key in ("formula", "species"):
        doc = _html_source_document(
            tmp_path,
            "FeO",
            "The oxide is FeO.\n",
            key=key,
            relative="text/feo-sentence.md",
        )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"feo-sentence-{key}", artifact_root=tmp_path
        )
        if errors:
            failures.append(f"sentence {key}: {errors}")
    assert failures == []


def test_superscript_span_does_not_type_an_unrelated_formula(tmp_path: Path):
    """A superscript types its own token or cell, not the cited span.

    ``oxide SiO2ⁿ end`` refuses ``SiO2`` as charged and refuses
    ``Al2O3`` as cited. The lone token ``SiO2ⁿ`` refuses ``Fe``.
    """
    sio = vle._PinnedLeaf("SiO2", True)
    fe = vle._PinnedLeaf("Fe", True)
    al = vle._PinnedLeaf("Al2O3", True)
    assert vle._charged_formula_miss([sio], "oxide SiO2ⁿ end") is True
    assert vle._charged_formula_miss([al], "oxide SiO2ⁿ end") is False
    assert vle._charged_formula_miss([fe], "SiO2ⁿ") is True
    assert vle._charged_formula_miss([sio], "SO\u2084\u2212") is False
    assert (
        vle._charged_formula_miss([fe], "SiO2", (), has_superscript=True) is True
    )
    failures: list[str] = []
    cases = (
        ("oxide SiO2ⁿ end\n", "SiO2", "charged_species_unsupported"),
        ("oxide SiO2ⁿ end\n", "Al2O3", "cited_token_absent"),
        ("SiO2ⁿ\n", "Fe", "charged_species_unsupported"),
    )
    for source, label, expected in cases:
        doc = _html_source_document(
            tmp_path,
            label,
            source,
            key="formula",
            relative="text/span-superscript.md",
        )
        warnings = vle.fidelity_source_warnings(
            doc, label=f"span-{label}", artifact_root=tmp_path
        )
        blind = [
            warning for warning in warnings if warning.kind == "source_blind_pin"
        ]
        codes = (
            set().union(*(warning.reason_codes_by_pin[0] for warning in blind))
            if blind and blind[0].reason_codes_by_pin
            else set()
        )
        if codes != {expected}:
            failures.append(f"{label!r} ~ {source!r}: {codes} != {expected}")
    assert failures == []


def test_csv_tsv_cell_superscript_is_classified_whole(tmp_path: Path):
    """A CSV or TSV cell is one unit, the same classifier as an HTML cell.

    ``SiO2 ⁿ`` refuses ``SiO2`` as charged, not cited. The same cell
    refuses ``Al2O3`` as charged. A second cell does not: ``Fe`` beside
    ``SiO2 ⁿ`` refuses ``Al2O3`` as cited and ``SiO2`` as charged. A
    space in prose still splits tokens. ``SO₄−`` does not type ``SiO2``.
    """
    sio = vle._PinnedLeaf("SiO2", True)
    al = vle._PinnedLeaf("Al2O3", True)
    cell = "SiO2 ⁿ"
    assert vle._charged_formula_miss([sio], cell, cells=(cell,)) is True
    assert vle._charged_formula_miss([al], cell, cells=(cell,)) is True
    assert (
        vle._charged_formula_miss([al], "Fe\n" + cell, cells=("Fe", cell))
        is False
    )
    assert (
        vle._charged_formula_miss([sio], "Fe\n" + cell, cells=("Fe", cell))
        is True
    )
    assert vle._charged_formula_miss([sio], cell) is False
    assert (
        vle._charged_formula_miss([sio], "SO\u2084\u2212", cells=("SO\u2084\u2212",))
        is False
    )
    failures: list[str] = []
    cases = (
        ("SiO2 ⁿ\n", "SiO2", "charged_species_unsupported", "tables/sio2-spaced.csv"),
        ("SiO2 ⁿ\n", "SiO2", "charged_species_unsupported", "tables/sio2-spaced.tsv"),
        ("SiO2 ⁿ\n", "Al2O3", "charged_species_unsupported", "tables/sio2-spaced-al.csv"),
        ("Fe,SiO2 ⁿ\n", "Al2O3", "cited_token_absent", "tables/sio2-neighbour.csv"),
        ("Fe,SiO2 ⁿ\n", "SiO2", "charged_species_unsupported", "tables/sio2-neighbour-hit.csv"),
        ("Fe\tSiO2 ⁿ\n", "Al2O3", "cited_token_absent", "tables/sio2-neighbour.tsv"),
        ("Fe\tSiO2 ⁿ\n", "SiO2", "charged_species_unsupported", "tables/sio2-neighbour-hit.tsv"),
    )
    for source, label, expected, relative in cases:
        for key in ("formula", "species"):
            doc = _html_source_document(
                tmp_path, label, source, key=key, relative=relative
            )
            warnings = vle.fidelity_source_warnings(
                doc, label=f"cell-{key}-{label}", artifact_root=tmp_path
            )
            blind = [
                warning
                for warning in warnings
                if warning.kind == "source_blind_pin"
            ]
            codes = (
                set().union(*(warning.reason_codes_by_pin[0] for warning in blind))
                if blind and blind[0].reason_codes_by_pin
                else set()
            )
            if codes != {expected}:
                failures.append(
                    f"{key} {label!r} ~ {relative}: {codes} != {expected}"
                )
    assert failures == []


def test_addressed_cell_charge_is_one_unit(tmp_path: Path):
    """Every addressed cell is one unit on the one charge check.

    HTML, CSV, and TSV. The shapes are ``Fe -``, ``SiO2 ⁿ``,
    ``Fe<sup>2</sup>``, and ``Cl−``. Each refuses its formula as
    ``charged_species_unsupported``. A space in the cell does not
    split it. Prose still splits, so ``Fe -`` in prose does not
    charge ``Fe``. ``Fe -`` does not type ``SiO2``.
    """
    reason = inspect.getsource(vle._locator_source_blind_reason)
    assert reason.count("_charged_formula_miss(") == 1
    fe = vle._PinnedLeaf("Fe", True)
    sio = vle._PinnedLeaf("SiO2", True)
    spaced = "Fe -"
    assert vle._charged_formula_miss([fe], spaced, cells=(spaced,)) is True
    assert vle._charged_formula_miss([sio], spaced, cells=(spaced,)) is False
    assert vle._charged_formula_miss([fe], spaced) is False
    assert vle._formula_element_symbols(spaced) == ("Fe",)
    shapes = (
        ("Fe -", "Fe", "fe-space"),
        ("SiO2 ⁿ", "SiO2", "sio2-space-sup"),
        ("Fe<sup>2</sup>", "Fe", "fe-sup"),
        ("Cl\u2212", "Cl", "cl-minus"),
    )
    failures: list[str] = []

    def surfaces(body: str, stem: str):
        return (
            (
                "html",
                f"<table><tr><td>{body}</td></tr></table>\n",
                f"text/{stem}.html",
                {"table_row": 1, "table_column": 1},
            ),
            ("csv", body + "\n", f"tables/{stem}.csv", None),
            ("tsv", body + "\n", f"tables/{stem}.tsv", None),
        )

    for body, label, stem in shapes:
        for kind, source, relative, locator_extra in surfaces(body, stem):
            for key in ("formula", "species"):
                doc = _html_source_document(
                    tmp_path,
                    label,
                    source,
                    key=key,
                    relative=relative,
                    locator_extra=locator_extra,
                )
                warnings = vle.fidelity_source_warnings(
                    doc,
                    label=f"cell-unit-{kind}-{key}-{stem}",
                    artifact_root=tmp_path,
                )
                blind = [
                    warning
                    for warning in warnings
                    if warning.kind == "source_blind_pin"
                ]
                codes = (
                    set().union(
                        *(warning.reason_codes_by_pin[0] for warning in blind)
                    )
                    if blind and blind[0].reason_codes_by_pin
                    else set()
                )
                if codes != {"charged_species_unsupported"}:
                    failures.append(
                        f"{kind} {key} {label!r} ~ {body!r}: {codes}"
                    )
                errors = vle.certify_extract_source_fidelity(
                    doc,
                    label=f"cell-unit-cert-{kind}-{key}-{stem}",
                    artifact_root=tmp_path,
                )
                joined = "\n".join(errors)
                if (
                    "source_blind_pin" not in joined
                    or "charged_species_unsupported" not in joined
                    or "superscript_in_cell" in joined
                ):
                    failures.append(
                        f"certify {kind} {key} {label!r} ~ {body!r}: {errors}"
                    )
    for kind, source, relative, locator_extra in surfaces(
        "Fe -", "fe-space-unrelated"
    ):
        for key in ("formula", "species"):
            doc = _html_source_document(
                tmp_path,
                "SiO2",
                source,
                key=key,
                relative=relative,
                locator_extra=locator_extra,
            )
            warnings = vle.fidelity_source_warnings(
                doc,
                label=f"cell-unit-unrelated-{kind}-{key}",
                artifact_root=tmp_path,
            )
            blind = [
                warning
                for warning in warnings
                if warning.kind == "source_blind_pin"
            ]
            codes = (
                set().union(*(warning.reason_codes_by_pin[0] for warning in blind))
                if blind and blind[0].reason_codes_by_pin
                else set()
            )
            if codes != {"cited_token_absent"}:
                failures.append(f"unrelated {kind} {key}: {codes}")
    assert failures == []


def test_digit_group_spacing_is_one_number(tmp_path: Path):
    """A typographic digit group is one number. An ASCII space is not.

    ``1 100`` certifies 1 and 100 and does not certify 1100. Thin space,
    narrow no-break space, and no-break space join, so ``1\\u2009650`` and
    ``1\\u00a0650`` are 1650. ``12 34`` is not 1234. A short group leaves
    the separated run unjoined, so ``12\\u200934\\u2009567`` is not 34567
    and ``1\\u2009650\\u20091`` is not 1650. ``1,000`` stays a
    comma group. A canonical spelling and a digitless leaf do not join
    groups. A formula label does not use this fold.
    """
    assert vle._fold_digit_groups("1 550") == "1 550"
    assert vle._fold_digit_groups("1 100") == "1 100"
    assert vle._fold_digit_groups("SiO2 100") == "SiO2 100"
    assert vle._fold_digit_groups("SiO2\u2009100") == "SiO2\u2009100"
    assert vle._fold_digit_groups("(1 550)") == "(1 550)"
    assert vle._fold_digit_groups("(1\u2009550)") == "(1550)"
    assert vle._fold_digit_groups("1\u2009550") == "1550"
    assert vle._fold_digit_groups("1\u202f550") == "1550"
    assert vle._fold_digit_groups("1\u2009650") == "1650"
    assert vle._fold_digit_groups("1\u00a0650") == "1650"
    assert vle._fold_digit_groups("12 345") == "12 345"
    assert vle._fold_digit_groups("12\u2009345") == "12345"
    assert vle._fold_digit_groups("12\u200934\u2009567") == "12\u200934\u2009567"
    assert vle._fold_digit_groups("1\u2009650\u20091") == "1\u2009650\u20091"
    assert vle._fold_digit_groups("1\u2009234\u2009567") == "1234567"
    assert vle._fold_digit_groups("12 34") == "12 34"
    assert vle._fold_digit_groups("1 55") == "1 55"
    assert vle._fold_digit_groups("6.98 100") == "6.98 100"
    assert vle._fold_digit_groups("1,000") == "1,000"
    assert vle._fold_digit_groups("1e0 001") == "1e0 001"
    assert vle._fold_digit_groups("1.5 000") == "1.5 000"
    assert vle._fold_digit_groups("-1 550") == "-1 550"
    assert vle._fold_digit_groups("-1\u2009550") == "-1\u2009550"
    assert vle._fold_digit_groups("1 550.25") == "1 550.25"
    assert vle._fold_digit_groups("1\u2009550.25") == "1550.25"
    assert vle._fold_digit_groups("1 550e3") == "1 550e3"
    assert vle._fold_digit_groups("1\u2009550e3") == "1\u2009550e3"
    assert vle._fold_digit_groups("1 550E3") == "1 550E3"
    assert vle._fold_digit_groups("1\u2009550") == vle._fold_digit_groups(
        vle._fold_digit_groups("1\u2009550")
    )
    assert vle._leaf_in_text(1, "1 100") is True
    assert vle._leaf_in_text(100, "1 100") is True
    assert vle._leaf_in_text(1100, "1 100") is False
    assert vle._leaf_in_text(1650, "1\u2009650") is True
    assert vle._leaf_in_text(1650, "1\u00a0650") is True
    assert "_fold_digit_groups" not in inspect.getsource(vle._spelling_is_complete_token)
    string_leaf = inspect.getsource(vle._string_leaf_in_text)
    assert string_leaf.index("_string_has_ascii_digit") < string_leaf.index(
        "_fold_digit_groups"
    )
    assert "_fold_digit_groups" in inspect.getsource(vle._citation_token_matches)
    assert "_fold_digit_groups" in inspect.getsource(vle._whole_cell_number)
    failures: list[str] = []
    prose = (
        (1550, "from 1 550 °C to\n", False),
        (1, "from 1 550 °C to\n", True),
        (550, "from 1 550 °C to\n", True),
        (1550, "(1 550)\n", False),
        (1, "(1 550)\n", True),
        (550, "(1 550)\n", True),
        (100, "SiO2 100\n", True),
        (1550, "from 1\u2009550 °C to\n", True),
        (1550, "from 1\u202f550 °C to\n", True),
        (1650, "from 1\u2009650 °C to\n", True),
        (1650, "1\u00a0650\n", True),
        (1, "1 100\n", True),
        (100, "1 100\n", True),
        (1100, "1 100\n", False),
        (12345, "12 345\n", False),
        (12345, "12\u2009345\n", True),
        (34567, "12\u200934\u2009567\n", False),
        (1234567, "12\u200934\u2009567\n", False),
        (1650, "1\u2009650\u20091\n", False),
        (1234567, "1\u2009234\u2009567\n", True),
        (1234, "12 34\n", False),
        (155, "1 55\n", False),
        (10, "1e0 001\n", False),
        (15000, "1.5 000\n", False),
        (1.5, "1.5 000\n", True),
        ("1550", "from 1 550 °C to\n", False),
        ("1650", "1\u2009650\n", True),
        ("1650", "1\u00a0650\n", True),
        (1550000, "1 550e3\n", False),
        (1550, "1 550e3\n", False),
        (1550000, "1\u2009550e3\n", False),
        (1550, "1\u2009550e3\n", False),
    )
    for pin, source, accepts in prose:
        doc = _literal_source_document(tmp_path, pin, source)
        errors = vle.certify_extract_source_fidelity(
            doc, label="digit-group", artifact_root=tmp_path
        )
        if accepts and errors:
            failures.append(f"prose {pin!r} ~ {source!r}: {errors}")
        if not accepts and (
            not errors or "source_blind_pin" not in "\n".join(errors)
        ):
            failures.append(f"prose refuse {pin!r} ~ {source!r}: {errors}")
    cells = (
        ("csv", "1 550\n", 1550, False),
        ("csv", "1 550\n", 1, False),
        ("csv", "1\u2009550\n", 1550, True),
        ("csv", "1\u2009650\n", 1650, True),
        ("csv", "1\u00a0650\n", 1650, True),
        ("csv", "12 34\n", 1234, False),
        ("csv", "1e0 001\n", 10, False),
        ("csv", "1.5 000\n", 1.5, False),
        ("csv", "1.5 000\n", 15000, False),
        ("csv", '"1,000"\n', 1000, False),
        ("html", "1 550", 1550, False),
        ("html", "1 550", 1, False),
        ("html", "1\u202f550", 1550, True),
        ("html", "1\u00a0650", 1650, True),
        ("html", "1\u2009650", 1650, True),
        ("html", "12\u200934\u2009567", 34567, False),
        ("html", "1\u2009650\u20091", 1650, False),
        ("csv", "12\u200934\u2009567\n", 34567, False),
        ("csv", "1\u2009650\u20091\n", 1650, False),
        ("html", "12 34", 1234, False),
        ("html", "1e0 001", 10, False),
        ("html", "1.5 000", 1.5, False),
        ("html", "1 550e3", 1550000, False),
        ("html", "1 550e3", 1550, False),
        ("html", "1\u2009550e3", 1550, False),
    )
    for kind, source, pin, accepts in cells:
        if kind == "csv":
            doc = _tabular_source_document(tmp_path, pin, "csv", source)
        else:
            doc = _html_source_document(
                tmp_path,
                pin,
                f"<table><tr><td>{source}</td></tr></table>\n",
                locator_extra={"table_row": 1, "table_column": 1},
            )
        errors = vle.certify_extract_source_fidelity(
            doc, label=f"digit-group-{kind}", artifact_root=tmp_path
        )
        if accepts and errors:
            failures.append(f"{kind} {pin!r} ~ {source!r}: {errors}")
        if not accepts and (
            not errors or "source_blind_pin" not in "\n".join(errors)
        ):
            failures.append(f"{kind} refuse {pin!r} ~ {source!r}: {errors}")
    assert failures == []


# Stored value versus the sample spelling. ``within`` pairs satisfy
# abs(sample-stored) <= 0.6 * max(abs(sample), abs(stored)) and fail that
# test at 0.1. The pass/fail oracle below uses only these labels. It does
# not call the gate's matcher or its numeric regex.
_TOLERANCE_EXTRACT = {
    "float": 0.48,
    "int": 14,
    "list": [0.48, 0.52],
    "dict": {"alpha": 0.48, "beta": 0.52},
    "range": [1700.0, 1800.0],
}
_TOLERANCE_SAMPLE = {
    "float": 0.24,
    "int": 10,
    "list": [0.24, 0.31],
    "dict": {"alpha": 0.24, "beta": 0.31},
    "range": [1000.0, 1200.0],
}
_TOLERANCE_SHAPES = ("float", "int", "list", "dict", "range")
_TOLERANCE_RELATIONS = ("equal", "within", "outside")
_TOLERANCE_SOURCES = ("sample", "extract", "both", "neither")


def _tolerance_cases() -> list[tuple[str, str, str, str]]:
    cases = []
    for shape in _TOLERANCE_SHAPES:
        addressings = ("path",) if shape == "range" else ("path", "structured")
        for addressing in addressings:
            for relation in _TOLERANCE_RELATIONS:
                for source in _TOLERANCE_SOURCES:
                    cases.append((shape, addressing, relation, source))
    return cases


def _tolerance_pair(shape: str, relation: str) -> tuple[object, object]:
    extract = copy.deepcopy(_TOLERANCE_EXTRACT[shape])
    if relation == "equal":
        return copy.deepcopy(extract), extract
    return copy.deepcopy(_TOLERANCE_SAMPLE[shape]), extract


def _literal_number_tokens(value: object) -> list[str]:
    """Spellings this fixture writes. Not the gate's token grammar."""
    if isinstance(value, bool) or value is None:
        raise AssertionError(value)
    if isinstance(value, (int, float)):
        return [str(value)]
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        tokens: list[str] = []
        for child in value.values():
            tokens.extend(_literal_number_tokens(child))
        return tokens
    if isinstance(value, list):
        tokens = []
        for child in value:
            tokens.extend(_literal_number_tokens(child))
        return tokens
    raise AssertionError(type(value))


def _resolved_tokens_are_cited(relation: str, source: str) -> bool:
    """True when the fixture's cited text contains the stored number."""
    if relation == "equal":
        return source != "neither"
    return source in {"extract", "both"}


def _sample_tokens_are_cited(relation: str, source: str) -> bool:
    """True when the fixture's cited text contains the sample number."""
    if relation == "equal":
        return source != "neither"
    return source in {"sample", "both"}


def _tolerance_match_holds(relation: str) -> bool:
    return relation != "outside"


def _tolerance_certifies(relation: str, source: str) -> bool:
    """Independent of the gate.

    Certification passes only when the sample matches the stored leaf
    (exactly, or within the declared tolerance) and the cited text contains
    both the sample spelling and the stored number. A within-tolerance
    sample whose text cites only the sample number does not pass.
    """
    return (
        _tolerance_match_holds(relation)
        and _resolved_tokens_are_cited(relation, source)
        and _sample_tokens_are_cited(relation, source)
    )


def _tolerance_source_text(shape: str, relation: str, source: str) -> str:
    sample, extract = _tolerance_pair(shape, relation)
    sample_line = "sample " + " ".join(_literal_number_tokens(sample))
    extract_line = "stored " + " ".join(_literal_number_tokens(extract))
    if shape == "range":
        # The values pin is a separate leaf and is always cited.
        prefix = "alpha 0.24\n"
    else:
        prefix = ""
    if source == "sample":
        body = sample_line
    elif source == "extract":
        body = extract_line
    elif source == "both":
        body = sample_line + "\n" + extract_line
    elif source == "neither":
        body = "no measured numbers"
    else:
        raise AssertionError(source)
    return prefix + body + "\n"


def _attested_sample(value: object, *, rel_tol: float | None, path: str, structured: dict | None) -> dict:
    sample: dict = {
        "value": copy.deepcopy(value),
        "reviewed_by": "independent reviewer",
        "reviewed_on": "2026-11-10",
        "locator": {"source_path": "text/paper.txt", "page": 1},
    }
    if rel_tol is not None:
        sample["rel_tol"] = rel_tol
    if structured is None:
        sample["path"] = path
        return sample
    sample.update(structured)
    return sample


def _tolerance_document(root: Path, shape: str, addressing: str, relation: str, source: str) -> dict:
    """One attested pin. The cited text is the fixture literal, not a gate spelling."""
    sample_value, extract_value = _tolerance_pair(shape, relation)
    artifact = root / "text" / "paper.txt"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(
        _tolerance_source_text(shape, relation, source),
        encoding="utf-8",
    )
    doc = _minimal_extract()
    _strip_scored_conditions(doc)
    row = doc["species"]["Fe"]["observations"][0]
    rel_tol = {"within": 0.6, "outside": 0.1, "equal": None}[relation]
    if shape == "range":
        row["values"] = {"alpha": 0.24}
        row["T_range_K"] = copy.deepcopy(extract_value)
        values_pin = _attested_sample(
            0.24,
            rel_tol=None,
            path="species.Fe.observations[fe_alpha_1].values.alpha",
            structured=None,
        )
        range_pin = _attested_sample(
            sample_value,
            rel_tol=rel_tol,
            path="species.Fe.observations[fe_alpha_1].T_range_K",
            structured=None,
        )
        doc["fidelity_samples"] = [values_pin, range_pin]
        return doc
    if shape == "list":
        row["values"] = copy.deepcopy(extract_value)
        path = "species.Fe.observations[fe_alpha_1].values"
        structured = {
            "species": "Fe",
            "observable": "alpha",
            "observation_id": "fe_alpha_1",
        }
    elif shape == "dict":
        row["values"] = copy.deepcopy(extract_value)
        path = "species.Fe.observations[fe_alpha_1].values"
        structured = {
            "species": "Fe",
            "observable": "alpha",
            "observation_id": "fe_alpha_1",
        }
    else:
        row["values"] = {"alpha": copy.deepcopy(extract_value)}
        path = "species.Fe.observations[fe_alpha_1].values.alpha"
        structured = {
            "species": "Fe",
            "observable": "alpha",
            "observation_id": "fe_alpha_1",
            "field": "alpha",
        }
    doc["fidelity_samples"] = [
        _attested_sample(
            sample_value,
            rel_tol=rel_tol,
            path=path,
            structured=structured if addressing == "structured" else None,
        )
    ]
    return doc


def test_tolerance_pairs_sit_on_the_declared_side_of_rel_tol():
    """The matrix labels are the language tolerance, not the gate's matcher."""
    for shape in _TOLERANCE_SHAPES:
        sample, extract = _tolerance_pair(shape, "within")
        assert _fixture_isclose(sample, extract, 0.6), shape
        assert not _fixture_isclose(sample, extract, 0.1), shape


def _fixture_isclose(sample: object, extract: object, rel_tol: float) -> bool:
    if isinstance(sample, bool) or isinstance(extract, bool):
        return False
    if isinstance(sample, (int, float)) and isinstance(extract, (int, float)):
        return math.isclose(float(sample), float(extract), rel_tol=rel_tol, abs_tol=0.0)
    if isinstance(sample, dict) and isinstance(extract, dict):
        if set(sample) != set(extract):
            return False
        return all(
            _fixture_isclose(sample[key], extract[key], rel_tol) for key in sample
        )
    if isinstance(sample, list) and isinstance(extract, list):
        if len(sample) != len(extract):
            return False
        return all(
            _fixture_isclose(left, right, rel_tol)
            for left, right in zip(sample, extract)
        )
    return False


@pytest.mark.parametrize(
    ("shape", "addressing", "relation", "source"),
    _tolerance_cases(),
    ids=lambda item: item if isinstance(item, str) else str(item),
)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_resolved_extract_value_is_what_certification_searches(
    shape: str,
    addressing: str,
    relation: str,
    source: str,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Invariant: the stored leaf is in the opened source, or certification refuses.

    ``float`` / ``within`` / ``sample`` is the bypass: stored 0.48, sample
    0.24, rel_tol 0.6, and cited text that contains only 0.24. Coverage used
    to clear on the tolerance and the source check searched the sample
    spelling. Every stored shape and every promoter goes through
    ``certify_extract_source_fidelity``.
    """
    doc = _tolerance_document(tmp_path, shape, addressing, relation, source)
    cited = (tmp_path / "text" / "paper.txt").read_text(encoding="utf-8")
    _sample, extract = _tolerance_pair(shape, relation)
    if relation != "equal" and source == "sample":
        for token in _literal_number_tokens(extract):
            assert token not in cited, (shape, token, cited)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    expects = _tolerance_certifies(relation, source)
    if expects:
        assert errors == [], (shape, addressing, relation, source, entry, errors)
        return
    assert errors, (shape, addressing, relation, source, entry)
    if entry != "certify":
        return
    joined = "\n".join(errors)
    if not _resolved_tokens_are_cited(relation, source) or not _sample_tokens_are_cited(
        relation, source
    ):
        assert "source_blind_pin" in joined, (shape, addressing, relation, source, errors)
    if relation == "outside":
        assert "fidelity sample value mismatch" in joined
    if relation == "within" and source == "sample":
        for token in _literal_number_tokens(extract):
            assert token in joined, (shape, addressing, token, errors)
    if shape == "float" and relation == "within" and source == "sample":
        draft = copy.deepcopy(doc)
        draft["review_status"] = "draft"
        draft_errors = vle.validate_extract_document(
            draft,
            expected_source_id="fixture-source",
            artifact_root=tmp_path,
        )
        assert draft_errors == [], draft_errors
        warnings = vle.fidelity_source_warnings(
            draft, label="draft", artifact_root=tmp_path
        )
        assert any(warning.kind == "source_blind_pin" for warning in warnings)


# Scored rows that schema validation rejects and certification used to omit.
# ``absent`` deletes the key. The other values are not non-empty strings.
_UNUSABLE_OBSERVATION_IDS = (
    "absent",
    "none",
    "empty",
    "zero",
    "one",
    "float",
    "false",
    "true",
    "list",
    "mapping",
    "row_number",
    "row_text",
)
_IDLESS_PAYLOADS = ("numeric", "label", "range")


def _unusable_id_value(case: str) -> object:
    if case == "absent":
        return None
    if case == "none":
        return None
    if case == "empty":
        return ""
    if case == "zero":
        return 0
    if case == "one":
        return 1
    if case == "float":
        return 0.24
    if case == "false":
        return False
    if case == "true":
        return True
    if case == "list":
        return []
    if case == "mapping":
        return {}
    raise AssertionError(case)


def _idless_cases() -> list[tuple[str, str]]:
    cases = [
        (case, payload)
        for case in _UNUSABLE_OBSERVATION_IDS
        if case not in {"row_number", "row_text"}
        for payload in _IDLESS_PAYLOADS
    ]
    cases.append(("row_number", "numeric"))
    cases.append(("row_text", "numeric"))
    return cases


def _idless_document(case: str, payload: str) -> dict:
    """A reviewed-shaped extract with no fidelity samples and one bad scored row."""
    doc = _minimal_extract()
    doc["fidelity_samples"] = []
    if case == "row_number":
        doc["species"]["Fe"]["observations"] = [0.48]
        return doc
    if case == "row_text":
        doc["species"]["Fe"]["observations"] = ["0.48"]
        return doc
    row: dict = {
        "type": "alpha",
        "locator": {"table": "1", "page": 2},
        "units": "dimensionless",
        "values": {"alpha": 0.48},
    }
    if payload == "label":
        row["values"] = {"quantity": "alpha"}
    elif payload == "range":
        row["values"] = {"quantity": "alpha"}
        row["T_range_K"] = [1700.0, 1800.0]
    if case != "absent":
        row["observation_id"] = _unusable_id_value(case)
    doc["species"]["Fe"]["observations"] = [row]
    return doc


@pytest.mark.parametrize(
    ("case", "payload"),
    _idless_cases(),
    ids=[f"{case}-{payload}" for case, payload in _idless_cases()],
)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_scored_row_without_usable_id_refuses_every_promoter(
    case: str,
    payload: str,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Invariant: a scored row with no usable id is a refusal, not a skip.

    No fidelity samples, so nothing opens a source. Numeric, label, and
    temperature-range payloads used to produce neither a coverage warning
    nor a certification refusal. ``load_extracts(require_valid=False)`` and
    the index builder are in the promoter list.
    """
    doc = _idless_document(case, payload)
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    joined = "\n".join(errors)
    assert "missing_observation_id" in joined, (case, payload, entry, errors)
    if entry == "certify":
        warnings = vle.fidelity_source_warnings(doc, label="idless")
        found = next(
            warning for warning in warnings if warning.kind == "missing_observation_id"
        )
        assert found.count == 1
        assert "species.Fe.observations[0]" in found.detail
        assert not any(warning.kind == "uncovered_observation" for warning in warnings)
        draft = copy.deepcopy(doc)
        draft["review_status"] = "draft"
        draft_warnings: list = []
        draft_errors = vle.validate_extract_document(
            draft,
            expected_source_id="fixture-source",
            fidelity_warnings=draft_warnings,
        )
        assert draft_errors, (case, payload)
        assert any(warning.kind == "missing_observation_id" for warning in draft_warnings)
        assert any("observation_id" in error or "observation must be a mapping" in error for error in draft_errors)


def test_two_idless_rows_are_two_refusals():
    """Each omitted row is its own count. They do not collapse into one."""
    doc = _idless_document("absent", "numeric")
    second = copy.deepcopy(doc["species"]["Fe"]["observations"][0])
    second["values"] = {"alpha": 0.91}
    doc["species"]["Fe"]["observations"].append(second)
    warnings = vle.fidelity_source_warnings(doc, label="two-idless")
    found = next(warning for warning in warnings if warning.kind == "missing_observation_id")
    assert found.count == 2
    refusals = vle.certify_extract_source_fidelity(doc, label="two-idless")
    assert any("missing_observation_id count=2" in line for line in refusals)


@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_certified_sibling_does_not_hide_an_idless_row(
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A certified Fe row does not cover an id-less Mg row in the same extract."""
    doc = _literal_source_document(tmp_path, 0.91, "alpha 0.91 measured\n")
    doc["species"]["Mg"] = {
        "observations": [
            {
                "type": "alpha",
                "locator": {"table": "2", "page": 3},
                "units": "dimensionless",
                "values": {"alpha": 0.48},
                "T_range_K": [1700.0, 1800.0],
            }
        ]
    }
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    joined = "\n".join(errors)
    assert "missing_observation_id" in joined, (entry, errors)
    if entry == "certify":
        warnings = vle.fidelity_source_warnings(
            doc, label="sibling", artifact_root=tmp_path
        )
        found = next(
            warning for warning in warnings if warning.kind == "missing_observation_id"
        )
        assert found.count == 1
        assert "species.Mg.observations[0]" in found.detail


@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_context_row_without_id_is_outside_scored_coverage(
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Context is unscored. A missing id there is not ``missing_observation_id``."""
    doc = _literal_source_document(tmp_path, 0.91, "alpha 0.91 measured\n")
    doc["species"]["Fe"]["context"] = [
        {
            "type": "apparatus",
            "locator": {"page": 4, "section": "setup"},
            "units": "as printed",
            "values": {"furnace": "muffle", "setpoint": 1800},
        }
    ]
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    joined = "\n".join(errors)
    assert "missing_observation_id" not in joined, (entry, errors)
    if entry == "certify":
        assert errors == [], errors
    if entry == "validate":
        assert any("observation_id is required" in error for error in errors)


def _non_finite_float(kind: str) -> float:
    """The three non-finite floats. Independent of the gate."""
    if kind == "nan":
        return float("nan")
    if kind == "inf":
        return float("inf")
    if kind == "-inf":
        return float("-inf")
    raise AssertionError(kind)


def _rule_classify_measured(
    value: object,
    prefix: tuple[object, ...] = (),
    skip: frozenset[str] = frozenset(),
) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    """Coverable addresses and non-finite addresses. Does not call the gate.

    A non-finite float is the second list. It is never omitted. A finite
    number and a digit-bearing string are coverable. A label is neither.
    """
    if isinstance(value, bool):
        return [], []
    if isinstance(value, int):
        return [prefix], []
    if isinstance(value, float):
        if math.isfinite(value):
            return [prefix], []
        return [], [prefix]
    if isinstance(value, str):
        if any(ch in "0123456789" for ch in value):
            return [prefix], []
        return [], []
    if isinstance(value, dict):
        coverable: list[tuple[object, ...]] = []
        non_finite: list[tuple[object, ...]] = []
        for key, child in value.items():
            if key in skip:
                continue
            child_coverable, child_non_finite = _rule_classify_measured(
                child, prefix + (key,), skip
            )
            coverable.extend(child_coverable)
            non_finite.extend(child_non_finite)
        return coverable, non_finite
    if isinstance(value, list):
        coverable = []
        non_finite = []
        for index, child in enumerate(value):
            child_coverable, child_non_finite = _rule_classify_measured(
                child, prefix + (index,), skip
            )
            coverable.extend(child_coverable)
            non_finite.extend(child_non_finite)
        return coverable, non_finite
    return [], []


_NON_FINITE_KINDS = ("nan", "inf", "-inf")
# Every scored container the coverage walk reads, plus the nestings that
# used to drop a non-finite sibling. ``direct_pin`` attests the non-finite
# value itself. ``values_only_label`` is the empty-address hole.
_NON_FINITE_PLACEMENTS = (
    "values_sibling",
    "values_sibling_structured",
    "values_nested",
    "values_list",
    "values_only_label",
    "direct_pin",
    "T_range_K",
    "T_K",
    "T_C",
    "temperature_C",
    "temp_C",
    "point_conditions",
    "point_conditions_beside_locator",
    "values_unpinned_sibling",
)
# The finite sibling is fully pinned and the source matches, so the only
# refusal is the non-finite value.
_NON_FINITE_CLEAN_PLACEMENTS = frozenset(
    {
        "values_sibling",
        "values_sibling_structured",
        "values_nested",
        "values_list",
        "values_only_label",
        "T_range_K",
        "T_K",
        "T_C",
        "temperature_C",
        "temp_C",
        "point_conditions",
        "point_conditions_beside_locator",
    }
)


def _non_finite_payloads(bad: float) -> list[tuple[str, object, frozenset[str]]]:
    """Structures the walker must classify. The skip set is part of the case."""
    locator = frozenset({"locator"})
    return [
        ("sibling", {"alpha": 0.91, "beta": bad}, frozenset()),
        ("nested", {"alpha": 0.91, "pair": {"beta": bad}}, frozenset()),
        ("list", {"series": [0.91, bad]}, frozenset()),
        ("label", {"quantity": "alpha", "beta": bad}, frozenset()),
        ("scalar", bad, frozenset()),
        ("bare_list", [0.91, bad], frozenset()),
        (
            "beside_locator",
            {"temperature_K": bad, "locator": {"page": 4}},
            locator,
        ),
        ("locator_kept", {"temperature_K": bad, "locator": {"page": 4}}, frozenset()),
        ("finite_only", {"alpha": 0.91, "quantity": "alpha"}, frozenset()),
    ]


def test_non_finite_float_is_classified_and_never_omitted():
    """Invariant: a non-finite float is a refusal address, not an empty walk.

    The product is NaN, +Inf, and -Inf in a sibling, a nested mapping, a
    list, a label payload, a scalar, and beside a locator. The expected
    addresses are ``_rule_classify_measured``. The gate's coverable list
    is that same walk, so it cannot drop the non-finite half.
    """
    assert "_classify_measured_leaves" in inspect.getsource(vle._measured_leaf_addresses)
    assert "_classify_measured_leaves" in inspect.getsource(vle._scored_evidence_leaves)
    assert "_scored_evidence_leaves" in inspect.getsource(vle.fidelity_source_warnings)
    failures: list[str] = []
    for kind in _NON_FINITE_KINDS:
        bad = _non_finite_float(kind)
        assert not math.isfinite(bad)
        for name, payload, skip in _non_finite_payloads(bad):
            expected_coverable, expected_non_finite = _rule_classify_measured(
                payload, skip=skip
            )
            got_coverable, got_non_finite = vle._classify_measured_leaves(
                payload, skip_keys=skip
            )
            got_public = vle._measured_leaf_addresses(payload, skip_keys=skip)
            if list(got_coverable) != expected_coverable or got_public != expected_coverable:
                failures.append(
                    f"{kind} {name} coverable gate={got_coverable} "
                    f"public={got_public} rule={expected_coverable}"
                )
            if list(got_non_finite) != expected_non_finite:
                failures.append(
                    f"{kind} {name} non_finite gate={got_non_finite} "
                    f"rule={expected_non_finite}"
                )
            if name == "finite_only":
                if expected_non_finite:
                    failures.append(f"{kind} finite_only rule kept a non-finite")
            elif name != "locator_kept" and not expected_non_finite:
                failures.append(f"{kind} {name} rule omitted the non-finite value")
    assert failures == []


def _non_finite_document(root: Path, kind: str, placement: str) -> dict:
    """Attested finite sibling, with ``kind`` stored beside it.

    The source text cites the finite value only, except ``values_only_label``,
    which cites the label. ``direct_pin`` also pins the non-finite value.
    """
    bad = _non_finite_float(kind)
    alpha_line = "alpha 0.91 measured"
    if placement in {
        "values_sibling",
        "values_sibling_structured",
        "values_nested",
        "direct_pin",
    }:
        values: object = {"alpha": 0.91, "beta": bad}
        if placement == "values_nested":
            values = {"alpha": 0.91, "pair": {"beta": bad}}
        pins: list[tuple[str | None, object]] = [("alpha", 0.91)]
        if placement == "direct_pin":
            pins.append(("beta", bad))
        return _values_pin_document(
            root,
            values=values,
            pins=pins,
            source_text=alpha_line + "\n",
            structured=placement == "values_sibling_structured",
        )
    if placement == "values_list":
        return _values_pin_document(
            root,
            values={"series": [0.91, bad]},
            pins=[("series[0]", 0.91)],
            source_text="0.91\n",
            structured=False,
        )
    if placement == "values_only_label":
        return _values_pin_document(
            root,
            values={"quantity": "alpha", "beta": bad},
            pins=[("quantity", "alpha")],
            source_text="alpha\n",
            structured=False,
        )
    if placement == "values_unpinned_sibling":
        return _values_pin_document(
            root,
            values={"alpha": 0.91, "gamma": 0.5, "beta": bad},
            pins=[("alpha", 0.91)],
            source_text=alpha_line + "\n",
            structured=False,
        )
    alpha_pin = (
        "path",
        "species.Fe.observations[fe_alpha_1].values.alpha",
        0.91,
    )
    if placement == "point_conditions_beside_locator":
        condition_key = "point_conditions"
        condition_value = {
            "temperature_K": bad,
            "locator": {"page": 4, "table": "1"},
        }
    elif placement == "T_range_K":
        # Schema requires a two-element range. Both bounds are non-finite,
        # so the range adds no coverable leaf.
        condition_key = placement
        condition_value = [bad, bad]
    elif placement in vle._SCORED_NUMERIC_CONDITIONS:
        condition_key = placement
        condition_value = bad
    else:
        raise AssertionError(placement)
    return _scored_condition_document(
        root,
        condition_key=condition_key,
        condition_value=condition_value,
        values={"alpha": 0.91},
        pins=[alpha_pin],
        source_lines=(alpha_line,),
    )


@pytest.mark.parametrize("kind", _NON_FINITE_KINDS)
@pytest.mark.parametrize("placement", _NON_FINITE_PLACEMENTS)
def test_non_finite_measured_value_refuses_certification(
    kind: str, placement: str, tmp_path: Path
):
    """Invariant: NaN and ±Inf refuse that observation at every container.

    ``values: {alpha: 0.91, beta: .nan}`` with only alpha attested refuses.
    The same holds for +Inf and -Inf, for a nested value, a list element,
    a label-only payload, each scored condition, and a direct pin of the
    non-finite value. A finite sibling pin is not coverage of the hole.
    """
    doc = _non_finite_document(tmp_path, kind, placement)
    errors = vle.certify_extract_source_fidelity(
        doc, label=placement, artifact_root=tmp_path
    )
    joined = "\n".join(errors)
    assert "non_finite_evidence" in joined, (kind, placement, errors)
    if placement in _NON_FINITE_CLEAN_PLACEMENTS:
        assert "uncovered_observation" not in joined, (kind, placement, errors)
        assert "source_blind_pin" not in joined, (kind, placement, errors)
    if placement == "values_unpinned_sibling":
        assert "uncovered_observation" in joined, (kind, placement, errors)
        assert "source_blind_pin" not in joined, (kind, placement, errors)
    draft = copy.deepcopy(doc)
    draft["review_status"] = "draft"
    draft_errors = vle.validate_extract_document(
        draft,
        expected_source_id="fixture-source",
        artifact_root=tmp_path,
    )
    assert draft_errors == [], (kind, placement, draft_errors)
    warnings = vle.fidelity_source_warnings(
        draft, label="draft", artifact_root=tmp_path
    )
    found = next(warning for warning in warnings if warning.kind == "non_finite_evidence")
    assert found.count == 1
    assert "non_finite_evidence" in found.render()


@pytest.mark.parametrize("kind", _NON_FINITE_KINDS)
@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_non_finite_sibling_refuses_every_promoter(
    kind: str,
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Every promoter refuses ``{alpha: 0.91, beta: non-finite}`` with alpha attested."""
    doc = _non_finite_document(tmp_path, kind, "values_sibling")
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    joined = "\n".join(errors)
    assert "non_finite_evidence" in joined, (kind, entry, errors)
    if entry == "certify":
        assert "uncovered_observation" not in joined
        assert "source_blind_pin" not in joined


def test_two_non_finite_observations_are_two_refusals(tmp_path: Path):
    """Each observation with a non-finite value is its own count."""
    doc = _non_finite_document(tmp_path, "nan", "values_sibling")
    doc["species"]["Mg"] = copy.deepcopy(doc["species"]["Fe"])
    doc["species"]["Mg"]["observations"][0]["observation_id"] = "mg_alpha_1"
    doc["species"]["Mg"]["observations"][0]["values"] = {
        "alpha": 0.91,
        "beta": float("inf"),
    }
    doc["fidelity_samples"].append(
        {
            "path": "species.Mg.observations[mg_alpha_1].values.alpha",
            "value": 0.91,
            "reviewed_by": "independent reviewer",
            "reviewed_on": "2026-11-10",
            "locator": dict(doc["fidelity_samples"][0]["locator"]),
        }
    )
    warnings = vle.fidelity_source_warnings(
        doc, label="two-non-finite", artifact_root=tmp_path
    )
    found = next(warning for warning in warnings if warning.kind == "non_finite_evidence")
    assert found.count == 2
    refusals = vle.certify_extract_source_fidelity(
        doc, label="two-non-finite", artifact_root=tmp_path
    )
    assert any("non_finite_evidence count=2" in line for line in refusals)


@pytest.mark.parametrize("entry", _PROMOTION_ENTRIES)
def test_context_non_finite_is_outside_scored_coverage(
    entry: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Context is unscored. A non-finite value there is not ``non_finite_evidence``."""
    doc = _literal_source_document(tmp_path, 0.91, "alpha 0.91 measured\n")
    doc["species"]["Fe"]["context"] = [
        {
            "observation_id": "fe_bench_note",
            "type": "apparatus",
            "locator": {"page": 4, "section": "setup"},
            "units": "as printed",
            "values": {"setpoint": float("nan")},
        }
    ]
    errors = _promotion_errors(entry, doc, tmp_path, monkeypatch)
    joined = "\n".join(errors)
    assert "non_finite_evidence" not in joined, (entry, errors)
    if entry == "certify":
        assert errors == [], errors


def test_bennour_1996_table_i_measurements_keep_printed_ln_data_and_conditions(tmp_path):
    """Table I's measured ln ratios, slopes, formula and row maps stay source-bound."""
    path = EXTRACTS / "bennour-1996-ternary-cs-na-silicate.yaml"
    doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    cs = doc["species"]["Cs2O"]
    observations = {row["observation_id"]: row for row in cs["observations"]}
    expected = {
        "bennour_1996_table_i_x_sio2_0p5_log_ion_ratio": [
            ("0.1", "-0.21", "5555"), ("0.3", "0.67", "6346"),
            ("0.5", "1.58", "4484"), ("0.7", "2.33", "3274"), ("0.9", "3.64", "4399"),
        ],
        "bennour_1996_table_i_x_sio2_0p667_log_ion_ratio": [
            ("0.1", "-0.79", "753"), ("0.3", "0.51", "1711"),
            ("0.5", "1.28", "2155"), ("0.7", "2.21", "2871"), ("0.9", "3.11", "4041"),
        ],
        "bennour_1996_table_i_x_sio2_0p75_log_ion_ratio": [
            ("0.1", "-1.27", "581"), ("0.2", "-0.69", "318"),
            ("0.3", "-0.01", "682"), ("0.4", "0.49", "452"),
            ("0.5", "0.83", "647"), ("0.6", "1.23", "1893"),
            ("0.7", "1.86", "1317"), ("0.8", "2.31", "1954"), ("0.9", "2.90", "2218"),
        ],
        "bennour_1996_table_i_x_sio2_0p85_log_ion_ratio": [
            ("0.3", "-1.21", "534"), ("0.5", "0.05", "2310"),
            ("0.7", "1.24", "2930"), ("0.9", "2.13", "3533"),
        ],
    }
    assert sum(len(points) for points in expected.values()) == 23
    assert "sha256" not in doc["source"]
    for observation_id, cells in expected.items():
        row = observations[observation_id]
        assert row["type"] == "rate_series"
        assert row["values"]["quantity"] == "ion_current_ratio"
        assert row["values"]["ratio_as_published"] == "ln(I_133Cs / I_23Na)"
        assert [
            (point["x_Cs2O_as_published"],
             point["ln_ionic_intensity_ratio_as_published"],
             point["slope_dln_ratio_d1_over_T_as_published"])
            for point in row["values"]["points"]
        ] == cells
        assert row["locator"]["page"] == 13
        assert row["locator"]["published_page"] == 240
        assert row["locator"]["pdf_page_index"] == 12
        for point in row["values"]["points"]:
            assert point["T_C"] == "1299.85"
            condition = point["point_conditions"]["composition"]
            assert condition["state"]["tag"] == "value"
            assert condition["state"]["value"]["amount_basis"] == "mole_fraction"
            assert sum(
                Decimal(amount)
                for _oxide, amount in condition["state"]["value"]["components"]
            ) == Decimal("1")
            assert condition["locator"]["pdf_page_index"] == 12

    context = {row["observation_id"]: row for row in cs["context"]}
    fits = {
        "bennour_1996_table_ii_x_sio2_0p5_fit",
        "bennour_1996_table_ii_x_sio2_0p667_fit",
        "bennour_1996_table_ii_x_sio2_0p75_fit",
        "bennour_1996_table_ii_x_sio2_0p85_fit",
    }
    assert {key for key in context if key in fits} == fits
    assert all(context[key]["type"] == "thermodynamic_example" for key in fits)
    assert all(context[key]["locator"]["pdf_page_index"] == 12 for key in fits)
    assert all(
        context[key]["values"]["equation_as_published"]
        == "ln(I^2_Cs X_Na2O / I^2_Na X_Cs2O) = A + B x_Cs2O"
        for key in fits
    )

    figure_caption = (
        "FIGURE 7 Variation of the activities of the components in: XSiO2 + (1 - X) "
        "[(1 - x)Na2O + xCs2O] vs. the mole fraction xCs2O at 1573 K: "
        "------ X = 0.85; - - - X = 0.5."
    )
    figures = [
        row for row in cs["observations"]
        if row["observation_id"].startswith("bennour_1996_fig7_cs2o_")
    ]
    assert len(figures) == 2
    assert {row["type"] for row in figures} == {"activity_coefficient"}
    assert all(row["locator"]["pdf_page_index"] == 13 for row in figures)
    assert all(row["values"]["quantity"] == "activity" for row in figures)
    assert {row["values"]["section_as_published"] for row in figures} == {
        "------ X = 0.85", "- - - X = 0.5"
    }
    for row in figures:
        values = row["values"]
        assert values["caption"] == figure_caption
        assert values["component_as_published"] == "aCs2O"
        section = "0p5" if "0p5" in row["observation_id"] else "0p85"
        assert row["derived_from"] == [
            f"bennour_1996_table_i_x_sio2_{section}_log_ion_ratio"
        ]
        assert len(values["points"]) == 13
        for point in values["points"]:
            assert point["activity"] == point["a_Cs2O_as_digitized"]
            assert sum(Decimal(str(x)) for x in point["composition_mole_fraction"].values()) == 1
            section = "0p5" if "0p5" in row["observation_id"] else "0p85"
            assert point["derived_from"] == [
                f"bennour_1996_table_i_x_sio2_{section}_log_ion_ratio"
            ]
        section = "0p5" if "0p5" in row["observation_id"] else "0p85"
        assert f"bennour_1996_table_ii_x_sio2_{section}_fit" in values["note"]

    na_figures = {
        row["observation_id"]: row
        for row in doc["species"]["Na2O"]["context"]
        if row["observation_id"].startswith("bennour_1996_fig7_na2o_")
    }
    assert len(na_figures) == 2
    assert not doc["species"]["Na2O"]["observations"]
    assert all(row["values"]["caption"] == figure_caption for row in na_figures.values())
    assert all(row["values"]["method_class"] == "figure_only" for row in na_figures.values())
    assert all("second reference state" in row["standard_state"] for row in figures)
    assert all("second reference state" in row["standard_state"] for row in na_figures.values())

    assert context["bennour_1996_experimental_apparatus"]["locator"]["pdf_page_index"] == 2
    assert context["bennour_1996_experimental_method"]["locator"]["pdf_page_index"] == 3
    assert context["bennour_1996_experimental_temperature_limit"]["locator"]["pdf_page_index"] == 5

    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT, path, index={}, aliases={}
    )
    migrator.finalize()
    migrated = [
        row for row in migrator.result.observations.values()
        if "bennour_1996_table_i_" in row.observation_id
    ]
    assert len(migrated) == 23
    assert all(
        row.evidence.class_.value is battery_migrate.EvidenceClass.MEASURED_DIRECT
        for row in migrated
    )
    assert not any(
        issue.reason.value == "conditional_field"
        and "bennour_1996_table_i_" in issue.path
        for issue in migrator.result.validation.hard_issues
    )
    assert all(row.value.kind.value == "unavailable" for row in migrated)
    assert all(row.identity.species.phase.is_value for row in migrated)
    assert all(row.identity.species.phase.value.value == "l" for row in migrated)
    assert all(
        row.identity.reference_state is not None
        and row.identity.reference_state.is_not_applicable
        and row.identity.reservoir is not None
        and row.identity.reservoir.is_not_applicable
        for row in migrated
    )
    assert all(
        row.identity.subtype is not None
        and row.identity.subtype.is_unknown
        and row.identity.subtype.reason == "no subtype mapped from source"
        for row in migrated
    )
    assert all(
        row.point_conditions["temperature_K"].state.value == Decimal("1573.00")
        and row.point_conditions["composition"].state.is_value
        for row in migrated
    )
    fig7 = [
        row for row in migrator.result.observations.values()
        if "bennour_1996_fig7_cs2o_" in row.observation_id
    ]
    assert len(fig7) == 26
    assert all(row.identity.quantity.is_value for row in fig7)
    assert all(row.identity.quantity.value.value == "activity" for row in fig7)
    assert all(row.value.kind.value == "point" for row in fig7)
    assert all(
        row.identity.composition is not None and row.identity.composition.is_value
        for row in fig7
    )
    assert all(
        row.identity.reference_state is not None
        and row.identity.reference_state.is_unknown
        for row in fig7
    )
    assert all(
        row.identity.species.phase.is_value
        and row.identity.species.phase.value.value == "l"
        for row in fig7
    )
    assert all(
        row.point_conditions["temperature_K"].state.value == Decimal("1573.00")
        and row.point_conditions["composition"].state.is_value
        for row in fig7
    )
    # Table I gives no per-row uncertainty column, so the migration must not
    # manufacture an uncertainty width or turn the printed logarithm linear.
    assert all(row.uncertainty.kind.value == "none" for row in migrated)

    # Reverting the four Table I classes must restore conditional_field issues.
    mutated = copy.deepcopy(doc)
    for row in mutated["species"]["Cs2O"]["observations"]:
        if row["observation_id"].startswith("bennour_1996_table_i_"):
            row["values"]["method_class"] = "measured_reduced"
    mutated_path = tmp_path / path.name
    mutated_path.write_text(yaml.safe_dump(mutated, sort_keys=False), encoding="utf-8")
    reverted = battery_factories.migrate_one_extract(
        REPO_ROOT, mutated_path, index={}, aliases={}
    )
    reverted.finalize()
    assert any(
        issue.reason.value == "conditional_field"
        and "bennour_1996_table_i_" in issue.path
        for issue in reverted.result.validation.hard_issues
    )
    assert not migrator.result.validation.hard_issues

def test_richet_bottinga_1986_review_fixes_migrate_and_pin_table4() -> None:
    """Keep the reviewed provenance, pressure, widths, and context in migration."""
    from unittest.mock import patch
    from simulator.battery.enums import Phase, Polymorph, Quantity

    source_path = EXTRACTS / "richet-bottinga-1986-silicate-thermochemistry.yaml"
    source = battery_migrate.load_yaml(source_path)
    samples = source["fidelity_samples"]
    targets = {
        (sample["observation_id"], sample["field"])
        for sample in samples
    }
    assert len(samples) == len(targets) == 37

    def migrate(doc):
        migrator = battery_migrate.Migrator(root=REPO_ROOT, index={}, aliases={})
        original_load_yaml = battery_migrate.load_yaml

        def load_one(path):
            if Path(path) == source_path:
                return copy.deepcopy(doc)
            return original_load_yaml(path)

        with patch.object(battery_migrate, "load_yaml", side_effect=load_one):
            migrator._migrate_extract(source_path)
        migrator.finalize()
        return migrator.result

    result = migrate(source)
    source_observations = {
        row["observation_id"]: row
        for payload in source["species"].values()
        for row in payload.get("observations", [])
    }
    observations = {
        observation.observation_id.split("::")[-1]: observation
        for observation in result.observations.values()
    }
    assert len(observations) == 24
    assert len(result.experiments) == 1
    assert len(result.works) == 1
    assert sum(map(len, result.context_by_work.values())) == 12
    assert not result.validation.hard_issues
    assert result.unrecognised_polymorphs == {}

    expected_polymorphs = {
        "rb86_1986_cristobalite_transition_table5": Polymorph.CRISTOBALITE_HIGH,
        "rb86_1986_cristobalite_entropy_of_fusion_table5": Polymorph.CRISTOBALITE_HIGH,
        "rb86_1986_mgsio3_transition_table4": Polymorph.CLINOENSTATITE,
        "rb86_1986_mgsio3_heat_of_fusion_table4": Polymorph.CLINOENSTATITE,
        "rb86_1986_mgsio3_entropy_of_fusion_table4": Polymorph.CLINOENSTATITE,
        "rb86_1986_high_albite_transition_table5": Polymorph.ALBITE_HIGH,
        "rb86_1986_high_albite_entropy_of_fusion_table5": Polymorph.ALBITE_HIGH,
        "rb86_1986_high_sanidine_transition_table5": Polymorph.SANIDINE_HIGH,
        "rb86_1986_high_sanidine_entropy_of_fusion_table5": Polymorph.SANIDINE_HIGH,
        "rb86_1986_diopside_transition_table5": Polymorph.DIOPSIDE,
        "rb86_1986_diopside_entropy_of_fusion_table5": Polymorph.DIOPSIDE,
    }
    for observation_id, expected_polymorph in expected_polymorphs.items():
        polymorph = observations[observation_id].identity.species.polymorph
        assert polymorph.is_value
        assert polymorph.value is expected_polymorph

    for observation_id in (
        "rb86_1986_cristobalite_transition_table5",
        "rb86_1986_cristobalite_entropy_of_fusion_table5",
    ):
        source_row = source_observations[observation_id]
        assert source_row["locator"]["row"] == "Cristobalite"
        note = source_row["condensed_form"]["note"]
        assert "only cristobalite stable at 1999 K is high (beta) cristobalite" in note
        assert "alpha-beta inversion is near 500 K" in note
    context_row = next(
        row
        for rows in result.context_by_work.values()
        for row in rows
        if row["observation_id"] == "rb86_1986_cristobalite_table5_entropy_context"
    )
    assert context_row["locator"]["row"] == "Cristobalite"
    assert context_row["condensed_form"]["polymorph"] == "cristobalite_high"
    assert "only cristobalite stable at 1999 K is high (beta) cristobalite" in (
        context_row["condensed_form"]["note"]
    )
    assert "alpha-beta inversion is near 500 K" in (
        context_row["condensed_form"]["note"]
    )

    transition_values = {
        "rb86_1986_cristobalite_transition_table5": 1999,
        "rb86_1986_quartz_transition_table5": 1700,
        "rb86_1986_high_albite_transition_table5": 1393,
        "rb86_1986_high_sanidine_transition_table5": 1500,
        "rb86_1986_anorthite_transition_table5": 1830,
        "rb86_1986_diopside_transition_table5": 1670,
        "rb86_1986_na2si2o5_transition_table4": 1147,
        "rb86_1986_k2si2o5_transition_table4": 1318,
        "rb86_1986_k2sio3_transition_table4": 1249,
        "rb86_1986_mgsio3_transition_table4": 1834,
    }
    transition_observations = [observations[obs_id] for obs_id in transition_values]
    assert len(transition_observations) == 10
    for obs_id, expected_temperature in transition_values.items():
        observation = observations[obs_id]
        assert observation.value.point == Decimal(expected_temperature)
        assert observation.identity.total_pressure_Pa.value == Decimal("100000")
        source_row = source_observations[obs_id]
        assert source_row["values"]["pressure_basis_Pa"] == 100000
        assert source_row["pressure_basis_locator"]["page"] == 21
    assert observations["rb86_1986_na2si2o5_transition_table4"].evidence.attribution == (
        "Levin et al. [1964]"
    )
    assert observations["rb86_1986_k2si2o5_transition_table4"].evidence.attribution == (
        "Levin et al. [1964]"
    )
    assert observations["rb86_1986_k2sio3_transition_table4"].evidence.attribution == (
        "Levin et al. [1964]"
    )
    assert observations["rb86_1986_mgsio3_transition_table4"].evidence.attribution == (
        "Bowen and Andersen [1914]"
    )
    assert source_observations["rb86_1986_mgsio3_transition_table4"]["values"][
        "provenance_note"
    ].endswith("that extrapolation.")
    assert all(
        observation.evidence.class_.value.value == "quoted_attributed"
        for observation in transition_observations
    )

    expected_widths = {
        "rb86_1986_na2si2o5_heat_of_fusion_table4": (Decimal("4.4"), "kJ/mol"),
        "rb86_1986_na2si2o5_entropy_of_fusion_table4": (Decimal("3.8"), "J/mol K"),
        "rb86_1986_k2si2o5_heat_of_fusion_table4": (Decimal("4.0"), "kJ/mol"),
        "rb86_1986_k2si2o5_entropy_of_fusion_table4": (Decimal("3.0"), "J/mol K"),
        "rb86_1986_k2sio3_heat_of_fusion_table4": (Decimal("4.0"), "kJ/mol"),
        "rb86_1986_k2sio3_entropy_of_fusion_table4": (Decimal("3.2"), "J/mol K"),
        "rb86_1986_mgsio3_heat_of_fusion_table4": (Decimal("6.0"), "kJ/mol"),
        "rb86_1986_mgsio3_entropy_of_fusion_table4": (Decimal("3.3"), "J/mol K"),
    }
    expected_fusion_values = {
        "rb86_1986_na2si2o5_heat_of_fusion_table4": Decimal("37.7"),
        "rb86_1986_na2si2o5_entropy_of_fusion_table4": Decimal("32.9"),
        "rb86_1986_k2si2o5_heat_of_fusion_table4": Decimal("32.0"),
        "rb86_1986_k2si2o5_entropy_of_fusion_table4": Decimal("24.3"),
        "rb86_1986_k2sio3_heat_of_fusion_table4": Decimal("19.6"),
        "rb86_1986_k2sio3_entropy_of_fusion_table4": Decimal("15.7"),
        "rb86_1986_mgsio3_heat_of_fusion_table4": Decimal("73.2"),
        "rb86_1986_mgsio3_entropy_of_fusion_table4": Decimal("39.9"),
    }
    # Table 4 prints Tf on both fusion quantities for the first three rows.
    # The second MgSiO3 line has no Tf; neither quantity may inherit the
    # adjacent Stebbins temperature.
    expected_printed_fusion_temperatures = {
        "rb86_1986_na2si2o5_heat_of_fusion_table4": ("Na2Si2O5", 1147),
        "rb86_1986_na2si2o5_entropy_of_fusion_table4": ("Na2Si2O5", 1147),
        "rb86_1986_k2si2o5_heat_of_fusion_table4": ("K2Si2O5", 1318),
        "rb86_1986_k2si2o5_entropy_of_fusion_table4": ("K2Si2O5", 1318),
        "rb86_1986_k2sio3_heat_of_fusion_table4": ("K2SiO3", 1249),
        "rb86_1986_k2sio3_entropy_of_fusion_table4": ("K2SiO3", 1249),
    }
    expected_unknown_fusion_temperatures = (
        "rb86_1986_mgsio3_heat_of_fusion_table4",
        "rb86_1986_mgsio3_entropy_of_fusion_table4",
    )
    unknown_fusion_temperature_reason = (
        "Table 4 does not print Tf for the second MgSiO3 row (This work, appendix)"
    )

    def assert_fusion_temperatures(migrated, extract):
        migrated_rows = {
            observation.observation_id.split("::")[-1]: observation
            for observation in migrated.observations.values()
        }
        source_rows = {
            row["observation_id"]: (formula, row)
            for formula, payload in extract["species"].items()
            for row in payload.get("observations", [])
        }
        for obs_id, (formula, printed_tf) in expected_printed_fusion_temperatures.items():
            source_formula, row = source_rows[obs_id]
            assert "T_fus_K" in row["values"]
            tf = row["values"]["T_fus_K"]
            assert source_formula == formula
            assert tf["value"] == printed_tf
            assert tf["units"] == "K"
            assert tf["locator"]["table"] == "4"
            assert tf["locator"]["row"] == formula
            assert tf["locator"]["column"] == "T_f (K)"
            assert migrated_rows[obs_id].identity.temperature_K.value == Decimal(printed_tf)

        # No Tf was printed for either quantity on the second MgSiO3 line, so
        # neither identity may inherit the adjacent 1834 K Stebbins row.
        for obs_id in expected_unknown_fusion_temperatures:
            source_formula, row = source_rows[obs_id]
            assert source_formula == "MgSiO3"
            mg_tf = row["values"]["T_fus_K"]
            assert mg_tf["value"] is None
            assert mg_tf["reason"] == unknown_fusion_temperature_reason
            assert mg_tf["units"] == "K"
            assert mg_tf["locator"]["table"] == "4"
            assert mg_tf["locator"]["row"] == "MgSiO3"
            assert mg_tf["locator"]["column"] == "T_f (K)"
            assert migrated_rows[obs_id].identity.temperature_K.is_unknown

    assert_fusion_temperatures(result, source)

    def assert_widths(migrated):
        rows = {
            observation.observation_id.split("::")[-1]: observation
            for observation in migrated.observations.values()
        }
        for obs_id, (expected_value, expected_units) in expected_widths.items():
            uncertainty = rows[obs_id].uncertainty.verbatim
            assert Decimal(str(uncertainty["value"])) == expected_value
            assert uncertainty["units"] == expected_units

    assert_widths(result)
    expected_lineage = {
        "rb86_1986_na2si2o5_entropy_of_fusion_table4": (
            "rb86_1986_na2si2o5_heat_of_fusion_table4",
            "rb86_1986_na2si2o5_transition_table4",
        ),
        "rb86_1986_k2si2o5_entropy_of_fusion_table4": (
            "rb86_1986_k2si2o5_heat_of_fusion_table4",
            "rb86_1986_k2si2o5_transition_table4",
        ),
        "rb86_1986_k2sio3_entropy_of_fusion_table4": (
            "rb86_1986_k2sio3_heat_of_fusion_table4",
            "rb86_1986_k2sio3_transition_table4",
        ),
        # The second MgSiO3 Table 4 line prints no Tf, so its temperature
        # lineage must not include the preceding Stebbins transition row.
        "rb86_1986_mgsio3_entropy_of_fusion_table4": (
            "rb86_1986_mgsio3_heat_of_fusion_table4",
        ),
    }
    for obs_id, (expected_class, input_quantity) in {
        "rb86_1986_na2si2o5_heat_of_fusion_table4": ("author_estimate", "heat"),
        "rb86_1986_k2si2o5_heat_of_fusion_table4": ("author_estimate", "heat"),
        "rb86_1986_k2sio3_heat_of_fusion_table4": ("author_estimate", "heat"),
        "rb86_1986_mgsio3_heat_of_fusion_table4": ("author_estimate", "heat"),
        "rb86_1986_na2si2o5_entropy_of_fusion_table4": ("model_derived", "entropy"),
        "rb86_1986_k2si2o5_entropy_of_fusion_table4": ("model_derived", "entropy"),
        "rb86_1986_k2sio3_entropy_of_fusion_table4": ("model_derived", "entropy"),
        "rb86_1986_mgsio3_entropy_of_fusion_table4": ("model_derived", "entropy"),
    }.items():
        observation = observations[obs_id]
        assert observation.value.kind.value == "point"
        assert observation.value.point == expected_fusion_values[obs_id]
        expected_quantity = (
            Quantity.ENTHALPY_OF_FUSION
            if input_quantity == "heat"
            else Quantity.ENTROPY_OF_FUSION
        )
        assert observation.identity.quantity.value is expected_quantity
        assert observation.identity.species.phase.value is Phase.CR
        assert observation.identity.subtype.is_value
        assert observation.identity.subtype.value == "solid_to_liquid"
        if source_observations[obs_id].get("condensed_form") is None:
            assert observation.identity.species.polymorph.is_unknown
        assert observation.evidence.class_.value.value == expected_class
        if input_quantity == "heat":
            stated_model = source_observations[obs_id]["values"]["model"]
            assert "equation (23)" in stated_model.lower()
            assert "enthalpies of fusion" in stated_model.lower()
        else:
            assert observation.derivation.relation == "ΔS_f = ΔH_f/T_f"
            expected_inputs = {
                f"{source_path.stem}::{parent}"
                for parent in expected_lineage[obs_id]
            }
            assert set(observation.derived_from) == expected_inputs
            assert set(observation.derivation.inputs) == set(observation.derived_from)

    contexts = [row for rows in result.context_by_work.values() for row in rows]
    table1_contexts = [
        row for row in contexts
        if row.get("observation_id", "").endswith("_fictive_temperatures_table1")
    ]
    assert len(table1_contexts) == 5
    assert all(
        row["values"]["fast_cooling_caveat_ratio"] == 10000
        and "equation (12)" in row["values"]["fast_cooling_caveat"]
        for row in table1_contexts
    )
    configurational_contexts = [
        row for row in contexts if row.get("observation_id", "").endswith("_entropy_context")
    ]
    assert len(configurational_contexts) == 6
    assert all(
        "Equations (26)-(27)" in row["values"]["model"]
        and "Equation (25)" not in row["values"]["model"]
        for row in configurational_contexts
    )

    table4_temperature_samples = [
        sample for sample in samples
        if sample["observation_id"].endswith("_transition_table4")
    ]
    assert len(table4_temperature_samples) == 4
    for sample in table4_temperature_samples:
        mutated = copy.deepcopy(source)
        target = next(
            row
            for row in mutated["species"][sample["species"]]["observations"]
            if row["observation_id"] == sample["observation_id"]
        )
        target["values"]["T_m_K"] += 1
        assert vle.check_fidelity_sample_matches(mutated, sample)

    for obs_id in expected_widths:
        mutated = copy.deepcopy(source)
        formula = next(
            sample["species"]
            for sample in samples
            if sample["observation_id"] == obs_id
        )
        target = next(
            row for row in mutated["species"][formula]["observations"]
            if row["observation_id"] == obs_id
        )
        target["uncertainty"]["value"] += 1
        with pytest.raises(AssertionError):
            assert_widths(migrate(mutated))

def test_matzen_run_2_3_duration_seconds_matches_table_2():
    """Table 2 prints 41.2 h; pin its seconds conversion against unit drift."""
    path = EXTRACTS / "matzen-2022-martian-basalt-redox.yaml"
    doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    run = next(
        row for row in doc["experiments"]
        if row["experiment_id"] == "matzen-run-2-3"
    )
    assert run["conditions"]["duration_h"]["state"]["value"] == "41.2"
    assert run["thermal_schedule"]["total_duration_s"]["state"]["value"] == "148320"


def test_matzen_observations_resolve_printed_log_fo2():
    """Each Table 2 log fO2 lands on its observation and routes as printed."""
    from decimal import Decimal

    from simulator.battery.waypoints import oxygen_condition

    path = EXTRACTS / "matzen-2022-martian-basalt-redox.yaml"
    doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    expected = {
        f"{doc['source_id']}::{row['observation_id']}": Decimal(
            row["values"]["log_fO2"]
        )
        for row in doc["species"]["Fe"]["observations"]
    }
    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT, path, index={}, aliases={}
    )
    migrator.finalize()
    result = migrator.result
    observation_ids = result.observations_by_source[path.relative_to(REPO_ROOT).as_posix()]

    assert len(observation_ids) == len(expected) == 24
    for observation_id in observation_ids:
        observation = result.observations[observation_id]
        experiment = result.experiments[observation.experiment_id]
        bench = result.benches[experiment.bench_id]
        resolved = oxygen_condition(experiment, bench, observation).selected
        assert resolved is not None, observation_id
        assert resolved.route == "observation_fO2_log", observation_id
        assert resolved.value.point == expected[observation.observation_id], observation_id
        located = observation.point_conditions["fO2_log"]
        assert located.locator.page == 39 and located.locator.table == 2
def test_bencze_supplement_fidelity_sample_rejects_mutated_value():
    path = EXTRACTS / "bencze-yazhenskikh-2016.yaml"
    doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    sample = doc["fidelity_samples"][0]

    assert sample["locator"]["page"] == 1
    assert sample["locator"]["table"] == "S-I"
    assert sample["value"] == "1.70·10-2"
    assert vle.check_all_fidelity_samples_match(doc, label=path.stem) == []

    doc["species"]["Na"]["observations"][0]["values"]["rows"][0][
        "p_Na_at_1273_K_Pa"
    ] = "1.71·10-2"
    errors = vle.check_all_fidelity_samples_match(doc, label=path.stem)

    assert any("fidelity_samples[0]" in error and "mismatch" in error for error in errors)


def test_initial_composition_leaf_fidelity_pin_rejects_mutated_value():
    doc = {
        "experiments": [
            {
                "sample": {
                    "initial_composition": {
                        "state": {
                            "tag": "value",
                            "value": {
                                "components": [["SiO2", "66.05"]],
                            },
                        },
                    },
                },
            },
        ],
    }
    sample = {
        "path": (
            "experiments[0].sample.initial_composition.state.value."
            "components[0][1]"
        ),
        "value": "66.05",
        "locator": {"page": 23, "table": "2-1"},
    }
    shape_errors: list[str] = []
    vle._check_fidelity_sample_shape(
        sample,
        "initial-composition-mutation",
        shape_errors,
        doc=doc,
        enforce_observation_paths=True,
    )
    assert shape_errors == []
    assert vle.check_fidelity_sample_matches(doc, sample) == []
    with pytest.raises(KeyError):
        vle.resolve_field_path(
            {"values": {"components": [["SiO2", "66.05"]]}},
            "values.components[0][1]",
        )

    mutated = copy.deepcopy(doc)
    mutated["experiments"][0]["sample"]["initial_composition"]["state"][
        "value"
    ]["components"][0][1] = "66.06"
    errors = vle.check_fidelity_sample_matches(mutated, sample)
    assert errors and any("mismatch" in error for error in errors), errors


def test_printed_trace_start_fidelity_pin_is_source_evidence(tmp_path, monkeypatch):
    """Printed element and oxide trace leaves are pinnable; metadata is not."""
    source = b"component,value\nCu,45.2\nAg2O,353\n"
    artifact = tmp_path / "tables" / "trace-start.csv"
    artifact.parent.mkdir()
    artifact.write_bytes(source)
    digest = hashlib.sha256(source).hexdigest()
    element_locator = {
        "source_path": "tables/trace-start.csv",
        "source_sha256": digest,
        "line_range": "2-2",
    }
    oxide_locator = {
        "source_path": "tables/trace-start.csv",
        "source_sha256": digest,
        "line_range": "3-3",
    }
    doc = _minimal_extract()
    doc["species"] = {}
    doc["experiments"] = [
        {
            "sample": {
                "printed_trace_composition_ppm": {
                    "state": {"tag": "value", "value": {"Cu": "45.2"}},
                },
                "printed_trace_oxide_composition_ug_per_g": {
                    "state": {"tag": "value", "value": {"Ag2O": "353"}},
                },
                "metadata_note": {
                    "state": {"tag": "value", "value": {"Cu": "45.2"}},
                },
            },
        },
    ]
    element_sample = {
        "path": "experiments[0].sample.printed_trace_composition_ppm.state.value.Cu",
        "value": "45.2",
        "reviewed_by": "independent reader",
        "reviewed_on": "2026-12-10",
        "locator": element_locator,
    }
    oxide_sample = {
        "path": (
            "experiments[0].sample.printed_trace_oxide_composition_ug_per_g."
            "state.value.Ag2O"
        ),
        "value": "353",
        "reviewed_by": "independent reader",
        "reviewed_on": "2026-12-10",
        "locator": oxide_locator,
    }
    doc["fidelity_samples"] = [element_sample, oxide_sample]

    errors = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
        artifact_root=tmp_path,
    )
    assert errors == [], errors
    warnings = vle.fidelity_source_warnings(
        doc, label="trace-start", artifact_root=tmp_path
    )
    assert not any(warning.kind == "source_blind_pin" for warning in warnings)
    assert not any(warning.kind == "unattested_sample" for warning in warnings)
    assert element_locator["source_sha256"] == hashlib.sha256(
        artifact.read_bytes()
    ).hexdigest()
    assert vle.check_fidelity_sample_matches(doc, element_sample) == []
    assert vle.check_fidelity_sample_matches(doc, oxide_sample) == []

    metadata_pin = copy.deepcopy(element_sample)
    metadata_pin["path"] = (
        "experiments[0].sample.metadata_note.state.value.Cu"
    )
    doc["fidelity_samples"] = [metadata_pin]
    metadata_errors = vle.validate_extract_document(
        doc,
        expected_source_id="fixture-source",
        pre_policy_ids=set(),
        check_fidelity_match=True,
        artifact_root=tmp_path,
    )
    assert any("metadata-only paths refused" in error for error in metadata_errors)

    doc["fidelity_samples"] = [element_sample, oxide_sample]
    with monkeypatch.context() as mutation:
        mutation.setattr(vle, "_path_is_initial_composition_evidence", lambda _: False)
        reverted_errors = vle.validate_extract_document(
            doc,
            expected_source_id="fixture-source",
            pre_policy_ids=set(),
            check_fidelity_match=True,
            artifact_root=tmp_path,
        )
    assert sum("metadata-only paths refused" in error for error in reverted_errors) == 2


def test_fidelity_sample_mutation_reds():
    """Prove the gate: mutate one extract value in memory → match test REDS.

    Pins must be independent literals (no YAML alias). Mutate the body without
    deepcopying samples — a co-mutated alias would keep the match green.
    """
    path = EXTRACTS / "kems-007-costa-2015.yaml"
    assert path.is_file(), "Costa owner extract required for mutation pin"
    doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    samples = doc.get("fidelity_samples") or []
    assert samples, "Costa owner extract must carry at least one fidelity sample"
    # Baseline green with independent (non-aliased) pins.
    assert vle.check_all_fidelity_samples_match(doc, label="costa-owner") == []
    # Prove samples do not share identity with body values.
    for i, s in enumerate(samples):
        exp = s.get("value") if "value" in s else s.get("draft_value")
        act = vle.resolve_fidelity_sample(doc, s)
        if isinstance(exp, (dict, list)):
            assert exp is not act, (
                f"sample[{i}] still shares identity with body — re-dump without aliases"
            )

    # Mutate the Fe alpha pin in the extract body (samples left untouched).
    target = next(
        obs for obs in doc["species"]["Fe"]["observations"]
        if obs.get("observation_id")
        == "costa_2015_fe_vaporization_coefficient_alpha_digitized"
    )
    original = copy.deepcopy(target["values"])
    target["values"]["points"][2]["alpha"] += 0.5

    errs = vle.check_all_fidelity_samples_match(doc, label="costa-owner-mutated")
    assert errs, (
        "mutation of pinned extract value must turn fidelity match RED; "
        f"original={original!r}"
    )
    assert any("mismatch" in e for e in errs), errs

    # Every Jones and Lange sample is independently mutation-sensitive.
    jones_path = EXTRACTS / "1997jonesthermo.yaml"
    jones_samples = load_cached_safe_yaml(
        jones_path.read_text(encoding="utf-8")
    ).get("fidelity_samples") or []
    assert jones_samples, "Jones extract must carry fidelity samples"
    for index, sample in enumerate(jones_samples):
        jones_doc = load_cached_safe_yaml(jones_path.read_text(encoding="utf-8"))
        assert vle.check_all_fidelity_samples_match(jones_doc, label="jones-owner") == []
        row = next(
            row
            for container in ("observations", "context")
            for row in jones_doc["species"][sample["species"]].get(container, [])
            if row.get("observation_id") == sample["observation_id"]
        )
        row["values"][sample["field"]] += 1
        errors = vle.check_all_fidelity_samples_match(
            jones_doc, label="jones-owner-mutated"
        )
        assert any(
            f"fidelity_samples[{index}]" in error and "mismatch" in error
            for error in errors
        ), errors

    lange_path = EXTRACTS / "ammin-76-904.yaml"
    lange_samples = load_cached_safe_yaml(
        lange_path.read_text(encoding="utf-8")
    ).get("fidelity_samples") or []
    assert len(lange_samples) >= 3, "Lange extract must carry table-spread samples"
    for index, sample in enumerate(lange_samples):
        lange_doc = load_cached_safe_yaml(lange_path.read_text(encoding="utf-8"))
        assert vle.check_all_fidelity_samples_match(lange_doc, label="lange-owner") == []
        resolved = vle.resolve_fidelity_sample(lange_doc, sample)
        if isinstance(resolved, list):
            resolved[0] += 1
        else:
            resolved["crystal"]["SiO2"]["value"] += 1
        errors = vle.check_all_fidelity_samples_match(
            lange_doc, label="lange-owner-mutated"
        )
        assert any(
            f"fidelity_samples[{index}]" in error and "mismatch" in error
            for error in errors
        ), errors


def test_shaw_surface_fidelity_mutation_reds():
    """Pin Shaw run and source claims; each reviewed reversal must turn red."""
    path = EXTRACTS / "shaw-2023-vacuum-thermal-sublimation-thesis.yaml"
    assert path.is_file()

    def assert_pins(candidate):
        assert vle.check_all_fidelity_samples_match(candidate, label="shaw-2023") == []
        expected_runs = [
            "blank-high-vacuum",
            "td1-nanophase-iron-oxide",
            "td2-nanophase-iron-oxide",
            "td3-ilmenite-concentrate",
            "td4-lms1-atmosphere",
            "td5-lms1",
            "td6-lms1",
            "td7-reacted-td6-feed",
        ]
        assert len(candidate["experiments"]) == 8
        assert [run["experiment_id"] for run in candidate["experiments"]] == expected_runs
        expected_result_runs = [
            ("shaw_2023_blank_results", "blank-high-vacuum"),
            ("shaw_2023_td1_results", "td1-nanophase-iron-oxide"),
            ("shaw_2023_td2_results", "td2-nanophase-iron-oxide"),
            ("shaw_2023_td3_results", "td3-ilmenite-concentrate"),
            ("shaw_2023_td4_results", "td4-lms1-atmosphere"),
            ("shaw_2023_td5_results", "td5-lms1"),
            ("shaw_2023_td6_results", "td6-lms1"),
            ("shaw_2023_td7_results", "td7-reacted-td6-feed"),
        ]
        results = [
            (row["observation_id"], row["experiment"])
            for species in candidate["species"].values()
            for row in species.get("context", [])
            if row.get("observation_id", "").endswith("_results")
        ]
        assert len(results) == 8
        assert sorted(results) == sorted(expected_result_runs)
        result_rows = {
            row["observation_id"]: row
            for species in candidate["species"].values()
            for row in species.get("context", [])
            if row.get("observation_id", "").endswith("_results")
        }
        vacuum_vent_reason = (
            "reactor_was_vented_to_atmospheric_pressure_before_removal_but_"
            "vent_gas_air_contact_and_duration_are_not_stated"
        )
        for result_id in (
            "shaw_2023_blank_results",
            "shaw_2023_td2_results",
            "shaw_2023_td3_results",
            "shaw_2023_td5_results",
            "shaw_2023_td6_results",
            "shaw_2023_td7_results",
        ):
            assert (
                result_rows[result_id]["values"]["saw_air_before_analysis"]["reason"]
                == vacuum_vent_reason
            )
        assert result_rows["shaw_2023_td1_results"]["values"]["saw_air_before_analysis"] == {
            "state": "unknown",
            "reason": "reactor_was_vented_slowly_to_atmospheric_pressure_via_vacuum_pump_before_sample_removal; post_test_air_contact_and_duration_not_reported",
        }
        assert result_rows["shaw_2023_td4_results"]["values"]["saw_air_before_analysis"] == {
            "state": "unknown",
            "reason": "TD4_ran_at_atmospheric_pressure_with_pump_detached_and_reactor_flange_open; post_test_air_contact_and_duration_not_reported",
        }
        td7_sample = candidate["experiments"][-1]["sample"]
        assert td7_sample["printed_composition"]["state"] == {
            "tag": "value",
            "value": "LMS-1",
        }
        assert td7_sample["form"]["state"] == {
            "tag": "value",
            "value": "Processed TD4",
        }
        for run in candidate["experiments"]:
            schedule = run["thermal_schedule"]
            assert schedule["total_duration_s"]["state"]["tag"] == "unknown"
            hold = schedule["setpoints_and_holds"][0]
            assert hold["hold_duration_s"]["state"]["tag"] == "value"
            assert hold["temperature_K"]["state"]["tag"] == "unknown"

        context = candidate["species"]["vacuum_reactor_blank"]["context"]
        blank_rows = [
            row for row in context
            if row.get("observation_id") == "shaw_2023_blank_results"
        ]
        assert blank_rows, "blank control context must survive YAML loading"
        blank = blank_rows[0]
        assert blank["values"]["deposit_location"] == "Reactor tube glass; general frosting"
        assert blank["values"]["sample_mass_loss"] == {
            "state": "unknown",
            "reason": "blank_test_had_no_sample",
        }
        assert "mass_loss" not in blank["values"]
        handling = next(
            row for row in context
            if row.get("observation_id") == "shaw_2023_ch8_sample_preparation"
        )["values"]
        assert handling["reactor_moved_from_furnace_below_C"] == 300
        assert "greater than 1000 C" in handling["high_temperature_definition"]
        inventory = next(
            row for row in context
            if row.get("observation_id") == "shaw_2023_ch8_deposit_surface_inventory"
        )["values"]["runs"]
        assert list(inventory) == ["blank", *expected_runs[1:]]
        assert all("exposure_and_handling" in run for run in inventory.values())
        td4_handling = inventory["td4-lms1-atmosphere"]["exposure_and_handling"]
        assert "pump was detached" in td4_handling["apparatus"]
        assert "flange was left open" in td4_handling["apparatus"]
        assert td4_handling["vacuum_pump_venting"]["state"] == "unknown"
        analysis_limits = next(
            row for row in context
            if row.get("observation_id") == "shaw_2023_ch8_deposit_surface_inventory"
        )["values"]["common_analysis_limitations"]
        assert "TD1 used a smear" in analysis_limits
        assert "TD4 had no SEM/EDS analysis" in analysis_limits
        assert inventory["td1-nanophase-iron-oxide"]["wall"]["qualification"] == (
            "Minor Zn, Ca, and P are presumed by the author to be outside contamination "
            "associated with the smear sampling; the swab method caused significantly more "
            "contamination than later fractured-glass analysis"
        )
        assert inventory["td3-ilmenite-concentrate"]["wall"]["author_identification"].startswith(
            "The thesis calls the structures “ZnO nano-rods”"
        )
        assert inventory["td5-lms1"]["wall"]["zone_findings"]["b"].startswith(
            "Consistent Na and Cl layer"
        )
        td5_a = inventory["td5-lms1"]["wall"]
        assert td5_a["band_level_composition"] == (
            "The initial deposition band (a) was composed predominantly of Na, P, and Cu."
        )
        assert td5_a["distinct_crystals"] == "Distinct crystals were composed of Na, P, and Mo."
        assert td5_a["band_level_composition_locator"]["published_page"] == 212
        assert td5_a["distinct_crystals_locator"]["published_page"] == 212
        assert inventory["td6-lms1"]["wall"]["zone_findings"]["a"] == (
            "Additional crystals were reported as composed of Na and O according to EDS."
        )
        assert inventory["td7-reacted-td6-feed"]["wall"]["scan_duration_min"] == 5

        for species in ("Fe", "Na", "K"):
            feed = candidate["species"][species]["context"][0]["values"]
            assert "Apollo #12022 feed system named in Table 7.5" in feed["inputs"]
            assert "selected Al2O3" not in feed["inputs"]
            assert "Apollo #12022" in feed["vapor_pressure_source"]

        zn = candidate["species"]["Ilmenite"]["context"][0]["values"]
        feed_assay = zn.get("feed_composition", {})
        assert feed_assay.get("Zn_wt_pct") == 0.028
        assert feed_assay.get("basis", "").startswith("feed-material XRF")
        assert zn.get("residue_composition", {}).get("state") == "unknown"

        visual_index = next(
            row for row in candidate["species"]["LMS-1"]["context"]
            if row.get("observation_id") == "shaw_2023_unextracted_ch7_ch8_visual_data_index"
        )
        assert "only material not extracted" in visual_index["units"]
        fig814 = next(
            fig for fig in visual_index["values"]["figures"] if fig["id"] == "8.14"
        )
        assert "Full SEM image not extracted" in fig814["note"]
        assert "summarized in the extract" in fig814["note"]

    doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    assert_pins(doc)

    # Four independent source-backed mutations requested by the confirm review.
    mutations = []

    candidate = copy.deepcopy(doc)
    candidate["experiments"] = [
        run for run in candidate["experiments"]
        if run["experiment_id"] != "td2-nanophase-iron-oxide"
    ]
    mutations.append(("TD2 deleted", candidate))

    candidate = copy.deepcopy(doc)
    candidate["species"]["FeO/Fe2O3"]["context"].pop(1)
    mutations.append(("TD2 results context deleted", candidate))

    candidate = copy.deepcopy(doc)
    candidate["experiments"][-1]["sample"]["printed_composition"]["state"]["value"] = "Processed TD4"
    mutations.append(("TD7 feed material merged into feed form", candidate))

    candidate = copy.deepcopy(doc)
    candidate["experiments"][1]["thermal_schedule"]["total_duration_s"]["state"] = {
        "tag": "value",
        "value": {"kind": "point", "point": "6480"},
    }
    mutations.append(("numeric total duration restored", candidate))

    candidate = copy.deepcopy(doc)
    candidate["species"]["Na"]["context"][0]["values"]["inputs"] = (
        "FactSage pressure from the selected Al2O3-CaO-Na2O system"
    )
    mutations.append(("Na attributed to wrong feed system", candidate))

    candidate = copy.deepcopy(doc)
    zn = candidate["species"]["Ilmenite"]["context"][0]["values"]
    zn["residue_composition"] = zn.pop("feed_composition")
    mutations.append(("Zn feed assay moved to residue", candidate))

    for label, candidate in mutations:
        try:
            assert_pins(candidate)
        except AssertionError:
            continue
        raise AssertionError(f"{label} mutation survived the Shaw regression pins")

    inventory_record = next(
        row for row in doc["species"]["vacuum_reactor_blank"]["context"]
        if row.get("observation_id") == "shaw_2023_ch8_deposit_surface_inventory"
    )
    inventory_record["values"]["runs"]["td7-reacted-td6-feed"]["wall"]["scan_duration_min"] = 4
    with pytest.raises(AssertionError):
        assert_pins(doc)

    doc = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
    doc["species"]["vacuum_reactor_blank"]["context"] = [
        row for row in doc["species"]["vacuum_reactor_blank"]["context"]
        if row.get("observation_id") != "shaw_2023_blank_results"
    ]
    with pytest.raises(AssertionError):
        assert_pins(doc)


def test_costa_fe_summary_key_is_retired_to_owner_series():
    secondary = load_cached_safe_yaml(
        (EXTRACTS / "costa-jacobson-2015.yaml").read_text(encoding="utf-8")
    )
    owner = load_cached_safe_yaml(
        (EXTRACTS / "kems-007-costa-2015.yaml").read_text(encoding="utf-8")
    )
    retired_key, owner_key = next(iter(RETIRED_DUPLICATE_OBSERVATION_ALIASES.items()))
    retired_source, retired_observation = retired_key.split("::", 1)
    owner_source, owner_observation = owner_key.split("::", 1)
    secondary_rows = secondary["species"].get("Fe", {}).get("observations", [])
    assert retired_source == secondary["source_id"]
    assert all(row.get("observation_id") != retired_observation for row in secondary_rows)
    assert secondary["species"]["SiO"]["observations"]
    assert owner_source == owner["source_id"]
    owner_row = next(
        row for row in owner["species"]["Fe"]["observations"]
        if row.get("observation_id") == owner_observation
    )
    assert [point["alpha"] for point in owner_row["values"]["points"]] == [
        0.016269, 0.015517, 0.01978, 0.011505, 0.013045
    ]


def test_fidelity_resolve_structured_series_index():
    """Structured sample with index resolves a series point."""
    doc = _minimal_extract()
    doc["species"]["Fe"]["observations"][0] = {
        "observation_id": "fe_psat",
        "type": "psat_series",
        "locator": {"table": "2"},
        "units": "Pa",
        "values": [
            {"T_K": 1700.0, "P_Pa": 1.0},
            {"T_K": 1800.0, "P_Pa": 10.0},
        ],
    }
    sample = {
        "species": "Fe",
        "observation_id": "fe_psat",
        "observable": "psat_series",
        "index": 1,
        "field": "P_Pa",
        "value": 10.0,
        "locator": {"table": "2"},
    }
    assert vle.resolve_fidelity_sample(doc, sample) == pytest.approx(10.0)
    sample_t = {
        "species": "Fe",
        "observation_id": "fe_psat",
        "T_K": 1700.0,
        "field": "P_Pa",
        "value": 1.0,
        "locator": {"table": "2"},
    }
    assert vle.resolve_fidelity_sample(doc, sample_t) == pytest.approx(1.0)
    assert vle.check_fidelity_sample_matches(doc, sample_t) == []


def test_singleton_series_disagreement_is_none():
    """Null-hypothesis (P1): 157 singleton groups received non-null dex."""
    # Build a one-observation group and ensure dex is None
    extracts = [
        {
            "source_id": "only-src",
            "species": {
                "Fe": {
                    "observations": [
                        {
                            "observation_id": "one",
                            "type": "alpha",
                            "regime": "langmuir_free_evaporation",
                            "units": "dimensionless",
                            "values": {"alpha": 0.24},
                            "uncertainty": {"note": "x"},
                        }
                    ]
                }
            },
        }
    ]
    view = em.build_by_species(extracts, source_priority={"alpha": ["only-src"]})
    g = view["species"]["Fe"]["observable_groups"][0]
    assert g["disagreement_dex"] is None


def test_printed_experiment_bench_links_carry_locator(tmp_path: Path):
    """Experiment.bench_id is the printed cell assignment, with its locator.

    A sole typed bench is not enough: Hastie Table 2 and Allibert EMF stay
    unlinked because those rows are not the printed cell experiment.
    """
    from tests.battery.test_migrate import _migrate_real_extract

    def experiment_named(result, local):
        rows = [
            item
            for item in result.experiments.values()
            if item.experiment_id.endswith("::experiment::" + local)
        ]
        assert len(rows) == 1, local
        return rows[0]

    def observations_named(result, local):
        rows = [
            item
            for item in result.observations.values()
            if local in item.observation_id.split("::")
        ]
        assert rows, local
        return rows

    linked = (
        (
            "kems-053-stolyarova-1991.yaml",
            "stolyarova-1991-w-cell",
            "stolyarova-kems",
            "Samples evaporated from tungsten effusion cells.",
            "stolyarova_1991_ca_partial_pressure_1993k_complete_evaporation",
        ),
        (
            "kems-051-allibert-1981.yaml",
            "allibert-1981-mo-kems",
            "allibert-1981-kems",
            "Six effusion cells were drilled in a molybdenum block.",
            "allibert_1981_table2_cao_activity_kems",
        ),
        (
            "kems-020-hastie-1981-nbsir.yaml",
            "hastie-1981-pt-kms",
            "hastie-1981-kms",
            "KMS data with Pt-cell orifice diameter of 0.34 mm.",
            None,
        ),
        (
            "metsoc-2019-6005.yaml",
            "shornikov-2019-mo-kems",
            "shornikov-yakovlev-2019-kems",
            "Method section identifies a Knudsen molybdenum effusion cell.",
            "shornikov_yakovlev_2019_metsoc6005_perovskite_delta_fH",
        ),
        (
            "bencze-yazhenskikh-2016.yaml",
            "bencze-2016-ir-kems",
            "bencze-2016-supplement-kems",
            "there is a thin graphite coating on the inner surface of the lid of the iridium cell",
            "bencze_2016_table_s1_na_all_subsamples",
        ),
    )
    for filename, exp_local, bench_local, quote, obs_local in linked:
        result = _migrate_real_extract(tmp_path / Path(filename).stem, filename)
        experiment = experiment_named(result, exp_local)
        assert experiment.bench_id is not None
        assert experiment.bench_id.endswith("::bench::" + bench_local)
        assert experiment.locator is not None
        assert quote in (experiment.locator.note or "")
        assert experiment.bench_id in result.benches
        if obs_local is not None:
            for observation in observations_named(result, obs_local):
                assert observation.experiment_id == experiment.experiment_id

    hastie_extract = yaml.safe_load(
        (EXTRACTS / "kems-020-hastie-1981-nbsir.yaml").read_text(encoding="utf-8")
    )
    orifice_id = "hastie_1981_k2_slag_orifice_0p34mm_quoted_20260906"
    assert all(
        row.get("observation_id") != orifice_id
        for species in hastie_extract["species"].values()
        for row in species.get("observations", ())
    )
    orifice = hastie_extract["source_metadata"]["effusion_orifice"]
    assert orifice["diameter_mm"] == 0.34
    assert "0.34 mm" in orifice["quote"]

    gamma_id = "hastie_1981_fig11_k1_slag_k2o_gamma_digitized_quoted_20260906"
    assert gamma_id in {
        row["observation_id"]
        for row in hastie_extract["species"]["K2O"].get("context", ())
    }
    assert gamma_id not in {
        row["observation_id"]
        for row in hastie_extract["species"]["K"].get("context", ())
    }

    hastie = _migrate_real_extract(tmp_path / "hastie-unlinked", "kems-020-hastie-1981-nbsir.yaml")
    table2 = observations_named(hastie, "hastie_1981_table2_k_logP_coefficients")
    table2_experiment = hastie.experiments[table2[0].experiment_id]
    assert table2_experiment.bench_id is not None
    assert table2_experiment.bench_id.endswith("::bench::hastie-1981-tms")
    assert table2_experiment.experiment_id.endswith("::experiment::hastie-1981-pt-tms")
    tms_bench = hastie.benches[table2_experiment.bench_id]
    assert tms_bench.cell_material_and_liner is not None
    assert tms_bench.cell_material_and_liner.state.is_value
    assert (
        tms_bench.cell_material_and_liner.state.value
        == "platinum TMS reactor (boat, carrier, probe)"
    )
    nacl = observations_named(hastie, "hastie_1981_nacl_liquid_logP_prose")
    assert nacl
    assert nacl[0].experiment_id == table2_experiment.experiment_id
    allibert = _migrate_real_extract(tmp_path, "kems-051-allibert-1981.yaml")
    emf = observations_named(allibert, "allibert_1981_table3_emf_solid_cells")
    mo = experiment_named(allibert, "allibert-1981-mo-kems")
    assert all(item.experiment_id != mo.experiment_id for item in emf)
    assert allibert.experiments[emf[0].experiment_id].bench_id is None


def test_shornikov_kems_methods_migrate_with_typed_unverified_regime(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import Quantity, RefusalReason
    from simulator.battery.validity import run_validity_gates
    from tests.battery.test_migrate import _migrate_real_extract

    cases = (
        (
            "shornikov-2008-mgo-aluminosilicate-melts.yaml",
            "shornikov-archakov-2001-kems",
            "Mass-spectrometric Knudsen effusion measurements, as attributed in the paper.",
            17,
        ),
        (
            "shornikov-2011-cao-mgo-alumina-melts.yaml",
            "shornikov_2011_figure1_series1_allibert_1979",
            "mass-spectrometric Knudsen effusion method",
            15,
        ),
    )
    for filename, local_id, prior_method, expected_measurements in cases:
        source = EXTRACTS / filename
        extract = battery_migrate.load_yaml(source)
        declaration = next(
            item for item in extract["experiments"]
            if item["experiment_id"] == local_id
        )
        assert declaration["method"] == "knudsen_effusion"

        migrated = _migrate_real_extract(
            tmp_path / f"{source.stem}-current", filename, extract_doc=extract
        )
        experiment = next(
            item for item in migrated.experiments.values()
            if item.experiment_id.endswith(f"::experiment::{local_id}")
        )
        assert experiment.method.is_value
        assert experiment.method.value.value == "knudsen_effusion"
        assert experiment.pressure_environment.regime.regime_class.is_value
        assert (
            experiment.pressure_environment.regime.regime_class.value.value
            == "molecular"
        )
        assert experiment.pressure_environment.total_pressure_Pa.state.is_unknown
        knudsen_number = experiment.pressure_environment.regime.knudsen_number_orifice
        assert knudsen_number is not None and knudsen_number.state.is_unknown

        measurements = [
            item for item in migrated.observations.values()
            if item.experiment_id == experiment.experiment_id
            and item.identity.quantity.is_value
            and item.identity.quantity.value in {
                Quantity.ACTIVITY,
                Quantity.ACTIVITY_COEFFICIENT,
            }
        ]
        assert len(measurements) == expected_measurements
        gates = [run_validity_gates(experiment, item) for item in measurements]
        assert all(
            not gate.passed
            and gate.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
            for gate in gates
        )

        mutated = copy.deepcopy(extract)
        next(
            item for item in mutated["experiments"]
            if item["experiment_id"] == local_id
        )["method"] = prior_method
        mutant_migration = _migrate_real_extract(
            tmp_path / f"{source.stem}-mutated",
            filename,
            extract_doc=mutated,
        )
        mutant_experiment = next(
            item for item in mutant_migration.experiments.values()
            if item.experiment_id.endswith(f"::experiment::{local_id}")
        )
        assert mutant_experiment.method.is_unknown


def test_shornikov_and_demaria_printed_cell_materials_reach_observations(
    tmp_path: Path,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract
    from simulator.battery.score import _bench_for_score
    from simulator.battery.source_oxygen import (
        SourceOxygenCondition,
        resolve_source_oxygen,
    )

    cases = (
        (
            "shornikov-1997-diopside-vaporization.yaml",
            "shornikov-1997-diopside-kems",
            "shornikov-1997-mo-kems",
            ("Mo",),
            "molybdenum cells",
            174,
            "shornikov_1997_ca_pressure_table1",
            "orifice_to_sample_area_ratio",
            "bound",
            "0.0025",
        ),
        (
            "kems-022-demaria-1971.yaml",
            "demaria-1971-main-kems",
            "demaria-1971-re-kems",
            ("Re",),
            "rhenium containers having a knife-edge effusion hole 2.3 mm in diameter",
            1368,
            "demaria_1971_al2o_psat_table4",
            "orifice_diameter_m",
            "point",
            "0.0023",
        ),
    )
    for (
        filename,
        experiment_local,
        bench_local,
        expected,
        quote,
        page,
        obs_local,
        geometry_field,
        geometry_kind,
        geometry_value,
    ) in cases:
        result = _migrate_real_extract(tmp_path / Path(filename).stem, filename)
        experiment = next(
            item
            for item in result.experiments.values()
            if item.experiment_id.endswith(f"::experiment::{experiment_local}")
        )
        assert experiment.bench_id is not None
        assert experiment.bench_id.endswith(f"::bench::{bench_local}")
        bench = result.benches[experiment.bench_id]
        assert bench.cell_materials is not None
        assert tuple(item.state.value.value for item in bench.cell_materials) == expected
        assert all(item.locator is not None for item in bench.cell_materials)
        assert all(item.locator.published_page == page for item in bench.cell_materials)
        assert all(quote in item.locator.paragraph for item in bench.cell_materials)
        assert bench.geometry is not None
        geometry = getattr(bench.geometry, geometry_field)
        assert geometry is not None and geometry.locator is not None
        assert geometry.locator.published_page == page
        assert geometry.state.value.kind.value == geometry_kind
        assert str(
            geometry.state.value.bound_value
            if geometry_kind == "bound"
            else geometry.state.value.point
        ) == geometry_value
        observations = [
            item
            for item in result.observations.values()
            if obs_local in item.observation_id.split("::")
        ]
        assert observations
        assert all(item.experiment_id == experiment.experiment_id for item in observations)

        if filename == "kems-022-demaria-1971.yaml":
            atomic_oxygen = [
                item
                for item in result.observations.values()
                if "demaria_1971_o_atomic_psat_table5" in item.observation_id.split("::")
            ]
            assert atomic_oxygen
            assert all(item.experiment_id == experiment.experiment_id for item in atomic_oxygen)
            conditions = [
                (
                    item,
                    resolve_source_oxygen(
                        item,
                        result.observations.values(),
                        _bench_for_score(experiment, result.benches),
                    ),
                )
                for item in observations
            ]
            matched = [
                (item, condition)
                for item, condition in conditions
                if isinstance(condition, SourceOxygenCondition)
            ]
            assert len(matched) == 10
            assert len(conditions) - len(matched) == 4
            assert all(
                any(
                    "demaria_1971_o_atomic_psat_table5" in used
                    for used in condition.used_observations
                )
                for _item, condition in matched
            )
            pinned = next(
                condition
                for item, condition in matched
                if item.identity.temperature_K.is_value
                and item.identity.temperature_K.value == Decimal("2060")
            )
            assert pinned.observation.identity.species.formula == "O2"

            al_o = [
                item
                for item in result.observations.values()
                if "demaria_1971_alo_psat_table4" in item.observation_id.split("::")
            ]
            assert len(al_o) == 6
            assert all(item.experiment_id == experiment.experiment_id for item in al_o)
            al_o_conditions = [
                (
                    item,
                    resolve_source_oxygen(
                        item,
                        result.observations.values(),
                        _bench_for_score(experiment, result.benches),
                    ),
                )
                for item in al_o
            ]
            assert all(
                isinstance(condition, SourceOxygenCondition)
                for _item, condition in al_o_conditions
            )
            al_o_2320 = next(
                condition
                for item, condition in al_o_conditions
                if item.identity.temperature_K.is_value
                and item.identity.temperature_K.value == Decimal("2320")
            )
            assert al_o_2320.observation.identity.species.formula == "O2"
            assert al_o_2320.observation.value.point == Decimal("0.008780430613159444")
            used_atomic_oxygen = next(
                item
                for item in atomic_oxygen
                if item.observation_id in al_o_2320.used_observations
                and item.identity.temperature_K.is_value
                and item.identity.temperature_K.value == Decimal("2320")
            )
            assert ":row=12065" in used_atomic_oxygen.observation_id

            aluminum_figure = [
                item
                for item in result.observations.values()
                if "demaria_1971_al_monatomic_figure7" in item.observation_id.split("::")
            ]
            assert aluminum_figure
            assert all(item.experiment_id == experiment.experiment_id for item in aluminum_figure)

def test_offer10_extract_locators_use_physical_pdf_pages() -> None:
    source_ids = (
        "sesko-2022-tum-thesis",
        "sutherland-2025-mare-simulant-volatile-loss",
        "ewing-1963-sodium-potassium-properties",
        "suzuki-2026-vacuum-oxygen-extraction",
        "mamiya-2000-sio-disproportionation",
    )

    def walk(value):
        if isinstance(value, dict):
            if "page" in value or "pdf_page_index" in value:
                assert value["page"] == value["pdf_page_index"] + 1
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    for source_id in source_ids:
        document = yaml.safe_load((EXTRACTS / f"{source_id}.yaml").read_text())
        walk(document)

    ewing = yaml.safe_load(
        (EXTRACTS / "ewing-1963-sodium-potassium-properties.yaml").read_text()
    )
    assert ewing["fidelity_samples"][0]["locator"] == {
        "page": 12,
        "published_page": 7,
        "pdf_page_index": 11,
        "figure": "6",
    }


def test_crown4_high_temperature_figure_reads_migrate_with_composition() -> None:
    from simulator.battery.identity import quantity_token

    files = {
        "shornikov-1997-cao-alumina-vapor": {
            "path": EXTRACTS / "shornikov-1997-cao-alumina-vapor.yaml",
            "groups": {
                "shornikov_1997_cao_fig1_series3_sulfide_1773k": 7,
                "shornikov_1997_cao_fig1_series4_sulfide_1873k": 6,
                "shornikov_1997_cao_fig1_series5_emf_1773k": 5,
            },
        },
        "shornikov-2007-cao-aluminosilicate-melts": {
            "path": EXTRACTS / "shornikov-2007-cao-aluminosilicate-melts.yaml",
            "groups": {
                "shornikov_2007_figure1_cao_activity_prior_markers": 11,
                "shornikov_2007_figure1_al2o3_activity_prior_markers": 10,
                "shornikov_2007_figure1_sio2_activity_prior_markers": 10,
            },
        },
        "shornikov-2001-mgalumina-silica-vaporization": {
            "path": EXTRACTS / "shornikov-2001-mgalumina-silica-vaporization.yaml",
            "groups": {
                "shornikov_2001_f2_mgo_ma_s_2050k": 6,
                "shornikov_2001_f2_al2o3_ma_s_2050k": 5,
                "shornikov_2001_f2_sio2_ma_s_2050k": 5,
            },
        },
    }
    documents = {
        source_id: yaml.load(
            source["path"].read_text(), Loader=_DuplicateRejectingLoader
        )
        for source_id, source in files.items()
    }
    audit = (EXTRACTS / "crown4-1018-figure-read-audit.md").read_text()

    def assert_literal_pin(
        source_id: str,
        observation_id: str,
        read_id: str,
        t_k: str,
        activity: float,
        pixels: tuple[str, str],
    ) -> None:
        points = next(
            observation["values"]["points"]
            for species in documents[source_id]["species"].values()
            for observation in species.get("observations", [])
            if observation["observation_id"] == observation_id
        )
        point = next(row for row in points if row["audit_read_id"] == read_id)
        note = point["point_conditions"]["composition"]["locator"]["note"]
        assert point["T_K"] == t_k
        assert point["activity"] == pytest.approx(activity)
        assert "pixel reads" in note
        for pixel in pixels:
            assert pixel in note

    # Literal T, activity and both pixel reads. These are not taken from the
    # audit file, so editing the YAML and the audit together still fails.
    assert_literal_pin(
        "shornikov-1997-cao-alumina-vapor",
        "shornikov_1997_cao_fig1_series5_emf_1773k",
        "shornikov_1997_cao_fig1_series5_emf_1773k-01",
        "1773",
        0.0057,
        ("(675.55,1619.08)", "(675.50,1620.00)"),
    )
    assert_literal_pin(
        "shornikov-2007-cao-aluminosilicate-melts",
        "shornikov_2007_figure1_al2o3_activity_prior_markers",
        "shornikov_2007_figure1_al2o3_activity_prior_markers-04",
        "2033",
        0.23,
        ("(1755.75,857.75)", "(1755.75,857.76)"),
    )
    assert_literal_pin(
        "shornikov-2001-mgalumina-silica-vaporization",
        "shornikov_2001_f2_mgo_ma_s_2050k",
        "shornikov_2001_f2_mgo_ma_s_2050k-03",
        "2050",
        0.18,
        ("(5747.25,1191.50)", "(5749.09,1192.49)"),
    )

    # The source text prints these six binary compositions; they are not
    # inferred from the curve.
    printed_x = [
        point["SiO2_mole_percent_as_printed"]
        for point in documents[
            "shornikov-2001-mgalumina-silica-vaporization"
        ]["species"]["MgO"]["observations"][0]["values"]["points"]
    ]
    assert printed_x == ["0.00", "18.18", "52.21", "55.56", "64.89", "74.69"]

    total_digitized = 0
    for source_id, source in files.items():
        document = documents[source_id]
        expected_count = sum(source["groups"].values())
        marker_observations = {
            row["observation_id"]: row
            for species in document["species"].values()
            for row in species.get("observations", [])
            if row["observation_id"] in source["groups"]
        }
        assert set(marker_observations) == set(source["groups"])
        assert {
            observation_id: len(row["values"]["points"])
            for observation_id, row in marker_observations.items()
        } == source["groups"]
        assert sum(source["groups"].values()) == expected_count
        total_digitized += expected_count

        migrator = battery_migrate.Migrator(root=REPO_ROOT, index={}, aliases={})
        migrator._migrate_extract(source["path"])
        migrator.finalize()
        migrated = [
            row for row in migrator.result.observations.values()
            if row.source_id == source_id
            and any(group_id in row.observation_id for group_id in source["groups"])
        ]
        assert len(migrated) == expected_count
        assert not [
            issue for issue in migrator.result.validation.hard_issues
            if source_id in issue.path
        ]
        for observation in migrated:
            assert observation.value.kind.value == "point"
            assert quantity_token(observation.identity).value == "activity"
            assert observation.identity.temperature_K.is_value
            composition = observation.point_conditions["composition"]
            assert composition.state.is_value
            assert composition.state.value.amount_basis.value == "mole_fraction"
            assert composition.locator.figure is not None

    assert total_digitized == 65

    stolyarova = yaml.load(
        (EXTRACTS / "stolyarova-1995-cao-alumina-kems.yaml").read_text(),
        Loader=_DuplicateRejectingLoader,
    )
    cross_reference = stolyarova["species"]["CaO"]["observations"][0][
        "locator"
    ]["note"]
    assert "stored once in shornikov-1997-cao-alumina-vapor.yaml" in cross_reference

    unmarked_curve = documents["shornikov-1997-cao-alumina-vapor"][
        "species"
    ]["CaO"]["observations"][0]
    assert unmarked_curve["values"]["quantity"] == "activity"
    assert unmarked_curve["values"]["activity"] is None
    assert "unmarked curve" in unmarked_curve["values"]["reason"]

    ternary = documents["shornikov-2007-cao-aluminosilicate-melts"]
    for species, observation_id in (
        ("CaO", "shornikov_2007_figure1_cao_activity_calculated_curve"),
        ("Al2O3", "shornikov_2007_figure1_al2o3_activity_calculated_curve"),
        ("SiO2", "shornikov_2007_figure1_sio2_activity_calculated_curve"),
    ):
        curve = next(
            row for row in ternary["species"][species]["observations"]
            if row["observation_id"] == observation_id
        )
        assert curve["values"]["quantity"] == "activity"
        assert curve["values"]["activity"] is None
        assert "points" not in curve["values"]

    gibbs = next(
        row
        for row in documents[
            "shornikov-2001-mgalumina-silica-vaporization"
        ]["species"]["SiO2"]["observations"]
        if row["observation_id"] == "shornikov_2001_f3_ma_s_2050k"
    )
    assert gibbs["values"]["quantity"] == "delta_fG"
    assert gibbs["values"]["delta_fG_kJ_mol"] is None
    assert "ΔfG/RT=-1.3, T=2050 K" in gibbs["locator"]["note"]
    assert "no quantity token for dimensionless ΔfG/RT" in audit

    mutated = copy.deepcopy(
        documents["shornikov-1997-cao-alumina-vapor"]
    )
    series5 = next(
        row for row in mutated["species"]["CaO"]["observations"]
        if row["observation_id"] == "shornikov_1997_cao_fig1_series5_emf_1773k"
    )
    series5["values"]["points"][0]["activity"] = 0.99
    series5["values"]["points"][0]["point_conditions"]["composition"]["locator"][
        "note"
    ] = series5["values"]["points"][0]["point_conditions"]["composition"]["locator"][
        "note"
    ].replace("(675.55,1619.08)", "(1.00,1.00)")
    original = documents["shornikov-1997-cao-alumina-vapor"]
    documents["shornikov-1997-cao-alumina-vapor"] = mutated
    with pytest.raises(AssertionError):
        assert_literal_pin(
            "shornikov-1997-cao-alumina-vapor",
            "shornikov_1997_cao_fig1_series5_emf_1773k",
            "shornikov_1997_cao_fig1_series5_emf_1773k-01",
            "1773",
            0.0057,
            ("(675.55,1619.08)", "(675.50,1620.00)"),
        )
    documents["shornikov-1997-cao-alumina-vapor"] = original


def test_yakovleva_2022_table1_context_survives_migration(tmp_path):
    """Printed starting compositions remain unscored context, pinned to Table 1."""
    from tests.battery.test_migrate import _migrate_real_extract

    result = _migrate_real_extract(
        tmp_path, "yakovleva-2022-alkali-chondrule-evaporation.yaml"
    )
    assert not result.observations
    assert not result.validation.issues
    (rows,) = result.context_by_work.values()
    assert len(rows) == 6  # five composition columns plus figure-candidate note
    compositions = rows[:5]
    assert [row["locator"] for row in compositions] == [
        {"published_page": 402, "table": "1"}
    ] * 5
    assert [row["values"]["sample_label"] for row in compositions] == [
        "Composition 1 (IIAB1)",
        "Composition 2 (IIAB2)",
        "Composition 3 (granite)",
        "Composition 4 (basalt)",
        "Composition 5 (pyroxene chondrules of the Saratov chondrite)",
    ]
    # Exact printed cells checked on the PDF page render, published p. 402.
    assert compositions[0]["values"]["SiO2"] == "59.9"
    assert compositions[1]["values"]["MgO"] == "27.9"
    assert compositions[1]["values"]["Na2O"] == "1.8"
    assert compositions[2]["values"]["MgO"] == "0.5"
    assert compositions[2]["values"]["FeO"] == "–"
    assert compositions[3]["values"]["TiO2"] == "6.0"
    assert compositions[4]["values"]["K2O"] == "0.4"
    assert all(
        row["values"]["table_footnote"]
        == "Analytical results are rounded and normalized to 100 wt %."
        for row in compositions
    )


@pytest.mark.parametrize(
    ("source_id", "migrated_observation_id", "printed_identity"),
    (
        (
            "1997jonesthermo",
            "1997jonesthermo::jones_1997_mn_vapour_pressure_tabulation",
            'Jones, R. T. (1997), "Thermodynamics and its applications – an overview", SAIMM Pyrometallurgy School, Mintek, Randburg, 20–21 May 1997.',
        ),
        (
            "ammin-73-470-oneill-1988",
            "ammin-73-470-oneill-1988::oneill_1988_cu2o_janaf_compilation_fit",
            "JANAF thermochemical tables, Chase et al. (1982), values assessed primarily from Mah et al. (1967)",
        ),
        (
            "arxiv-1602-00658-fegley-rock-steam-solubility",
            "arxiv-1602-00658-fegley-rock-steam-solubility::fegley_2016_table_3_compilation",
            "Palme and O'Neill (2014)",
        ),
        (
            "berman-1988-internally-consistent-mineral-thermodynamic-data",
            "berman-1988-internally-consistent-mineral-thermodynamic-data::berman1988_akermanite_delta_fG::T=298.15:h=fc5697a85fa6",
            "Berman, R. G. (1988), Thermodynamic data for minerals, Journal of Petrology, 29(2), 445-522.",
        ),
        (
            "burcat-third-millennium",
            "burcat-third-millennium::burcat_2005_table1_C_gas",
            'Burcat, A. & Ruscic, B. (2005), "Third Millennium Ideal Gas and Condensed Phase Thermochemical Database for Combustion with Updates from Active Thermochemical Tables", ANL-05/20, TAE 960.',
        ),
        (
            "fegley-2016-rock-steam-solubility",
            "fegley-2016-rock-steam-solubility::fegley_2016_table3_bse_composition::rows:h=3547f3dd9048",
            "Palme & O'Neill (2014)",
        ),
        (
            "fegley-2016-rock-steam-solubility",
            "fegley-2016-rock-steam-solubility::fegley_2016_table2_continental_crust_composition::rows:h=a57975b5d50a",
            "Wedepohl (1995)",
        ),
        (
            "hashimoto-nakano-2021-bubbles-to-chondrites-ii",
            "hashimoto-nakano-2021-bubbles-to-chondrites-ii::hashimoto_2021_table1_silicate_compositions",
            "Jarosewich (1990, table 5); Jarosewich (1990, table 2); Lodders (2003, table 1 and 3); Yanai et al. (1995); Ikeda and Takeda 1979; Kimura et al. 1979; Fujimaki et al. 1981; Nagahara 1981; Ikeda 1983; Kimura 1983; Ikeda (1983); Ikeda (1980); Hezel and Palme (2010); Ikeda (1982)",
        ),
        (
            "holzheid-1997-feo-nio-coo-activity-metal-saturated",
            "holzheid-1997-feo-nio-coo-activity-metal-saturated::holzheid_1997_abstract_experimental_ranges",
            'Holzheid, A., Palme, H. & Chakraborty, S. (1997), "The activities of NiO, CoO and FeO in silicate melts", Chemical Geology 139, 21-38.',
        ),
        (
            "itoh-hino-banya-1997-mg-deoxidation",
            "itoh-hino-banya-1997-mg-deoxidation::itoh_hino_banya_1997_table1_prior_parameters",
            "Yavoiskii et al.; Nadif and Gatellier; Turkdogan; Inoue and Suito; Kulikov; Gorobetz (references 6–11)",
        ),
        (
            "lpi-compendium-15013",
            "lpi-compendium-15013::lpi_15013_table1_major_oxide_composition",
            "Meyer, C. (2010), Lunar Sample Compendium entry 15013, Lunar and Planetary Institute/NASA.",
        ),
    ),
)
def test_compilation_assessed_rows_migrate_printed_identity(
    source_id: str,
    migrated_observation_id: str,
    printed_identity: str,
) -> None:
    source = EXTRACTS / f"{source_id}.yaml"
    migrator = battery_factories.migrate_one_extract(REPO_ROOT, source)
    migrated = migrator.result.observations[migrated_observation_id]
    assert migrated.evidence.attribution == printed_identity


@pytest.mark.parametrize(
    ("source_id", "migrated_observation_id", "printed_identity"),
    (
        (
            "lpi-compendium-62231",
            "lpi-compendium-62231::lpi_2010_62231_table1_chemistry::rows:row=62231:h=aba4d5c66446",
            "Meyer, C. (2010), Lunar Sample Compendium: 62231 and 62241 Soils, Apollo 16 station 2.",
        ),
        (
            "lpi-compendium-65701",
            "lpi-compendium-65701::lpi_compendium_65701_chemical_composition_table::rows:h=1917b21f2ca4",
            "Meyer, C. (2010), Lunar Sample Compendium: 65701, Lunar and Planetary Institute.",
        ),
        (
            "pedley-marshall-1983-gaseous-monoxides",
            "pedley-marshall-1983-gaseous-monoxides::pedley_marshall_1983_table_4_assessed_formation_enthalpies::rows:row=ago:h=66c3f8529598",
            "Pedley, J. B. & Marshall, E. M. (1983). Thermochemical data for gaseous monoxides. J. Phys. Chem. Ref. Data 12, 967–1031",
        ),
        (
            "robie-hemingway-wilson-1980-usgs-of-80-908",
            "robie-hemingway-wilson-1980-usgs-of-80-908::t1101_robie1980_ca2sio4_alpha_summary_29815_absent",
            "Robie, R. A., Hemingway, B. S., and Wilson, W. H. (1980), Thermodynamic properties of minerals and related substances at 298.15 K and 1 bar pressure and at higher temperatures, U.S. Geological Survey Open-File Report 80-908.",
        ),
        (
            "ta-yamanaka-1997-metsoc",
            "ta-yamanaka-1997-metsoc::yamanaka_1997_na_compiled_thermodynamic_inputs",
            "Rego et al. (1985), Metallurgical Transactions 16B:313-323; Chase et al. (1985), JANAF Thermochemical Tables, 3rd ed., p. 1577",
        ),
        (
            "usgs-lunar-sourcebook-tab8-1",
            "usgs-lunar-sourcebook-tab8-1::usgs_tab8_1_apollo11_mbas",
            'Lunar Sourcebook, Chapter 8, Table A8.1, "Statistical data for concentrations of major elements" (TAB8_1R.DOC; USGS Lunar Consortium copy)',
        ),
        (
            "usgs-lunar-sourcebook-tab8-4",
            "usgs-lunar-sourcebook-tab8-4::usgs_tab8_4_apollo11_mbas::rows:h=6fb5a587202c",
            'Lunar Sourcebook, Chapter 8, Table A8.4, "Statistical summary of the database for concentrations of frequently determined siderophile elements in mare basalts (MBAS) and in soils and regolith breccias (S&RB)" (TAB8_4R.DOC; USGS Lunar Consortium copy)',
        ),
        (
            "visscher-fegley-2013-debris-disks",
            "visscher-fegley-2013-debris-disks::visscher_2013_table1_bulk_silicate_compositions",
            "Palme and O'Neill 2003; O'Neill 1991; Lodders 2000; Lodders and Fegley 2011; Warren and Kallemeyn 1990; Warren et al. 1995; Mittlefehldt et al. 2002; Ringwood 1960; Vdovykin 1970; Wiik 1972; Jarosewich 1990; Klock et al. 1998",
        ),
    ),
)
def test_compilation_assessed_rows_migrate_printed_identity_second_batch(
    source_id: str,
    migrated_observation_id: str,
    printed_identity: str,
) -> None:
    source = EXTRACTS / f"{source_id}.yaml"
    migrator = battery_factories.migrate_one_extract(REPO_ROOT, source)
    migrated = migrator.result.observations[migrated_observation_id]
    assert migrated.evidence.attribution == printed_identity


def test_celsius_temperature_from_observation_point_conditions_reaches_identity(
    tmp_path: Path,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract

    name = "holzheid-lodders-2001-copper-solubility.yaml"
    source = yaml.safe_load((EXTRACTS / name).read_text())
    source_row = next(
        row
        for row in source["species"]["CuO0.5"]["observations"]
        if row["observation_id"] == "hl01_g_cuo05_fe0_s0"
    )
    source_row["values"].pop("T_C")
    result = _migrate_real_extract(tmp_path, name, extract_doc=source)
    observation = next(
        row
        for row in result.observations.values()
        if row.observation_id.endswith("::hl01_g_cuo05_fe0_s0")
    )

    assert observation.identity.temperature_K.is_value
    assert observation.identity.temperature_K.value == Decimal("1573.15")
    condition = observation.point_conditions["temperature_K"]
    assert condition.state.value == Decimal("1573.15")
    assert condition.locator is not None
    assert condition.locator.published_page == 1944
    assert condition.locator.section == "3.5.1"


def test_celsius_temperature_at_observation_level_reaches_identity(
    tmp_path: Path,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract

    source = yaml.safe_load(
        (EXTRACTS / "holzheid-lodders-2001-copper-solubility.yaml").read_text()
    )
    row = next(
        row
        for row in source["species"]["CuO0.5"]["observations"]
        if row["observation_id"] == "hl01_g_cuo05_fe0_s0"
    )
    condition = row["point_conditions"].pop("temperature_C")
    row["T_C"] = condition["state"]["value"]
    row["values"].pop("T_C")

    result = _migrate_real_extract(
        tmp_path,
        "holzheid-lodders-2001-copper-solubility.yaml",
        extract_doc=source,
    )
    observation = next(
        row
        for row in result.observations.values()
        if row.observation_id.endswith("::hl01_g_cuo05_fe0_s0")
    )

    assert observation.identity.temperature_K.is_value
    assert observation.identity.temperature_K.value == Decimal("1573.15")


def test_ambiguous_point_condition_temperature_stays_unknown(
    tmp_path: Path,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract

    source = yaml.safe_load(
        (EXTRACTS / "holzheid-lodders-2001-copper-solubility.yaml").read_text()
    )
    row = next(
        row
        for row in source["species"]["CuO0.5"]["observations"]
        if row["observation_id"] == "hl01_g_cuo05_fe0_s0"
    )
    row["values"].pop("T_C")
    condition = row["point_conditions"]["temperature_C"]
    condition["state"] = {
        "tag": "unknown",
        "reason": "printed temperature is a range",
    }

    result = _migrate_real_extract(
        tmp_path,
        "holzheid-lodders-2001-copper-solubility.yaml",
        extract_doc=source,
    )
    observation = next(
        row
        for row in result.observations.values()
        if row.observation_id.endswith("::hl01_g_cuo05_fe0_s0")
    )

    assert observation.identity.temperature_K.is_unknown
    assert observation.identity.temperature_K.reason == (
        "printed temperature is a range"
    )
    assert observation.point_conditions["temperature_K"].state.is_unknown


def test_celsius_point_conditions_reach_every_migrated_series_point(
    tmp_path: Path,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract

    name = "kassis-frischat-1981-silicate-glass-vapour.yaml"
    source = yaml.safe_load((EXTRACTS / name).read_text())
    expected: dict[str, dict[Decimal, Decimal]] = {}
    for block in source["species"].values():
        for observation in block.get("observations", []):
            observation_id = observation.get("observation_id")
            if observation_id not in {
                "kassis_1981_fig2_pna",
            }:
                continue
            points = observation["values"]["points"]
            expected[observation_id] = {}
            for point in points:
                celsius = Decimal(str(point.pop("T_C")))
                kelvin, _trail = battery_migrate.convert_temperature_to_k(
                    celsius, "C"
                )
                assert kelvin is not None
                expected[observation_id][celsius] = kelvin

    result = _migrate_real_extract(tmp_path, name, extract_doc=source)
    for parent_id, points in expected.items():
        migrated = [
            row
            for row in result.observations.values()
            if f"::{parent_id}::" in row.observation_id
        ]
        assert len(migrated) == len(points)
        for row in migrated:
            temperature = row.identity.temperature_K
            assert temperature.is_value
            assert temperature.value in points.values()
            condition = row.point_conditions["temperature_K"]
            assert condition.state.value == temperature.value
            assert condition.locator is not None
            assert row.evidence.class_.value is battery_migrate.EvidenceClass.FIGURE_ONLY


def test_sanders_1977_table_cells_conditions_and_eq13_migrate_with_mutation_pin(
    tmp_path: Path,
) -> None:
    """Pin every migrated number and its source conditions in Sanders Table I."""
    from tests.battery.test_migrate import _migrate_real_extract

    name = "sanders-1977-water-vapour-na-vaporization.yaml"
    doc = yaml.safe_load((EXTRACTS / name).read_text(encoding="utf-8"))
    assert doc["source_id"] == "sanders-1977-water-vapour-na-vaporization"
    assert vle.validate_extract_document(
        doc, expected_source_id=doc["source_id"]
    ) == []

    table = {
        "sanders_1977_table1_ternary_density_01": (
            "3.5e-4", "4.90e-9", "1570", {"SiO2": "74", "Na2O": "16", "CaO": "10"}, False
        ),
        "sanders_1977_table1_ternary_density_02": (
            "2.35e-2", "1.37e-8", "1570", {"SiO2": "74", "Na2O": "16", "CaO": "10"}, False
        ),
        "sanders_1977_table1_ternary_density_03": (
            "7.32e-2", "2.14e-8", "1570", {"SiO2": "74", "Na2O": "16", "CaO": "10"}, True
        ),
        "sanders_1977_table1_ternary_density_04": (
            "2.94e-1", "3.67e-8", "1570", {"SiO2": "74", "Na2O": "16", "CaO": "10"}, True
        ),
        "sanders_1977_table1_binary_density_01": (
            "3.5e-4", "2.18e-9", "1332", {"SiO2": "75", "Na2O": "25"}, False
        ),
        "sanders_1977_table1_binary_density_02": (
            "4.28e-4", "2.47e-9", "1332", {"SiO2": "75", "Na2O": "25"}, False
        ),
        "sanders_1977_table1_binary_density_03": (
            "7.59e-3", "4.29e-9", "1332", {"SiO2": "75", "Na2O": "25"}, False
        ),
        "sanders_1977_table1_binary_density_04": (
            "1.18e-2", "5.27e-9", "1332", {"SiO2": "75", "Na2O": "25"}, True
        ),
        "sanders_1977_table1_binary_density_05": (
            "2.07e-2", "6.35e-9", "1332", {"SiO2": "75", "Na2O": "25"}, True
        ),
        "sanders_1977_table1_binary_density_06": (
            "8.33e-2", "1.16e-8", "1332", {"SiO2": "75", "Na2O": "25"}, True
        ),
    }
    eq13_atm = {
        "sanders_1977_eq13_ternary_row_01_p_t": "0.000004777380430622009569377990430622009569377990430622",
        "sanders_1977_eq13_ternary_row_02_p_t": "0.00001335716569377990430622009569377990430622009569378",
        "sanders_1977_eq13_ternary_row_03_p_t": "0.000020864477799043062200956937799043062200956937799043",
        "sanders_1977_eq13_ternary_row_04_p_t": "0.000035781604449760765550239234449760765550239234449761",
        "sanders_1977_eq13_binary_row_01_p_t": "0.0000021254468038277511961722488038277511961722488038277",
        "sanders_1977_eq13_binary_row_02_p_t": "0.0000024081897272727272727272727272727272727272727272727",
        "sanders_1977_eq13_binary_row_03_p_t": "0.0000041826453157894736842105263157894736842105263157895",
        "sanders_1977_eq13_binary_row_04_p_t": "0.0000051381214019138755980861244019138755980861244019139",
        "sanders_1977_eq13_binary_row_05_p_t": "0.0000061910950478468899521531100478468899521531100478469",
        "sanders_1977_eq13_binary_row_06_p_t": "0.000011309716937799043062200956937799043062200956937799",
    }
    unavailable_ids = {
        "sanders_1977_table1_ternary_k2",
        "sanders_1977_table1_ternary_k4",
        "sanders_1977_table1_ternary_m",
        "sanders_1977_table1_ternary_r",
        "sanders_1977_table1_binary_k2",
        "sanders_1977_table1_binary_k4",
        "sanders_1977_table1_binary_m",
        "sanders_1977_table1_binary_r",
        "sanders_1977_quoted_naoh_pressure_1e5_atm",
    }
    printed_parameters = {
        "sanders_1977_table1_ternary_k2": (
            "K2_as_published", "8.8 × 10^-6", "K2 = 8.8 × 10^-6"
        ),
        "sanders_1977_table1_ternary_k4": (
            "K4_as_published", "1.9", "K4 = 1.9"
        ),
        "sanders_1977_table1_ternary_b": (
            "parameter_as_published", "b = 4.28 × 10^-9", "b = 4.28 × 10^-9"
        ),
        "sanders_1977_table1_ternary_m": (
            "slope_as_published", "6.06 × 10^-8", "m = 6.06 × 10^-8"
        ),
        "sanders_1977_table1_ternary_r": (
            "correlation_coefficient_as_published", "0.999", "r = 0.999"
        ),
        "sanders_1977_table1_binary_k2": (
            "K2_as_published", "5 × 10^-9", "K2 = 5 × 10^-9"
        ),
        "sanders_1977_table1_binary_k4": (
            "K4_as_published", "0.14", "K4 = 0.14"
        ),
        "sanders_1977_table1_binary_b": (
            "parameter_as_published", "b = 1.51 × 10^-9", "b = 1.51 × 10^-9"
        ),
        "sanders_1977_table1_binary_m": (
            "slope_as_published", "3.47 × 10^-8", "m = 3.47 × 10^-8"
        ),
        "sanders_1977_table1_binary_r": (
            "correlation_coefficient_as_published", "0.999", "r = 0.999"
        ),
    }
    raw_observations = {
        observation["observation_id"]: observation
        for block in doc["species"].values()
        for observation in block.get("observations", [])
    }
    assert sum(
        observation["observation_id"].startswith("sanders_1977_table1_")
        and "_density_" in observation["observation_id"]
        for block in doc["species"].values()
        for observation in block.get("observations", [])
    ) == 10
    for observation_id, (field, value, printed_cell) in printed_parameters.items():
        observation = raw_observations[observation_id]
        assert observation["values"][field] == value
        cell_value = observation["values"].get(
            "parameter_as_published",
            observation["values"].get("constant_as_printed"),
        )
        assert cell_value == printed_cell
        assert observation["values"]["printed_marker_suffix"] == "*"
        assert observation["locator"]["page"] == 2
        assert observation["locator"]["table"] == "I"
        assert observation["locator"]["column"] == "Parameters*"
    for sample in doc["fidelity_samples"]:
        assert vle.check_fidelity_sample_matches(doc, sample) == []
        assert sample["locator"]["page"] in {2, 3}
        if sample["observation_id"] in table:
            assert raw_observations[sample["observation_id"]]["locator"]["table"] == "I"

    def migrated_rows_for(result):
        return {
            observation_id.rsplit("::", 1)[-1]: battery_migrate.to_plain(observation)
            for observation_id, observation in result.observations.items()
        }

    def assert_migration(result):
        assert result.validation is not None
        assert not result.validation.hard_issues
        rows = migrated_rows_for(result)
        assert len(rows) == 31
        numeric_ids = {
            observation_id
            for observation_id, observation in rows.items()
            if observation["value"]["kind"] == "point"
        }
        unavailable = {
            observation_id
            for observation_id, observation in rows.items()
            if observation["value"]["kind"] == "unavailable"
        }
        expected_numeric = set(table) | {
            "sanders_1977_table1_ternary_b",
            "sanders_1977_table1_binary_b",
        }
        expected_unavailable = unavailable_ids | set(eq13_atm)
        assert numeric_ids == expected_numeric
        assert unavailable == expected_unavailable
        assert len(numeric_ids) == 12
        assert len(unavailable) == 19

        migrated_observations = {
            observation_id.rsplit("::", 1)[-1]: observation
            for observation_id, observation in result.observations.items()
        }
        for observation_id in rows:
            if observation_id == "sanders_1977_quoted_naoh_pressure_1e5_atm":
                continue
            source = raw_observations[observation_id]
            source_values = source["values"]
            source_conditions = source["point_conditions"]
            migrated = migrated_observations[observation_id]
            conditions = migrated.point_conditions
            assert conditions is not None
            for condition_name, source_condition in source_conditions.items():
                source_locator = source_condition.get("locator")
                assert source_locator is not None
                migrated_locator = conditions[condition_name].locator
                assert migrated_locator is not None
                for locator_field in (
                    "page",
                    "published_page",
                    "pdf_page_index",
                    "table",
                    "section",
                    "equation",
                ):
                    if locator_field in source_locator:
                        assert getattr(migrated_locator, locator_field) == source_locator[
                            locator_field
                        ]
                source_state = source_condition["state"]
                migrated_state = conditions[condition_name].state
                if source_state["tag"] == "unknown":
                    assert migrated_state.is_unknown
                elif condition_name == "composition":
                    printed_composition = {
                        oxide: Decimal(amount)
                        for oxide, amount in source_values[
                            "composition_wt_pct"
                        ].items()
                    }
                    expected_point_composition = battery_migrate.wt_pct_to_mole_fraction(
                        printed_composition
                    )
                    assert dict(migrated_state.value.components) == dict(
                        expected_point_composition.components
                    )
                elif condition_name == "oxygen_partial_pressure_ppm_as_published":
                    assert migrated_state.value == "200 ± 50 ppm O2"
                else:
                    assert migrated_state.value == Decimal(source_state["value"])

            if observation_id in numeric_ids:
                temperature = Decimal(
                    source_conditions["temperature_K"]["state"]["value"]
                )
                assert migrated.identity.temperature_K.value == temperature
                assert migrated.identity.total_pressure_Pa.value == Decimal("101325")
                printed_composition = {
                    oxide: Decimal(amount)
                    for oxide, amount in source_values["composition_wt_pct"].items()
                }
                expected_composition = battery_migrate.wt_pct_to_mole_fraction(
                    printed_composition
                )
                identity_composition = dict(
                    migrated.identity.composition.value.components
                )
                assert identity_composition == dict(expected_composition.components)
                assert not migrated.identity.fO2_Pa.is_value

        for observation_id, (water_atm, rho, temperature, comp, has_table_po2) in table.items():
            source = raw_observations[observation_id]
            migrated = rows[observation_id]
            assert source["locator"]["page"] == 2
            assert source["locator"]["table"] == "I"
            assert migrated_observations[observation_id].locator.page == 2
            assert migrated_observations[observation_id].locator.table == "I"
            assert migrated["identity"]["quantity"]["value"] == "density"
            assert migrated["identity"]["species"]["phase"]["value"] == "g"
            expected_density, trail = battery_migrate.convert_density_to_kg_per_m3(
                Decimal(rho), "g/cm3"
            )
            assert trail == "g_per_cm3_to_kg_per_m3"
            assert Decimal(migrated["value"]["point"]) == expected_density
            assert migrated["identity"]["temperature_K"]["value"] == temperature
            assert Decimal(migrated["identity"]["total_pressure_Pa"]["value"]) == Decimal("101325")
            assert migrated["identity"]["fO2_Pa"]["tag"] != "value"

            composition_weight = {
                oxide: Decimal(amount) for oxide, amount in comp.items()
            }
            expected_composition = battery_migrate.wt_pct_to_mole_fraction(
                composition_weight
            )
            migrated_composition = dict(
                migrated["identity"]["composition"]["value"]["components"]
            )
            assert {
                oxide: Decimal(amount)
                for oxide, amount in migrated_composition.items()
            } == dict(expected_composition.components)

            conditions = source["point_conditions"]
            assert conditions["temperature_K"]["locator"]["page"] == 2
            assert conditions["composition"]["locator"]["page"] == 2
            assert conditions["total_pressure_Pa"]["locator"]["page"] == 1
            assert conditions["fO2_log"]["state"]["tag"] == "unknown"
            assert conditions["carrier_gas"]["state"]["tag"] == "unknown"
            assert Decimal(
                conditions["water_partial_pressure_atm_as_published"]["state"]["value"]
            ) == Decimal(water_atm)
            assert conditions["oxygen_partial_pressure_ppm_as_published"]["state"]["value"] == "200 ± 50 ppm O2"
            migrated_conditions = migrated_observations[observation_id].point_conditions
            assert migrated_conditions is not None
            assert migrated_conditions[
                "water_partial_pressure_atm_as_published"
            ].state.value == Decimal(water_atm)
            assert migrated_conditions[
                "oxygen_partial_pressure_ppm_as_published"
            ].state.value == "200 ± 50 ppm O2"
            if has_table_po2:
                p_o2 = conditions["P_O2_atm_as_published"]
                assert Decimal(p_o2["state"]["value"]) == Decimal("2e-4")
                assert p_o2["locator"]["page"] == 2
                assert p_o2["locator"]["table"] == "I"
                assert migrated_conditions[
                    "P_O2_atm_as_published"
                ].state.value == Decimal("2e-4")
            else:
                assert "P_O2_atm_as_published" not in conditions
                assert "P_O2_atm_as_published" not in migrated_conditions

        for observation_id, pressure_atm in eq13_atm.items():
            migrated = rows[observation_id]
            assert migrated_observations[observation_id].locator.page == 3
            assert migrated_observations[observation_id].locator.equation == "13"
            assert migrated["value"]["kind"] == "unavailable"
            assert migrated["identity"]["quantity"]["tag"] == "unknown"
            assert migrated["identity"]["total_pressure_Pa"]["value"] == "101325"
            assert migrated["identity"].get("fO2_Pa", {}).get("tag") in {
                None,
                "unknown",
            }
            source_row = raw_observations[observation_id]
            assert source_row["values"]["quantity"] == (
                "total_pressure_of_Na_bearing_vapor_species"
            )
            assert source_row["units"] == "atm"
            assert source_row["values"]["method_class"] == "measured_reduced"
            assert source_row["values"]["evidence_class"] == "measured_reduced"
            assert source_row["values"]["gas_species_as_published"] == (
                "total pressure of species containing Na (P_t)"
            )
            assert Decimal(
                source_row["values"]["pressure_atm"]
            ) == Decimal(pressure_atm)
            assert source_row["values"]["admission_status"] == "typed_refusal"
            series_and_row = observation_id.removeprefix(
                "sanders_1977_eq13_"
            )
            series, row_number = series_and_row.removesuffix("_p_t").split("_row_")
            assert source_row["derived_from"] == [
                f"sanders_1977_table1_{series}_density_{row_number}"
            ]
            assert source_row["derivation"]["relation"].startswith(
                "P_t = 82.06 × 273.15 × rho_t / 22.99 atm"
            )

        for suffix, rho in (("ternary", "4.28e-9"), ("binary", "1.51e-9")):
            observation_id = f"sanders_1977_table1_{suffix}_b"
            expected_density, _trail = battery_migrate.convert_density_to_kg_per_m3(
                Decimal(rho), "g/cm3"
            )
            assert Decimal(rows[observation_id]["value"]["point"]) == expected_density
            migrated_parents = [
                parent.rsplit("::", 1)[-1]
                for parent in rows[observation_id]["derivation"]["inputs"]
            ]
            expected_parents = [
                observation["observation_id"]
                for observation in doc["species"]["Na"]["observations"]
                if observation["observation_id"].startswith(
                    f"sanders_1977_table1_{suffix}_density_"
                )
            ]
            assert len(migrated_parents) == len(expected_parents)
            assert set(migrated_parents) == set(expected_parents)

        quoted = rows["sanders_1977_quoted_naoh_pressure_1e5_atm"]
        assert quoted["value"]["kind"] == "unavailable"
        assert quoted["identity"]["quantity"]["value"] == "p_partial"
        assert quoted["identity"]["temperature_K"]["tag"] == "unknown"
        assert quoted["identity"]["composition"]["tag"] == "unknown"
        assert quoted["identity"]["total_pressure_Pa"]["tag"] == "unknown"
        assert quoted["identity"]["fO2_Pa"]["tag"] == "unknown"
        quoted_source = raw_observations[
            "sanders_1977_quoted_naoh_pressure_1e5_atm"
        ]
        quoted_conditions = quoted_source["point_conditions"]
        migrated_quoted = migrated_observations[
            "sanders_1977_quoted_naoh_pressure_1e5_atm"
        ]
        assert migrated_quoted.locator.page == 3
        assert migrated_quoted.locator.equation == "17"
        for condition_name in (
            "temperature_K",
            "total_pressure_Pa",
            "composition",
            "fO2_log",
            "water_partial_pressure_atm_as_published",
        ):
            assert quoted_conditions[condition_name]["state"]["tag"] == "unknown"
            try:
                migrated_condition = migrated_quoted.point_conditions[condition_name]
            except KeyError:
                migrated_condition = None
            if migrated_condition is not None:
                assert migrated_condition.state.is_unknown

        unknown_quantity_ids = {
            observation_id.rsplit("::", 1)[-1]
            for observation_id, observation in result.observations.items()
            if not observation.identity.quantity.is_value
        }
        expected_unknown_quantity_ids = (
            unavailable_ids
            - {"sanders_1977_quoted_naoh_pressure_1e5_atm"}
        ) | set(eq13_atm)
        assert unknown_quantity_ids == expected_unknown_quantity_ids
        assert not any(
            observation.identity.species.phase.is_unknown
            for observation in result.observations.values()
        )
        return rows

    original = _migrate_real_extract(tmp_path / "original", name, extract_doc=doc)
    assert_migration(original)

    mutated_doc = copy.deepcopy(doc)
    mutated_row = next(
        observation
        for observation in mutated_doc["species"]["Na"]["observations"]
        if observation["observation_id"]
        == "sanders_1977_table1_ternary_density_02"
    )
    mutated_row["values"]["value"] = "1.38e-8"
    mutated = _migrate_real_extract(
        tmp_path / "mutated", name, extract_doc=mutated_doc
    )
    with pytest.raises(AssertionError):
        assert_migration(mutated)


_SC456_SOURCE_IDS = (
    "shornikov-2011-cao-mgo-alumina-melts",
    "banya-hino-takezoe-1985-na-fe-silicate-redox",
    "liu-2023-chromium-oxide-activity",
    "visscher-fegley-2013-debris-disks",
    "gca-366-210-berry-2024",
    "shornikov-2023-cai-melt-evaporation",
    "yakovlev-2024-cai-vaporization",
    "matsuzaki-1997-feo-tio2-sio2-activities",
    "yamaguchi-1984-na2o-activity-sodium-beta-alumina",
    "no27-fegley-cameron-1987-epsl",
    "johnston-1965-sodium-disilicate-redox",
    "charnoz-2023-hydrogen-magma-ocean",
    "shornikov-2023-mgo-phosphate-melts",
    "mogul-2023-pioneer-venus-co2-icarus",
    "kems-050-gorokhov-1977",
    "centolanzi-1966-tektite-vapour-pressure",
)


@pytest.mark.parametrize("source_id", _SC456_SOURCE_IDS, ids=_SC456_SOURCE_IDS)
def test_sc456_assigned_extract_migrates_without_hard_issues(source_id: str) -> None:
    """Keep each SC-456 source independently migratable after evidence relabels."""
    source = EXTRACTS / f"{source_id}.yaml"
    migrator = battery_migrate.Migrator(REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(source)
    migrator.finalize()
    assert migrator.result.validation is not None
    assert migrator.result.validation.hard_issues == ()


@pytest.mark.parametrize(
    "source_id",
    [
        pytest.param("shornikov-2016-cao-mgo-silicate", id="shornikov-2016-cao-mgo-silicate"),
        pytest.param("fujisawa-1994-na-sn-carbonate-thermodynamics", id="fujisawa-1994-na-sn-carbonate-thermodynamics"),
        pytest.param("kunisada-1986-na-silicate-dephosphorization", id="kunisada-1986-na-silicate-dephosphorization"),
        pytest.param("shornikov-2025-ca-al-inclusion-thermodynamics", id="shornikov-2025-ca-al-inclusion-thermodynamics"),
        pytest.param("beerkens-2003-sulfate-decomposition-na2o-activity", id="beerkens-2003-sulfate-decomposition-na2o-activity"),
        pytest.param("shornikov-2017-spinel-evaporation", id="shornikov-2017-spinel-evaporation"),
        pytest.param("willenborg-2006-alkali-removal-thermodynamics", id="willenborg-2006-alkali-removal-thermodynamics"),
        pytest.param("majzlan-2021-magnesium-silicate-glass-cp", id="majzlan-2021-magnesium-silicate-glass-cp"),
        pytest.param("wang-2017-sodium-stannate-formation-emf", id="wang-2017-sodium-stannate-formation-emf"),
        pytest.param("nasa-tm-2024-simulant-guide", id="nasa-tm-2024-simulant-guide"),
        pytest.param("jacquet-2026-alkali-recondensation", id="jacquet-2026-alkali-recondensation"),
        pytest.param("cardiff-2007-vacuum-pyrolysis-gsfc", id="cardiff-2007-vacuum-pyrolysis-gsfc"),
        pytest.param("shornikov-2023-calcium-phosphate", id="shornikov-2023-calcium-phosphate"),
        pytest.param("masuda-tanaka-1979-vacuum-condensates", id="masuda-tanaka-1979-vacuum-condensates"),
        pytest.param("kems-035-sauerborn-2005", id="kems-035-sauerborn-2005"),
        pytest.param("baborak-2023-alkali-silicate-levitation-evaporation", id="baborak-2023-alkali-silicate-levitation-evaporation"),
    ],
)
def test_sc456_assigned_extract_migrates_in_isolation(source_id: str) -> None:
    extract_path = EXTRACTS / f"{source_id}.yaml"
    document = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT, extract_path, index=None, aliases={}
    )
    migrator.finalize()

    assert migrator.result.validation is not None
    source_rows = {
        row["observation_id"]
        for species in document["species"].values()
        for row in species.get("observations", [])
    }
    migrated_rows = migrator.result.observations
    for observation_id in source_rows:
        base_id = f"{source_id}::{observation_id}"
        migrated_ids = [
            key
            for key in migrated_rows
                if key == base_id or key.startswith(f"{base_id}::")
        ]
        assert migrated_ids, observation_id

    for species in document["species"].values():
        for row in species.get("observations", []):
            source_conditions = row.get("point_conditions") or {}
            if not source_conditions:
                continue
            base_id = f"{source_id}::{row['observation_id']}"
            migrated_id = next(
                key
                for key in migrated_rows
                if key == base_id or key.startswith(f"{base_id}::")
            )
            observation = migrated_rows[migrated_id]
            assert observation.point_conditions is not None
            printed_temperature_c = row.get("values", {}).get("T_C")
            if printed_temperature_c is not None:
                assert observation.identity.temperature_K.is_value
            for name, condition in source_conditions.items():
                migrated_name = "temperature_K" if name == "temperature_C" else name
                migrated_condition = observation.point_conditions.get(migrated_name)
                if name in {"temperature_C", "temperature_K"}:
                    assert migrated_condition is not None
                    assert migrated_condition.locator is not None
                elif condition.get("locator") and migrated_condition is not None:
                    assert migrated_condition.locator is not None
                if (
                    condition.get("state")
                    and migrated_condition is not None
                    and name != "composition"
                ):
                    assert migrated_condition.state.tag.value == condition["state"]["tag"]
    assert not migrator.result.registry_issues
    assert not migrator.result.validation.hard_issues
def test_kroger_fingas_1935_alkali_silicate_equilibria_method_and_temperatures():
    from simulator.battery.enums import MethodToken

    source = EXTRACTS / "kroger-fingas-1935-alkali-silicate-equilibria.yaml"
    migrator = battery_factories.migrate_one_extract(REPO_ROOT, source)
    migrator.finalize()
    result = migrator.result

    method_experiment_ids = {
        "kroger_fingas_1935_manometric_reaction_pressures",
        "kroger_fingas_1935_k2co3_vacuum_pressure",
    }
    pressure_rows = tuple(
        observation
        for observation in result.observations.values()
        if observation.experiment_id.rsplit("::", 1)[-1] in method_experiment_ids
    )
    assert len(pressure_rows) == 189
    assert result.validation.hard_issues == ()

    for observation in pressure_rows:
        experiment = result.experiments[observation.experiment_id]
        assert experiment.method.is_value
        assert experiment.method.value is MethodToken.STATIC_EQUILIBRIUM

        assert observation.identity.temperature_K.is_value
        conditions = observation.point_conditions
        assert conditions is not None
        for key in ("T_C", "temperature_K"):
            condition = conditions[key]
            assert condition.state.is_value
            assert condition.locator is not None
            assert condition.locator.table is not None


@pytest.mark.parametrize(
    "source_id",
    [
        "gaillard-2003-hydrous-silicic-melt-activity",
        "mathieu-2009-sodium-solubility-thesis",
        "sato-1976-lunar-fo2-apollo-17",
    ],
)
def test_t2054_composition_conditions_migrate_in_isolation(source_id: str) -> None:
    """Carry each changed composition condition, locator, and temperature."""
    from simulator.battery.records import INITIAL_CHARGE_ONLY_PROXY_FLAG

    source_path = EXTRACTS / f"{source_id}.yaml"
    document = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    migrator = battery_factories.migrate_one_extract(
        REPO_ROOT, source_path, index=None, aliases={}
    )
    migrator.finalize()
    assert migrator.result.validation is not None
    assert migrator.result.validation.hard_issues == ()

    migrated_rows = migrator.result.observations
    checked_points = 0
    for species in document["species"].values():
        for source_row in species.get("observations", []):
            values = source_row.get("values") or {}
            points = values.get("series") or [{}]
            base_conditions = dict(source_row.get("point_conditions") or {})
            base_conditions.update(values.get("point_conditions") or {})
            expected_compositions = []
            for point in points:
                conditions = dict(base_conditions)
                conditions.update(point.get("point_conditions") or {})
                expected_compositions.append(conditions.get("composition"))
            if not any(condition is not None for condition in expected_compositions):
                continue

            base_id = f"{source_id}::{source_row['observation_id']}"
            migrated_ids = [
                key
                for key in migrated_rows
                if key == base_id or key.startswith(f"{base_id}::")
            ]
            assert len(migrated_ids) == len(points), source_row["observation_id"]
            descendants = [migrated_rows[key] for key in migrated_ids]

            def source_signature(condition: dict | None) -> tuple | None:
                if condition is None:
                    return None
                locator = condition.get("locator") or {}
                return (
                    condition["state"]["tag"],
                    locator.get("page", locator.get("pdf_page")),
                    locator.get("table"),
                    locator.get("note"),
                )

            def migrated_signature(condition) -> tuple | None:
                if condition is None:
                    return None
                locator = condition.locator
                return (
                    condition.state.tag.value,
                    locator.page if locator is not None else None,
                    locator.table if locator is not None else None,
                    locator.note if locator is not None else None,
                )

            actual_conditions = [
                (row.point_conditions or {}).get("composition")
                for row in descendants
            ]
            assert Counter(map(source_signature, expected_compositions)) == Counter(
                map(migrated_signature, actual_conditions)
            ), source_row["observation_id"]
            for row, condition in zip(descendants, actual_conditions):
                assert condition is not None and condition.locator is not None
                assert row.identity.composition is not None
                assert row.identity.composition.tag.value == condition.state.tag.value
                if condition.state.is_value:
                    assert condition.state.value == row.identity.composition.value
                if values.get("composition_role") == INITIAL_CHARGE_ONLY_PROXY_FLAG:
                    assert row.identity.composition.is_value
                    assert (
                        row.identity.composition.value.proxy_flag
                        == INITIAL_CHARGE_ONLY_PROXY_FLAG
                    )

            temperatures = [point.get("T_C") for point in points]
            has_temperature = values.get("T_C") is not None or (
                bool(values.get("series"))
                and all(temperature is not None for temperature in temperatures)
            )
            if has_temperature:
                assert all(row.identity.temperature_K.is_value for row in descendants)
            checked_points += len(descendants)

    assert checked_points > 0


def test_t2054_preferring_measured_composition_breaks_point_condition_census(
    monkeypatch,
) -> None:
    """The real migration guard rejects the old measured-map precedence."""
    from simulator.battery.records import INITIAL_CHARGE_ONLY_PROXY_FLAG

    original = battery_migrate._initial_charge_only_composition_proxy

    def prefer_printed_map(identity, point_conditions, notices, **kwargs):
        if (
            kwargs.get("role") == INITIAL_CHARGE_ONLY_PROXY_FLAG
            and point_conditions is not None
            and "composition" in point_conditions
            and "printed_composition" in point_conditions
        ):
            point_conditions = {
                key: value
                for key, value in point_conditions.items()
                if key != "composition"
            }
        return original(identity, point_conditions, notices, **kwargs)

    monkeypatch.setattr(
        battery_migrate, "_initial_charge_only_composition_proxy", prefer_printed_map
    )
    with pytest.raises(
        AssertionError, match=r"gaillard_2003_table4_run\d+_a_feo"
    ):
        test_t2054_composition_conditions_migrate_in_isolation(
            "gaillard-2003-hydrous-silicic-melt-activity"
        )


def test_gaillard_iron_addition_notice_names_the_omitted_default_and_feot_basis(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import NoticeKind
    from simulator.battery.records import (
        INITIAL_CHARGE_ONLY_PROXY_NOTICE,
        INITIAL_CHARGE_ONLY_PROXY_FLAG,
    )
    from tests.battery.test_migrate import _migrate_real_extract

    name = "gaillard-2003-hydrous-silicic-melt-activity.yaml"
    doc = yaml.safe_load((EXTRACTS / name).read_text(encoding="utf-8"))
    source_id = doc["source_id"]
    added_points = []
    glass_only_points = []
    for species, block in doc["species"].items():
        for source_row in block.get("observations", []):
            for point in source_row.get("values", {}).get("series", []):
                products = point.get("starting_products_as_printed", "")
                if re.search(r"\+\s*Fe(?:2O3)?(?:\s|$)", str(products)):
                    added_points.append((species, source_row, point))
                elif str(products).startswith("#"):
                    glass_only_points.append((species, source_row, point))
    assert len(added_points) == 60
    assert len(glass_only_points) == 36

    result = _migrate_real_extract(tmp_path / "current", name, extract_doc=doc)
    assert result.validation is not None
    assert result.validation.hard_issues == ()

    def migrated_row(result, source_row, point):
        prefix = f"{source_id}::{source_row['observation_id']}::"
        sample_marker = f":row={point['sample']}:"
        matches = [
            row
            for row in result.observations.values()
            if row.observation_id.startswith(prefix)
            and sample_marker in row.observation_id
        ]
        assert len(matches) == 1, (source_row["observation_id"], point["sample"])
        return matches[0]

    target_species, target_source, target_point = next(
        (species, source_row, point)
        for species, source_row, point in added_points
        if species == "FeO"
        and source_row["observation_id"] == "gaillard_2003_table4_run1_a_feo"
        and point["sample"] == "1/1"
    )
    assert target_point["starting_products_as_printed"] == "#3 + Fe2O3"
    target_components = target_point["point_conditions"]["composition"]["state"][
        "value"
    ]["components"]
    assert "FeOT" in target_components and "FeO" not in target_components
    target = migrated_row(result, target_source, target_point)
    proxy_notice, = (
        notice
        for notice in target.notices
        if notice.kind is NoticeKind.SOURCE_DISAGREEMENT
        and INITIAL_CHARGE_ONLY_PROXY_NOTICE in notice.reason
    )
    assert INITIAL_CHARGE_ONLY_PROXY_FLAG in proxy_notice.reason
    assert (
        "default: added Fe/Fe2O3 mass omitted from the input composition"
        in proxy_notice.reason
    )
    assert "the source does not print its amount" in proxy_notice.reason
    assert "Table 4 lists '#3 + Fe2O3'" in proxy_notice.reason
    iron_notice, = (
        notice
        for notice in target.notices
        if notice.kind is NoticeKind.TOTAL_IRON_REPORTED_AS_FEO
    )
    assert iron_notice.reason == (
        "FeOT (total iron) treated as FeO for conversion; printed key FeOT"
    )

    for _species, source_row, point in added_points:
        observation = migrated_row(result, source_row, point)
        role_notice, = (
            notice
            for notice in observation.notices
            if notice.kind is NoticeKind.SOURCE_DISAGREEMENT
            and INITIAL_CHARGE_ONLY_PROXY_NOTICE in notice.reason
        )
        assert (
            "default: added Fe/Fe2O3 mass omitted from the input composition"
            in role_notice.reason
        )
        assert any(
            notice.kind is NoticeKind.TOTAL_IRON_REPORTED_AS_FEO
            for notice in observation.notices
        )

    for _species, source_row, point in glass_only_points:
        note = point["point_conditions"]["composition"]["locator"]["note"]
        assert "added Fe/Fe2O3 amounts are not reported" not in note
        observation = migrated_row(result, source_row, point)
        role_notice, = (
            notice
            for notice in observation.notices
            if notice.kind is NoticeKind.SOURCE_DISAGREEMENT
            and INITIAL_CHARGE_ONLY_PROXY_NOTICE in notice.reason
        )
        assert (
            "default: added Fe/Fe2O3 mass omitted from the input composition"
            not in role_notice.reason
        )

    mutated = copy.deepcopy(doc)
    mutated_source = next(
        row
        for row in mutated["species"][target_species]["observations"]
        if row["observation_id"] == target_source["observation_id"]
    )
    mutated_point = mutated_source["values"]["series"][0]
    components = mutated_point["point_conditions"]["composition"]["state"][
        "value"
    ]["components"]
    components["FeO"] = components.pop("FeOT")
    pin_path = (
        f"species.{target_species}.observations[{target_source['observation_id']}]"
        ".values.series[0].point_conditions.composition.state.value.components.FeOT"
    )
    pin, = (
        sample
        for sample in mutated["fidelity_samples"]
        if sample["path"] == pin_path
    )
    pin["path"] = pin_path.removesuffix("FeOT") + "FeO"
    mutated_result = _migrate_real_extract(
        tmp_path / "renamed-iron-key", name, extract_doc=mutated
    )
    mutated_target = migrated_row(mutated_result, mutated_source, mutated_point)
    assert not any(
        notice.kind is NoticeKind.TOTAL_IRON_REPORTED_AS_FEO
        for notice in mutated_target.notices
    )
