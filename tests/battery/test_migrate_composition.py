"""Bulk-property rows carry a composition map, not a single-species formula."""

from __future__ import annotations

import re
from collections import Counter, OrderedDict
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from simulator.accounting.formulas import ATOMIC_WEIGHTS_G_PER_MOL
from simulator.battery import migrate as migrate_module
from simulator.battery.consumer_inputs import collect_consumer_inputs
from simulator.battery.enums import (
    AdmissionStatus,
    AmountBasis,
    EvidenceClass,
    NoticeKind,
    Phase,
    Quantity,
    RefusalReason,
    ValueKind,
)
from simulator.battery.generators.bench import engine_point_requests
from simulator.battery.migrate import (
    Migrator,
    REPO_ROOT,
    _catalogue_composition_located_from_values,
    _composition_located_from_values,
    _declared_wt_composition_point_map,
    _initial_oxide_map_from_values,
    _oxide_map_from_mapping,
    _sample_from_plain,
    migrate,
    oxide_molar_mass,
    sample_from_equipment,
    to_plain,
    wt_pct_to_mole_fraction,
    wt_pct_to_mole_fraction_derivation,
)
from simulator.battery.records import (
    INITIAL_CHARGE_ONLY_PROXY_FLAG,
    INITIAL_CHARGE_ONLY_PROXY_NOTICE,
    Composition,
    Located,
    Locator,
    State,
    as_decimal,
)
from tests.battery.factories import migrate_one_extract, tabulation_experiment
from tests.battery.test_migrate import (
    FIXTURE_EXTRACT,
    _migrate_real_extract,
    _write_min_tree,
)
from tests.battery.test_schema_admission import _conditions, _located
from tests.battery.test_waypoints import _bench


_OBS_ROOTS = (
    REPO_ROOT / "data" / "literature" / "extracts-v2",
    REPO_ROOT / "data" / "literature" / "observations-v2",
)
_BULK_QUANTITIES = {
    "mass_loss_fraction",
    "mass_loss_fraction_vs_T",
    "yield_fraction",
    "o2_yield",
    "evolved_gas_yield",
}
_SAMPLE_CODE_FORMULA = re.compile(r"(?i)^(MLS[-_]?|MS)\d")
_MARKOVA_VI_PREFIX = (
    "kems-026-markova-1984::markova_1984_table2_residual_melt_VI_lherzolite"
)


def _projection_notice_from_printed_map(
    wt,
    *,
    closure_context,
    quantity,
    origin,
    declared_component_map=None,
):
    context = closure_context if closure_context is not None else wt
    declared = declared_component_map if declared_component_map is not None else wt
    composition = migrate_module._mass_percent_composition_located(
        wt,
        basis="printed_oxides",
        locator=None,
        closure_context=context,
        declared_component_map=declared,
    )
    return migrate_module._composition_projection_notice(
        composition,
        quantity=quantity,
        origin=origin,
    )


_SWEPT_COMPOSITION_MAPS = (
    # Zhang repeats a 99.32 wt% starting-glass map in twelve rows; each is in
    # b-704's accepted 95–102 wt% kept-sum interval.
    ("Zhang", "kems-006-zhang-2021", "starting_glass_wt_pct", "Rb2O", 12, 0),
    # LPI totals are 99.85, 100.26, 99.21, and 99.47 wt%; all are in 95–102.
    ("LPI", "lpi-lunar-soils", "major_oxide_wt_pct", "S", 4, 0),
    ("Britt", "britt-2019-asteroid-simulants", "composition_wt_pct", "FeOT", 3, 0),
    # Hendrix LMS-1 sums to 100.66 wt%, within b-704's 95–102 interval.
    (
        "Hendrix",
        "hendrix-2024-reactivity-reduced-simulants",
        "composition_wt_pct",
        "SO3",
        2,
        0,
    ),
    # Flemetakis starting glass sums to 99.37 wt%, within b-704's 95–102 interval.
    (
        "Flemetakis",
        "ta-flemetakis-2024",
        "composition_wt_pct",
        "B2O3",
        1,
        0,
    ),
)
_MLS_BULK_ID_PREFIXES = {
    "cardiff-2007-vacuum-pyrolysis-gsfc::cardiff_2007_table1_fresnel_pyrolysis_log::T=1747.15:row=mls-1a:",
    "kems-038-matchett-2006::matchett_2006_table3_fresnel_pyrolysis_log::T=1747.15:row=mls-1a:",
    "pomeroy_cardiff_2006_measurements:pomeroy_non_condensed_mass_loss_fraction",
}


def test_wt_percent_conversion_handles_swept_species_and_feot_alias() -> None:
    wt = {
        "SiO2": Decimal("50"),
        "Rb2O": Decimal("10"),
        "SO3": Decimal("5"),
        "S": Decimal("2"),
        "B2O3": Decimal("3"),
        "FeOT": Decimal("30"),
    }

    converted = wt_pct_to_mole_fraction(wt)
    components = dict(converted.components)

    assert set(components) == {"SiO2", "Rb2O", "SO3", "S", "B2O3", "FeO"}
    assert "FeOT" not in components
    assert oxide_molar_mass("FeOT") == oxide_molar_mass("FeO")
    assert abs(sum(components.values()) - Decimal("1")) < Decimal("1e-27")


def test_feo15_mole_fraction_preserves_iron_to_silicon_atom_ratio() -> None:
    composition, omitted = migrate_module._mole_fraction_composition_from_values(
        {
            "composition_mole_fraction": {
                "FeO1.5": Decimal("0.5"),
                "SiO2": Decimal("0.5"),
            }
        }
    )

    assert omitted == ()
    assert composition is not None
    components = composition.as_map()
    assert components == {
        "Fe2O3": Decimal(1) / Decimal(3),
        "SiO2": Decimal(2) / Decimal(3),
    }
    # Each FeO1.5 carries one Fe; each canonical Fe2O3 carries two.
    assert abs(components["Fe2O3"] * 2 / components["SiO2"] - 1) < Decimal(
        "1e-27"
    )


def test_feo15_wt_percent_maps_without_a_formula_unit_factor() -> None:
    iron_mass = Decimal(str(ATOMIC_WEIGHTS_G_PER_MOL["Fe"]))
    oxygen_mass = Decimal(str(ATOMIC_WEIGHTS_G_PER_MOL["O"]))
    feo15_mass_per_iron = iron_mass + Decimal("1.5") * oxygen_mass
    fe2o3_mass = Decimal("2") * iron_mass + Decimal("3") * oxygen_mass

    assert fe2o3_mass == Decimal("2") * feo15_mass_per_iron
    alias = wt_pct_to_mole_fraction(
        {"FeO1.5": Decimal("50"), "SiO2": Decimal("50")}
    )
    canonical = wt_pct_to_mole_fraction(
        {"Fe2O3": Decimal("50"), "SiO2": Decimal("50")}
    )
    assert alias.as_map() == canonical.as_map()


def test_wt_percent_conversion_handles_vanadium_pentoxide() -> None:
    wt = {"MgO": Decimal("40"), "V2O5": Decimal("60")}

    converted = wt_pct_to_mole_fraction(wt)
    components = dict(converted.components)
    oxygen_mass = Decimal(str(ATOMIC_WEIGHTS_G_PER_MOL["O"]))
    mg_molar_mass = Decimal(str(ATOMIC_WEIGHTS_G_PER_MOL["Mg"])) + oxygen_mass
    v2o5_molar_mass = 2 * Decimal(str(ATOMIC_WEIGHTS_G_PER_MOL["V"])) + 5 * oxygen_mass
    mg_moles = wt["MgO"] / mg_molar_mass
    v2o5_moles = wt["V2O5"] / v2o5_molar_mass

    assert set(components) == {"MgO", "V2O5"}
    assert components["V2O5"] == v2o5_moles / (mg_moles + v2o5_moles)
    assert oxide_molar_mass("V2O5") == v2o5_molar_mass


def test_wt_percent_conversion_keeps_v2o3_in_the_printed_slag_composition() -> None:
    converted = wt_pct_to_mole_fraction(
        {"CaO": Decimal("60"), "SiO2": Decimal("35"), "V2O3": Decimal("5")}
    )
    components = dict(converted.components)

    assert set(components) == {"CaO", "SiO2", "V2O3"}
    assert abs(components["CaO"] - Decimal("0.6346713")) < Decimal("0.0000001")
    assert abs(components["SiO2"] - Decimal("0.3455404")) < Decimal("0.0000001")
    assert abs(components["V2O3"] - Decimal("0.0197883")) < Decimal("0.0000001")
    assert abs(sum(components.values()) - Decimal("1")) < Decimal("1e-27")
    assert migrate_module._is_engine_oxide_component("V2O3") is False


def test_wt_percent_conversion_keeps_trace_b2o3_without_dropping_it() -> None:
    printed = {"SiO2": Decimal("99.75"), "B2O3": Decimal("0.25")}

    result = migrate_module._wt_percent_conversion_or_refusal(
        printed,
        closure_context=printed,
        declared_component_map=printed,
    )

    assert result.refusal is None
    assert result.composition is not None
    assert set(dict(result.composition.components)) == {"SiO2", "B2O3"}
    assert result.dropped_components == ()


def test_plain_mass_percent_composition_matches_converter_without_metadata() -> None:
    payload = {
        "basis": "oxide_weight_percent_as_published",
        "amount_basis": "mass_percent",
        "components": [["SiO2", "70"], ["MgO", "27.55"]],
    }
    wt = migrate_module._mass_percent_components(payload)
    assert wt is not None
    expected = migrate_module._wt_percent_conversion_or_refusal(
        wt,
        closure_context=payload,
    )
    assert expected.refusal is None
    assert expected.composition is not None

    composition = migrate_module._composition_from_plain(payload)

    assert composition == expected.composition
    assert hash(composition) == hash(expected.composition)
    assert (
        composition.proxy_flag,
        composition.proxy_source,
        composition.analysis_selection_rule,
        composition.input_provenance,
    ) == (None, None, None, None)


def test_v2o3_phase_composition_component_row_migrates(tmp_path: Path) -> None:
    source = "wang-2017-cao-sio2-vox-tables-s1-s32"
    result = _migrate_real_extract(tmp_path, f"{source}.yaml")

    row = result.observations[
        f"{source}::wang_2017_s1_sample101_liquid_point_1_v2o3"
    ]
    assert row.identity.quantity.value.value == "equilibrium_phase_composition"
    assert row.identity.species.formula == "V2O3"
    assert row.value.point == Decimal("5.38")


@pytest.mark.parametrize("iron_oxide", ("FeO", "Fe2O3"))
def test_wt_percent_conversion_refuses_ambiguous_feot_and_iron_oxide(
    iron_oxide: str,
) -> None:
    with pytest.raises(ValueError, match=rf"FeOT with {iron_oxide}"):
        wt_pct_to_mole_fraction(
            {
                "SiO2": Decimal("50"),
                "FeOT": Decimal("30"),
                iron_oxide: Decimal("20"),
            }
        )


def test_wt_percent_conversion_refuses_unknown_formula_species() -> None:
    with pytest.raises(ValueError, match="XxO"):
        wt_pct_to_mole_fraction(
            {"SiO2": Decimal("50"), "MgO": Decimal("40"), "XxO": Decimal("10")}
        )


def test_wt_percent_conversion_ignores_printed_total() -> None:
    composition = wt_pct_to_mole_fraction(
        {
            "SiO2": Decimal("50"),
            "MgO": Decimal("49"),
            "sum_wt_pct": Decimal("99"),
        }
    )

    assert composition == wt_pct_to_mole_fraction(
        {"SiO2": Decimal("50"), "MgO": Decimal("49")}
    )


def test_values_with_unsupported_wt_component_do_not_yield_partial_map() -> None:
    refusal: list[str] = []
    assert _initial_oxide_map_from_values(
        {
            "composition_wt_pct": {
                "SiO2": Decimal("50"),
                "MgO": Decimal("40"),
                "XxO": Decimal("10"),
            }
        },
        refusal_reason=refusal,
    ) is None
    assert refusal and "XxO" in refusal[0]


def test_flat_composition_with_unsupported_numeric_key_is_refused() -> None:
    refusal: list[str] = []
    assert _initial_oxide_map_from_values(
        {
            "composition_wt_pct": {
                "SiO2": Decimal("50"),
                "MgO": Decimal("40"),
                "XxO": Decimal("10"),
            }
        },
        refusal_reason=refusal,
    ) is None
    assert refusal and "XxO" in refusal[0]


def test_sample_from_equipment_withholds_unsupported_numeric_component() -> None:
    sample = sample_from_equipment(
        {},
        values={
            "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
            "locator": {"table": "1"},
            "composition_wt_pct": {
                "SiO2": Decimal("50"),
                "MgO": Decimal("40"),
                "XxO": Decimal("10"),
                "sum_wt_pct": Decimal("100"),
            },
        },
    )

    assert sample.printed_composition is not None
    assert sample.printed_composition.state.value == {
        "MgO": "40",
        "XxO": "10",
        "SiO2": "50",
        "sum_wt_pct": "100",
    }
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown
    assert "XxO" in sample.initial_composition.state.reason


def test_sample_without_composition_locator_keeps_unsupported_key_reason() -> None:
    sample = sample_from_equipment(
        {},
        values={
            "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
            "composition_wt_pct": {
                "SiO2": Decimal("50"),
                "MgO": Decimal("40"),
                "XxO": Decimal("10"),
            },
        },
    )

    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown
    assert "XxO" in sample.initial_composition.state.reason


def test_noncomposition_values_are_not_scanned_or_refused_as_oxides() -> None:
    values = {
        "T_end_C_as_printed": Decimal("1250"),
        "flow_rate_sccm_as_printed": Decimal("60"),
        "pressure_mbar_as_printed": Decimal("1.2"),
        "ramp_C_per_min_as_printed": Decimal("10"),
        "composition_id": "CI",
        "sample_code": "MLS-1A",
    }
    refusal: list[str] = []

    assert migrate_module._initial_oxide_map_from_values(
        values, refusal_reason=refusal
    ) is None
    assert refusal == []

    sample = sample_from_equipment({}, values=values)
    assert sample.printed_composition is None
    assert sample.initial_composition is None
    assert not hasattr(migrate_module, "_is_formula_component_key")


def test_flemetakis_starting_glass_within_mass_closure_window_converts(tmp_path) -> None:
    source = "ta-flemetakis-2024.yaml"
    source_path = REPO_ROOT / "data/literature/extracts" / source
    document = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    source_row = next(
        row
        for species in document["species"].values()
        for row in species["observations"]
        if row["observation_id"] == "flemetakis_2024_starting_glass_composition"
    )
    assert source_row["values"]["composition_role"] == {
        "value": INITIAL_CHARGE_ONLY_PROXY_FLAG,
        "locator": source_row["locator"],
        "quote": source_row["quote"],
    }

    result = _migrate_real_extract(tmp_path, source)
    observation = next(
        row
        for row in result.observations.values()
        if row.observation_id.endswith(
            "flemetakis_2024_starting_glass_composition"
        )
    )
    point_composition = (observation.point_conditions or {}).get("composition")
    assert isinstance(point_composition, Located)
    assert point_composition.state.is_value
    assert isinstance(point_composition.state.value, Composition)
    assert point_composition.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    raw_composition = source_row["values"]["composition_wt_pct"]
    # The published starting glass totals 99.37 wt%, within b-704's 95–102 interval.
    expected = wt_pct_to_mole_fraction(
        {name: as_decimal(value) for name, value in raw_composition.items()}
    )
    assert point_composition.state.value.components == expected.components

    initial = result.experiments[observation.experiment_id].sample.initial_composition
    assert initial is not None and initial.state.is_value
    assert initial.locator is not None
    assert initial.locator.section == "2.1 Starting material"
    assert isinstance(initial.state.value, Composition)
    assert initial.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    assert initial.state.value.components == expected.components
    assert not migrate_module._initial_compositions_conflict(
        initial, point_composition
    )


def test_plante_hastie_fit_coefficients_are_not_composition_evidence() -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-027-plante-hastie-1983.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    values = next(
        observation["values"]
        for species in doc["species"].values()
        for observation in species["observations"]
        if observation["observation_id"] == "plante_hastie_1983_fig19_nabo2_logP_ls"
    )
    assert values["A"] == 4.09
    assert values["B"] == 11900.0
    assert "composition_analytical_Na2O_wt_pct" not in values

    refusal: list[str] = []
    assert _initial_oxide_map_from_values(values, refusal_reason=refusal) is None
    assert refusal == []

    migrator = migrate_one_extract(REPO_ROOT, path)
    source_experiment = migrator.result.experiments[
        "10.6028/nbs.ir.83-2731::experiment::plante-1983-model-assay"
    ]
    assert source_experiment.sample.initial_composition is None


def test_hastie_typed_initial_charge_at_inclusive_mass_closure_boundary_converts() -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-020-hastie-1981-nbsir.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    observation = next(
        item
        for item in document["species"]["K2O"]["observations"]
        if item["observation_id"] == "hastie_1981_fig11_k1_slag_k2o_gamma_digitized"
    )
    assert observation["values"]["composition_role"]["value"] == "initial_charge_only"
    selected = sample_from_equipment(
        None,
        values=observation["values"],
        locator=migrate_module.locator_from_mapping(observation["locator"]),
    )
    assert selected.initial_composition is not None
    # Its seven printed oxide values sum to exactly 98.0 wt%, inside 95–102.
    expected = wt_pct_to_mole_fraction(
        {
            name: as_decimal(value)
            for name, value in observation["values"]["composition_wt_pct"].items()
        }
    )
    assert selected.initial_composition.state.is_value
    assert selected.initial_composition.state.value.components == expected.components

    migrator = migrate_one_extract(REPO_ROOT, path)
    migrator.finalize()
    experiment = migrator.result.experiments[
        "10.6028/nbs.ir.81-2279::experiment::hastie-1981-k1-kms"
    ]

    actual = experiment.sample.initial_composition
    assert actual is not None and actual.state.is_value
    assert actual.state.value.components == expected.components


def test_volovetskii_starting_glass_with_excess_chloride_is_refused() -> None:
    path = REPO_ROOT / "data/literature/extracts/volovetskii-2012-iron-redox.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    observation = next(
        item
        for species in document["species"].values()
        for item in species["observations"]
        if item["observation_id"] == "volo12_p9_initial_fe_redox"
    )
    assert observation["values"]["composition_material_state"] == "starting_glass"
    selected = sample_from_equipment(
        None,
        values=observation["values"],
        locator=migrate_module.locator_from_mapping(observation["locator"]),
    )
    printed_cl = Decimal(str(observation["values"]["composition_wt_pct"]["Cl"]))
    assert printed_cl == Decimal("0.81")
    expected = selected.initial_composition
    assert expected is not None and expected.state.is_unknown
    assert "Cl=0.81 wt%" in (expected.state.reason or "")
    printed = selected.printed_composition
    assert printed is not None and printed.state.is_value
    source_map = observation["values"]["composition_wt_pct"]
    # The source oxide cells sum to 95.68 wt%; printed Cl is above the
    # 0.5 wt% dropped-component limit, so the charge stays refused.
    assert as_decimal(source_map["Cl"]) == Decimal("0.81")
    assert as_decimal(printed.state.value["Cl"]) == Decimal("0.81")
    assert printed.state.value["Cl"] == str(printed_cl)
    from simulator.battery.composition import partition_engine_components
    from simulator.melt_backend.alphamelts import MELTS_OXIDE_BASIS

    _kept, excluded = partition_engine_components(
        {name: Decimal(str(amount)) for name, amount in printed.state.value.items()},
        engine_components=MELTS_OXIDE_BASIS,
        retain_components=(),
    )
    assert ("Cl", printed_cl) in excluded

    migrator = migrate_one_extract(REPO_ROOT, path)
    migrator.finalize()
    row = next(
        row
        for row in migrator.result.observations.values()
        if row.observation_id.endswith("volo12_p9_initial_fe_redox")
    )
    actual = migrator.result.experiments[row.experiment_id].sample.initial_composition

    assert actual is not None and actual.state == expected.state


def _plante_analytical_composition(doc: dict) -> tuple[dict[str, Decimal], object]:
    table1 = next(
        item
        for item in doc["experiments"]
        if item["experiment_id"] == "kms-vacuum-glass-series"
    )["sample"]["printed_composition"]["state"]["value"]
    analytical_wt = {
        name: as_decimal(value) for name, value in table1["analytical"].items()
    }
    return analytical_wt, wt_pct_to_mole_fraction(analytical_wt)


def _assert_plante_samples_use_analyzed_composition(
    result, expected_composition
) -> None:
    for experiment_id, bench in (
        ("kms-vacuum-glass-series", "kms"),
        ("tms-n2-glass-series", "tms"),
    ):
        migrated_id = next(
            key
            for key in result.experiments
            if key.endswith(f"::experiment::{experiment_id}")
        )
        experiment = result.experiments[migrated_id]
        assert experiment.bench_id.endswith(f"::bench::{bench}")
        initial = experiment.sample.initial_composition
        assert initial is not None and initial.state.is_value
        assert initial.locator is not None
        actual = dict(initial.state.value.components)
        expected = dict(expected_composition.components)
        assert set(actual) == set(expected) and len(actual) == 15
        assert all(
            abs(actual[name] - expected[name]) < Decimal("1e-11")
            for name in expected
        ), f"{experiment_id} sample composition differs from Table 1 analytical values"
        assert "analy" in initial.locator.note.lower()


def _assert_plante_observations_use_analyzed_composition(
    result, expected_composition
) -> None:
    tied_rows = {
        "plante_hastie_1983_table1_snw_glass_composition": "plante-1983-model-assay",
        "plante_hastie_1983_table3_mass_loss": "kms-vacuum-glass-series",
        "plante_hastie_1983_nabo2_activity_approx": "kms-vacuum-glass-series",
        "plante_hastie_1983_nabo2_activity_quoted": "kms-vacuum-glass-series",
        "plante_hastie_1983_libo2_activity_approx": "kms-vacuum-glass-series",
        "plante_hastie_1983_libo2_activity_quoted": "kms-vacuum-glass-series",
        "plante_hastie_1983_csbo2_activity_1200K": "kms-vacuum-glass-series",
        "plante_hastie_1983_csbo2_activity_quoted": "kms-vacuum-glass-series",
        "plante_hastie_1983_ru_re_sr_undetected": "kms-vacuum-glass-series",
        "plante_hastie_1983_o2_kms_figure_only": "kms-vacuum-glass-series",
        "plante_hastie_1983_o2_figure_only_quoted": "kms-vacuum-glass-series",
    }
    expected = dict(expected_composition.components)
    for source_id, experiment_id in tied_rows.items():
        observation = result.observations[
            f"kems-027-plante-hastie-1983::{source_id}"
        ]
        assert observation.experiment_id.endswith(
            f"::experiment::{experiment_id}"
        ), f"{source_id} is not independently bound to its source experiment"
        composition = observation.identity.composition
        if source_id == "plante_hastie_1983_table1_snw_glass_composition":
            assert composition is not None and composition.is_value, source_id
            actual = dict(composition.value.components)
            assert len(actual) == 15 and set(actual) == set(expected), source_id
            assert all(
                abs(actual[name] - expected[name]) < Decimal("1e-11")
                for name in expected
            ), f"{source_id} composition differs from Table 1 analytical values"
        else:
            assert composition is not None and composition.is_value, source_id
            assert (
                composition.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
            ), source_id
            if observation.identity.quantity.is_value:
                notices = [
                    notice
                    for notice in observation.notices
                    if INITIAL_CHARGE_ONLY_PROXY_NOTICE in notice.reason
                ]
                assert len(notices) == 1, source_id
                assert notices[0].kind is NoticeKind.SOURCE_DISAGREEMENT
        if source_id in {
            "plante_hastie_1983_ru_re_sr_undetected",
            "plante_hastie_1983_detection_limits_quoted",
        }:
            phase = observation.identity.species.phase
            assert phase.is_value and phase.value is Phase.G, source_id


def test_plante_section_4_1_detection_limits_have_no_vacuum_conditions() -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-027-plante-hastie-1983.yaml"
    migrator = migrate_one_extract(REPO_ROOT, path)

    observation = migrator.result.observations[
        "kems-027-plante-hastie-1983::plante_hastie_1983_detection_limits_quoted"
    ]
    experiment = migrator.result.experiments[observation.experiment_id]

    assert not experiment.experiment_id.endswith(
        "::experiment::kms-vacuum-glass-series"
    )
    assert not (
        experiment.method.is_value
        and experiment.method.value.value == "knudsen_effusion"
    )
    sweep_gas = experiment.pressure_environment.sweep_gas.state
    assert not (
        sweep_gas.is_value and sweep_gas.value.species in {None, "none", "vacuum"}
    )
    regime = experiment.pressure_environment.regime.regime_class
    assert not (regime.is_value and regime.value.value == "molecular")


@pytest.mark.parametrize(
    ("experiment_id", "bench"),
    (
        ("kms-vacuum-glass-series", "kms"),
        ("tms-n2-glass-series", "tms"),
    ),
)
def test_plante_glass_initials_use_analyzed_printed_map_by_name(
    experiment_id: str, bench: str
) -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-027-plante-hastie-1983.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    analytical_wt, expected = _plante_analytical_composition(doc)
    table1 = next(
        row
        for species in doc["species"].values()
        for row in species["observations"]
        if row["observation_id"] == "plante_hastie_1983_table1_snw_glass_composition"
    )
    assert table1["values"]["composition_wt_pct"] == {
        name: float(value) for name, value in analytical_wt.items()
    }

    migrator = migrate_one_extract(REPO_ROOT, path)
    migrated_id = next(
        key
        for key in migrator.result.experiments
        if key.endswith(f"::experiment::{experiment_id}")
    )
    experiment = migrator.result.experiments[migrated_id]

    assert experiment.bench_id.endswith(f"::bench::{bench}")
    # Table 1 already carries a typed initial; final map checks prove it survived selection.
    _assert_plante_samples_use_analyzed_composition(migrator.result, expected)
    _assert_plante_observations_use_analyzed_composition(migrator.result, expected)


@pytest.mark.parametrize(
    "experiment_id",
    ("kms-vacuum-glass-series", "tms-n2-glass-series"),
)
def test_round8_plante_initial_is_independent_of_selection_prose(
    experiment_id: str,
) -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-027-plante-hastie-1983.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    _, expected = _plante_analytical_composition(doc)
    experiment = next(
        item for item in doc["experiments"] if item["experiment_id"] == experiment_id
    )
    sample_payload = experiment["sample"]
    initial = sample_payload["initial_composition"]
    assert initial["state"]["tag"] == "value"
    original = _sample_from_plain(sample_payload, experiment_id=experiment_id)

    inputs = initial["inference"]["inputs"]
    selection_note = next(
        index for index, value in enumerate(inputs) if "column selected" in value
    )
    inputs[selection_note] = "No nominal column selected; analytical is not a selector"
    changed_prose = _sample_from_plain(sample_payload, experiment_id=experiment_id)

    original_initial = original.initial_composition
    changed_initial = changed_prose.initial_composition
    assert original_initial is not None and original_initial.state.is_value
    assert changed_initial is not None
    assert changed_initial.state == original_initial.state
    expected_initial = replace(
        original_initial,
        state=replace(original_initial.state, value=expected),
    )
    assert not migrate_module._initial_compositions_conflict(
        original_initial, expected_initial
    )


def test_round8_existing_typed_initial_beats_printed_column_and_prose() -> None:
    sample = _sample_from_plain(
        {
            "initial_composition": {
                "state": {
                    "tag": "value",
                    "value": {
                        "basis": "printed_oxides",
                        "amount_basis": "mole_fraction",
                        "components": [["SiO2", "0.6"], ["MgO", "0.4"]],
                    },
                },
                "inference": {
                    "relation": "identity",
                    "inputs": ["analytical column selected as the start"],
                    "output_unit": "mole_fraction",
                },
            },
            "printed_composition": {
                "state": {
                    "tag": "value",
                    "value": {
                        "analytical": {"SiO2": "20", "MgO": "80"},
                        "nominal": {"SiO2": "80", "MgO": "20"},
                    },
                }
            },
        }
    )

    assert sample.initial_composition is not None
    assert to_plain(sample.initial_composition)["state"]["value"]["components"] == [
        ["SiO2", "0.6"],
        ["MgO", "0.4"],
    ]


def test_round8_multiple_printed_columns_without_typed_initial_refuse() -> None:
    sample = _sample_from_plain(
        {
            "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
            "printed_composition": {
                "state": {
                    "tag": "value",
                    "value": {
                        "analytical": {"SiO2": "20", "MgO": "80"},
                        "nominal": {"SiO2": "80", "MgO": "20"},
                    },
                }
            },
        }
    )

    assert sample.initial_composition is not None
    assert not sample.initial_composition.state.is_value
    assert sample.initial_composition.state.reason == (
        "printed composition has multiple columns and no typed selection"
    )


def test_round9_composition_derivation_never_admits_an_untyped_map() -> None:
    oxide_map = {"SiO2": "60", "MgO": "40"}
    notes = (
        None,
        "No composition was derived",
        "SiO2 and K2O are NOT complements to 100; this sample contains MgO",
    )
    results = []
    for note in notes:
        values = {"composition_wt_pct": oxide_map}
        if note is not None:
            values["composition_derivation"] = note
        results.append(_composition_located_from_values(values, None))

    assert results == [None, None, None]


def test_round9_initial_charge_role_admits_map_and_keeps_note_as_provenance() -> None:
    note = "No composition was derived"
    result = _composition_located_from_values(
        {
            "composition_role": {
                "value": INITIAL_CHARGE_ONLY_PROXY_FLAG,
                "locator": {"table": "1"},
                "quote": "Starting glass, wt%",
            },
            "composition_wt_pct": {"SiO2": "60", "MgO": "40"},
            "composition_derivation": note,
        },
        None,
    )

    assert result is not None and result.state.is_value
    assert result.state.value.components == wt_pct_to_mole_fraction(
        {"SiO2": Decimal("60"), "MgO": Decimal("40")}
    ).components
    assert result.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    assert result.inference is not None
    assert result.inference.relation == "wt_pct_to_mole_fraction"
    assert note in result.inference.inputs


def test_round10_datum_state_role_admits_measured_composition_without_proxy() -> None:
    result = _composition_located_from_values(
        {
            "composition_role": {
                "value": "datum_state",
                "locator": {"table": "2"},
                "quote": "1302 | 43.94 | 6.91E-7",
            },
            "composition_wt_pct": {"K2O": "43.94", "SiO2": "56.06"},
        },
        None,
    )

    assert result is not None and result.state.is_value
    assert result.state.value.components == wt_pct_to_mole_fraction(
        {"K2O": Decimal("43.94"), "SiO2": Decimal("56.06")}
    ).components
    assert result.state.value.proxy_flag is None


@pytest.mark.parametrize(
    ("oxide_map", "relation"),
    (
        (
            {"K2O": "43.94", "SiO2": "56.06"},
            "SiO2_wt_pct=100-K2O_wt_pct;wt_pct_to_mole_fraction",
        ),
        ({"K2O": "43.94", "SiO2": "56.05"}, "wt_pct_to_mole_fraction"),
        (
            {"K2O": "43.94", "SiO2": "56.06", "MgO": "0"},
            "wt_pct_to_mole_fraction",
        ),
    ),
)
def test_datum_state_binary_complement_relation_uses_decimal_structure(
    oxide_map, relation
) -> None:
    result = _composition_located_from_values(
        {
            "composition_role": "datum_state",
            "composition_wt_pct": oxide_map,
            "composition_derivation": (
                "SiO2 and K2O are not complements to 100; prose is provenance only"
            ),
        },
        None,
    )

    assert result is not None and result.state.is_value
    assert result.inference is not None
    assert result.inference.relation == relation


def test_round10_plante_1979_table_row_keeps_datum_state_composition(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(tmp_path, "kems-042-plante-1979.yaml")
    observation = next(
        row
        for observation_id, row in result.observations.items()
        if observation_id.endswith("plante1979_table2_s1104_r001_quoted")
    )
    composition = (observation.point_conditions or {}).get("composition")

    assert composition is not None and composition.state.is_value
    assert composition.state.value.proxy_flag is None
    from simulator.battery import score as score_module

    assert score_module._initial_charge_composition_notice(observation) is None


def test_round9_catalogue_composition_note_does_not_change_admission() -> None:
    source = REPO_ROOT / "data/literature/extracts/kems-027-plante-hastie-1983.yaml"
    original_load = migrate_module.load_yaml
    outcomes = []
    for note in (
        None,
        "No composition was derived",
        "SiO2 and K2O are NOT complements to 100; this sample contains MgO",
    ):
        document = deepcopy(FIXTURE_EXTRACT)
        row = document["species"]["Na"]["observations"][0]
        row["values"].update(
            {
                "composition_from_sample_catalog": True,
                "sample_oxide_composition_wt_pct": {"SiO2": "60", "MgO": "40"},
                "composition_source": "catalogue",
            }
        )
        row["values"]["series"] = row["values"]["series"][:1]
        conditions = _conditions()
        conditions.pop("composition")
        conditions.pop("printed_composition")
        conditions["temperature_K"] = _located(
            {"kind": "point", "point": "1200.0"}
        )
        row["values"]["series"][0]["point_conditions"] = conditions
        if note is not None:
            row["values"]["composition_derivation"] = note

        def load_fixture(candidate):
            return document if candidate == source else original_load(candidate)

        with patch.object(
            migrate_module,
            "load_yaml",
            load_fixture,
        ):
            migrator = migrate_one_extract(REPO_ROOT, source)
            migrator.finalize()

        observation = next(iter(migrator.result.observations.values()))
        experiment = migrator.result.experiments[observation.experiment_id]
        composition = (observation.point_conditions or {}).get("composition")
        inputs = collect_consumer_inputs(experiment, _bench(), observation)
        requests = engine_point_requests(inputs)
        outcomes.append(
            (
                None
                if composition is None or not composition.state.is_value
                else tuple(sorted(composition.state.value.components)),
                tuple(
                    (request.readiness.status.value, request.payload is not None)
                    for request in requests
                ),
                ()
                if composition is None or composition.inference is None
                else composition.inference.inputs,
            )
        )

    expected_components = tuple(
        sorted(
            wt_pct_to_mole_fraction(
                {"SiO2": Decimal("60"), "MgO": Decimal("40")}
            ).components
        )
    )
    expected_outcome = (expected_components, (("ready", True),) * 7)
    assert [(components, requests) for components, requests, _ in outcomes] == [
        expected_outcome
    ] * 3
    for note, (_, _, derivation_inputs) in zip(
        (
            None,
            "No composition was derived",
            "SiO2 and K2O are NOT complements to 100; this sample contains MgO",
        ),
        outcomes,
        strict=True,
    ):
        if note is not None:
            assert note in derivation_inputs


def test_plante_fig19_points_keep_pooled_sample_unknown_and_gas_phase() -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-027-plante-hastie-1983.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    migrator = migrate_one_extract(REPO_ROOT, path)
    source_points = {
        row["observation_id"]: row["values"]["points"]
        for species in doc["species"].values()
        for row in species["observations"]
        if row["observation_id"]
        in {
            "plante_hastie_1983_fig19_nabo2_logP_ls",
            "plante_hastie_1983_fig19_libo2_logP_ls",
            "plante_hastie_1983_fig19_csbo2_logP_ls",
        }
    }
    fit_points = [
        observation
        for observation in migrator.result.observations.values()
        if "::T=" in observation.observation_id
        and any(
            name in observation.observation_id
            for name in (
                "fig19_nabo2_logP_ls",
                "fig19_libo2_logP_ls",
                "fig19_csbo2_logP_ls",
            )
        )
    ]

    assert len(fit_points) == 25
    for source_id, points in source_points.items():
        migrated = [
            observation
            for observation in fit_points
            if f"::{source_id}::T=" in observation.observation_id
        ]
        assert len(migrated) == len(points)
        expected_temperatures = {as_decimal(point["T_K"]) for point in points}
        assert all("T_C" not in point for point in points)
        assert {
            observation.identity.temperature_K.value
            for observation in migrated
            if observation.identity.temperature_K is not None
            and observation.identity.temperature_K.is_value
        } == expected_temperatures
        for observation in migrated:
            temperature = (observation.point_conditions or {}).get("temperature_K")
            assert temperature is not None and temperature.state.is_value
            assert temperature.state.value in expected_temperatures
            assert temperature.locator is not None
    assert all(
        observation.identity.species.phase.is_value
        and observation.identity.species.phase.value is Phase.G
        for observation in fit_points
    )
    assert all(
        observation.identity.composition is None
        or observation.identity.composition.is_unknown
        for observation in fit_points
    )
    assert all(
        "without per-point sample labels" in observation.locator.note
        for observation in fit_points
    )
    assert all(
        not observation.experiment_id.endswith(
            ("::experiment::kms-vacuum-glass-series", "::experiment::tms-n2-glass-series")
        )
        for observation in fit_points
    )
    o2_figure = migrator.result.observations[
        "kems-027-plante-hastie-1983::plante_hastie_1983_o2_figure_only_quoted"
    ]
    assert o2_figure.value.kind is ValueKind.UNAVAILABLE
    assert o2_figure.admission.status is AdmissionStatus.ADMITTED
    assert o2_figure.admission.reason == "admission_from_legacy_token:figure_only"
    assert o2_figure.evidence.class_.is_value
    assert o2_figure.evidence.class_.value is EvidenceClass.FIGURE_ONLY
    assert o2_figure.identity.species.phase.is_value
    assert o2_figure.identity.species.phase.value is Phase.G


def test_composition_mass_percent_keeps_feot_until_owner_conversion() -> None:
    ambiguous: list[str] = []
    assert migrate_module._oxide_map_from_mapping(
        {
            "composition_mass_percent": {
                "SiO2": Decimal("50"),
                "FeOT": Decimal("20"),
                "FeO": Decimal("30"),
            }
        },
        refusal_reason=ambiguous,
    ) is None
    assert ambiguous == ["ambiguous total iron components: FeOT with FeO"]

    wt = migrate_module._oxide_map_from_mapping(
        {
            "composition_mass_percent": {
                "SiO2": Decimal("50"),
                "FeOT": Decimal("20"),
                "MgO": Decimal("30"),
            }
        }
    )
    assert wt is not None and set(wt) == {"SiO2", "FeOT", "MgO"}
    converted = wt_pct_to_mole_fraction(wt)
    assert "FeO" in dict(converted.components)
    derivation = wt_pct_to_mole_fraction_derivation(wt, None)
    assert "FeOT (total iron) treated as FeO; printed key FeOT" in derivation.inputs


def test_declared_composition_map_refuses_combined_alkali_label_by_name() -> None:
    source = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/engelschion-2020-eac1a-simulant.yaml").read_text()
    )
    values = next(
        item["values"]
        for species in source["species"].values()
        for category in ("observations", "context")
        for item in species.get(category, [])
        if item["observation_id"] == "engelschion_2020_eac_xrf_composition"
    )
    refusal: list[str] = []
    assert _oxide_map_from_mapping(
        {"composition_wt_pct": values["composition_wt_pct"]},
        refusal_reason=refusal,
    ) is None
    # Green refused the combined label, so (a) outranks the partial-analysis (b) reason.
    assert refusal == [
        "partial analysis contains unsupported component(s) above 0.5 wt%: "
        "Na2O_plus_K2O=4.2 wt%"
    ]


def test_refused_nested_composition_does_not_absorb_sibling_conditions() -> None:
    refusal: list[str] = []
    values = {
        "quantity": "composition",
        "composition_wt_pct": {"SiO2": "55", "MgO": "40", "XxO": "10"},
        "p_atm": "0.2",
        "delta_IW": "-1.0",
        "run": 7,
    }

    assert (
        migrate_module._initial_oxide_map_from_values(
            values, refusal_reason=refusal, declared_map=True
        )
        is None
    )
    assert len(refusal) == 1
    assert "XxO=10 wt%" in refusal[0]
    assert "p_atm" not in refusal[0]
    assert "delta_IW" not in refusal[0]
    assert "run" not in refusal[0]


def test_declared_unknown_label_counts_as_dropped_mass() -> None:
    printed = {
        "SiO2": "60",
        "MgO": "40",
        "unknown-component": "40",
    }
    refusal: list[str] = []
    assert _initial_oxide_map_from_values(
        {"composition_wt_pct": printed},
        refusal_reason=refusal,
        declared_map=True,
    ) is None
    assert refusal == [
        "partial analysis contains unsupported component(s) above 0.5 wt%: "
        "unknown-component=40 wt%"
    ]

    sample = sample_from_equipment(
        {},
        values={
            "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
            "composition_wt_pct": printed,
        },
    )

    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown
    assert (
        "partial analysis contains unsupported component(s) above 0.5 wt%: "
        "unknown-component=40 wt%"
    ) in sample.initial_composition.state.reason


def test_declared_unknown_trace_projects_with_notice() -> None:
    source = {
        "composition_wt_pct": {
            "SiO2": "59.7",
            "MgO": "40",
            "unknown-component": "0.3",
        }
    }
    wt = _initial_oxide_map_from_values(
        source,
        declared_map=True,
    )
    assert wt == {"SiO2": Decimal("59.7"), "MgO": Decimal("40")}
    notice = _projection_notice_from_printed_map(
        wt,
        closure_context=source,
        quantity=Quantity.ACTIVITY,
        origin="fixture",
        declared_component_map=source["composition_wt_pct"],
    )
    assert notice is not None
    assert notice.dropped == ("unknown-component",)
    assert "unknown-component=0.3 wt%" in notice.reason


def test_scalar_reserved_metadata_in_explicit_map_is_malformed() -> None:
    rejected_map = {
        "SiO2": "50",
        "MgO": "49",
        "basis": "1",
    }
    refusal: list[str] = []
    classification: list[migrate_module._CompositionRefusal] = []
    assert _oxide_map_from_mapping(
        {"composition_wt_pct": rejected_map},
        refusal_reason=refusal,
        refusal_classification=classification,
    ) is None
    # The record format reserves basis, so scalar content is malformed and unflagged.
    assert refusal == [
        "composition map has a scalar value under reserved key 'basis'"
    ]
    assert len(classification) == 1 and not classification[0].closure_refusal

    string_source = {
        "composition_wt_pct": {
            "SiO2": "50",
            "MgO": "50",
            "basis": "oxide",
        }
    }
    # The string basis remains metadata and is ignored inside the explicit map.
    assert _oxide_map_from_mapping(string_source) == {
        "SiO2": Decimal("50"),
        "MgO": Decimal("50"),
    }


def test_nested_printed_composition_walk_metadata_is_value_aware() -> None:
    rejected_context = {
        "point_conditions": {
            "printed_composition": {
                "SiO2": "50",
                "MgO": "50",
                "note": "0.51",
            }
        }
    }
    converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": Decimal("50"), "MgO": Decimal("50")},
        closure_context=rejected_context,
    )
    # Green accepted the oxide map because it never read this nested note; m1 flags its >0.5 wt% contribution.
    assert converted is None
    assert refusal is not None and refusal.closure_refusal
    assert "note=0.51 wt%" in refusal.reason

    trace_context = {
        "point_conditions": {
            "printed_composition": {
                "SiO2": "49.85",
                "MgO": "49.85",
                "note": "0.3",
            }
        }
    }
    trace, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": Decimal("49.85"), "MgO": Decimal("49.85")},
        closure_context=trace_context,
    )
    # Green accepted the oxide map without reading the nested note; m1 accepts and discloses its trace.
    assert refusal is None and trace is not None
    notice = _projection_notice_from_printed_map(
        {"SiO2": Decimal("49.85"), "MgO": Decimal("49.85")},
        closure_context=trace_context,
        quantity=Quantity.ACTIVITY,
        origin="fixture",
    )
    assert notice is not None and notice.dropped == ("note",)
    assert "note=0.3 wt%" in notice.reason

    text_context = {
        "point_conditions": {
            "printed_composition": {"SiO2": "50", "MgO": "50", "note": "text"}
        }
    }
    text_result, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": Decimal("50"), "MgO": Decimal("50")},
        closure_context=text_context,
    )
    # Green accepted the oxide map without reading this non-numeric nested note; m1 ignores the metadata.
    assert refusal is None and text_result is not None


def test_declared_flat_map_counts_numeric_unsupported_entries() -> None:
    rejected = {
        "SiO2": "50",
        "MgO": "49",
        "unknown-component": "1",
    }
    refusal: list[str] = []
    classification: list[migrate_module._CompositionRefusal] = []
    assert _oxide_map_from_mapping(
        rejected,
        refusal_reason=refusal,
        refusal_classification=classification,
        declared_map=True,
    ) is None
    # Green read and refused the unsupported numeric label, so the refusal is unflagged (a).
    assert refusal == [
        "partial analysis contains unsupported component(s) above 0.5 wt%: "
        "unknown-component=1 wt%"
    ]
    assert len(classification) == 1 and not classification[0].closure_refusal

    trace = {
        "SiO2": "50.2",
        "MgO": "49.5",
        "unknown-component": "0.3",
    }
    parsed = _oxide_map_from_mapping(trace, declared_map=True)
    assert parsed == {"SiO2": Decimal("50.2"), "MgO": Decimal("49.5")}
    notice = _projection_notice_from_printed_map(
        parsed,
        closure_context=trace,
        quantity=Quantity.ACTIVITY,
        origin="fixture",
        declared_component_map=trace,
    )
    # Green accepted the trace label; the approved rule accepts it with disclosure.
    assert notice is not None and notice.dropped == ("unknown-component",)
    assert "unknown-component=0.3 wt%" in notice.reason


def test_declared_flat_map_counts_bare_phosphorus() -> None:
    values = {"SiO2": "50", "MgO": "49", "P": "1"}
    refusal: list[str] = []
    classification: list[migrate_module._CompositionRefusal] = []
    assert _oxide_map_from_mapping(
        values,
        refusal_reason=refusal,
        refusal_classification=classification,
        declared_map=True,
    ) is None
    # Green accepted elemental P as a non-oxide; its >0.5 wt% mass is a flagged closure refusal (b).
    assert refusal == [
        "partial analysis contains unsupported component(s) above 0.5 wt%: "
        "P=1 wt%"
    ]
    assert len(classification) == 1 and classification[0].closure_refusal


def test_formula_unknown_trace_projects_with_notice() -> None:
    source = {
        "composition_wt_pct": {
            "SiO2": "49.85",
            "MgO": "49.85",
            "XxO": "0.3",
        }
    }
    wt = _initial_oxide_map_from_values(source, declared_map=True)
    assert wt == {"SiO2": Decimal("49.85"), "MgO": Decimal("49.85")}

    notice = _projection_notice_from_printed_map(
        wt,
        closure_context=source,
        quantity=Quantity.ACTIVITY,
        origin="fixture",
        declared_component_map=source["composition_wt_pct"],
    )

    assert notice is not None
    assert notice.dropped == ("XxO",)
    assert "XxO=0.3 wt%" in notice.reason


def test_unknown_formula_at_half_wt_percent_projects_with_notice() -> None:
    printed = {
        "SiO2": "49.75",
        "MgO": "49.75",
        "XxO": "0.5",
        "sum_wt_pct": "100",
    }
    result, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": Decimal("49.75"), "MgO": Decimal("49.75")},
        closure_context={"composition_wt_pct": printed},
        declared_component_map=printed,
    )

    assert result is not None and refusal is None
    notice = _projection_notice_from_printed_map(
        {"SiO2": Decimal("49.75"), "MgO": Decimal("49.75")},
        closure_context={"composition_wt_pct": printed},
        quantity=Quantity.ACTIVITY,
        origin="fixture",
        declared_component_map=printed,
    )
    assert notice is not None
    assert notice.kind is NoticeKind.COMPOSITION_PROJECTED
    assert notice.dropped == ("XxO",)
    assert "XxO=0.5 wt%" in notice.reason
    assert "sum_wt_pct" not in notice.reason


def test_unknown_formula_just_above_half_wt_percent_refuses() -> None:
    printed = {
        "SiO2": "49.745",
        "MgO": "49.745",
        "XxO": "0.51",
        "sum_wt_pct": "100",
    }
    result, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": Decimal("49.745"), "MgO": Decimal("49.745")},
        closure_context={"composition_wt_pct": printed},
        declared_component_map=printed,
    )

    assert result is None and refusal is not None
    assert "XxO=0.51 wt%" in refusal.reason
    assert "sum_wt_pct" not in refusal.reason


def test_bao_at_two_wt_percent_refuses_as_unsupported_print_form() -> None:
    printed = {"SiO2": "49", "MgO": "49", "BaO": "2", "sum_wt_pct": "100"}
    result, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": Decimal("49"), "MgO": Decimal("49"), "BaO": Decimal("2")},
        closure_context={"composition_wt_pct": printed},
        declared_component_map=printed,
    )

    assert result is None and refusal is not None
    assert isinstance(refusal, migrate_module._CompositionRefusal)
    assert refusal.reason.startswith("mass-percent composition is not usable:")
    assert "BaO=2 wt%" in refusal.reason


def test_standalone_conversion_does_not_drop_without_notice_channel() -> None:
    with pytest.raises(ValueError, match="XxO=0.3 wt%"):
        wt_pct_to_mole_fraction(
            {
                "SiO2": Decimal("59.7"),
                "MgO": Decimal("40"),
                "XxO": Decimal("0.3"),
            }
        )


@pytest.mark.parametrize("has_quantity", (False, True))
@pytest.mark.parametrize("has_closure_context", (False, True))
@pytest.mark.parametrize("has_unknown_oxide", (False, True))
def test_initial_map_declaredness_comes_from_named_field_structure(
    has_quantity: bool,
    has_closure_context: bool,
    has_unknown_oxide: bool,
) -> None:
    flat_row: dict[str, object] = {
        "SiO2": "60",
        "MgO": "40",
        "p_Pa": "101325",
        "invT_times_1e4_K_inv": "5.2",
        "residual": "0.03",
    }
    if has_quantity:
        flat_row["quantity"] = "composition"
    if has_unknown_oxide:
        flat_row["XxO"] = "10"
    refusal: list[str] = []
    if has_closure_context:
        parsed = _initial_oxide_map_from_values(
            flat_row,
            refusal_reason=refusal,
            declared_map=True,
            closure_context=flat_row,
        )
    else:
        parsed = _initial_oxide_map_from_values(
            flat_row, refusal_reason=refusal, declared_map=True
        )

    if has_unknown_oxide:
        assert parsed is None
        assert len(refusal) == 1 and "XxO=10 wt%" in refusal[0]
    else:
        assert parsed == {"SiO2": Decimal("60"), "MgO": Decimal("40")}
        assert refusal == []


def test_named_initial_map_unknown_mass_is_refused_and_trace_is_noticed() -> None:
    rejected = {
        "composition_wt_pct": {
            "SiO2": "60",
            "MgO": "40",
            "unknown-component": "40",
        }
    }
    refusal: list[str] = []
    assert _initial_oxide_map_from_values(
        rejected, refusal_reason=refusal, declared_map=True
    ) is None
    assert len(refusal) == 1 and "unknown-component=40 wt%" in refusal[0]

    trace = {
        "composition_wt_pct": {
            "SiO2": "59.7",
            "MgO": "40",
            "unknown-component": "0.3",
        }
    }
    parsed = _initial_oxide_map_from_values(trace, declared_map=True)
    assert parsed == {"SiO2": Decimal("59.7"), "MgO": Decimal("40")}
    notice = _projection_notice_from_printed_map(
        parsed,
        closure_context=trace,
        quantity=Quantity.ACTIVITY,
        origin="fixture",
        declared_component_map=trace["composition_wt_pct"],
    )
    assert notice is not None and notice.dropped == ("unknown-component",)
    assert "unknown-component=0.3 wt%" in notice.reason


def test_merge_preserves_selected_initial_without_incoming_initial() -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-010-richter-2007.yaml"
    source = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw_experiment = next(
        item for item in source["experiments"] if item["experiment_id"] == "cai-r3-12"
    )
    sample = replace(
        tabulation_experiment().sample,
        initial_composition=migrate_module._composition_located_from_plain(
            raw_experiment["sample"]["initial_composition"]
        ),
        printed_composition=migrate_module._located_from_plain(
            raw_experiment["sample"]["printed_composition"], lambda value: value
        ),
    )
    existing = replace(
        tabulation_experiment("richter-cai-r3-12"), sample=sample
    )
    starting = existing.sample.initial_composition
    assert starting is not None and starting.state.is_value
    incoming = replace(sample, initial_composition=None)

    merged = migrate_module._merge_experiment_lab_params(
        existing,
        incoming,
        existing.apparatus,
        existing.pressure_environment,
    )

    assert merged.sample.initial_composition == starting


def test_noncomposition_values_in_britt_plante_and_van_limpt_are_ignored() -> None:
    cases = (
        ("britt-2019-asteroid-simulants", "britt_2019_tga_ega_thermal_program"),
        ("kems-200-ueshima-1983", "ueshima_1983_femo_table2_epma"),
        (
            "kems-046-van-limpt-2007",
            "van_limpt_2007_setup_c_and_sodium_conditions",
        ),
    )
    for source, observation_id in cases:
        doc = yaml.safe_load(
            (REPO_ROOT / "data/literature/extracts" / f"{source}.yaml").read_text()
        )
        values = next(
            observation["values"]
            for species in (doc.get("species") or {}).values()
            for observation in (species.get("observations") or [])
            if observation.get("observation_id") == observation_id
        )
        refusal: list[str] = []
        assert _initial_oxide_map_from_values(
            values, refusal_reason=refusal
        ) is None
        assert refusal == [], observation_id


@pytest.mark.parametrize("include_parent_map", [False, True])
def test_markova_point_unsupported_map_refuses_without_parent_fallback(
    include_parent_map: bool,
) -> None:
    from simulator.battery.waypoints import normalized_composition
    from tests.battery.test_waypoints import _bench

    path = REPO_ROOT / "data/literature/extracts/kems-025-markova-1983.yaml"
    doc = migrate_module.load_yaml(path)
    raw = next(
        observation
        for body in doc["species"].values()
        for observation in body.get("observations", [])
        if any(
            "composition_wt_pct" in point
            for point in observation.get("values", {}).get("points", [])
        )
    )
    point = next(
        point
        for point in raw["values"]["points"]
        if "composition_wt_pct" in point
    )
    if include_parent_map:
        raw["values"]["composition_wt_pct"] = dict(
            point["composition_wt_pct"]
        )
    else:
        raw["values"].pop("composition_wt_pct", None)
    point["composition_wt_pct"] = dict(
        point["composition_wt_pct"], XxO=10
    )
    expected_printed_map = {
        name: Decimal(str(amount))
        for name, amount in point["composition_wt_pct"].items()
    }
    expected_printed_map["XxO"] = Decimal("10")
    prefix = f"{doc['source_id']}::{raw['observation_id']}"
    target_t = migrate_module.as_decimal(point["T_C"]) + Decimal("273.15")
    migrator = Migrator(REPO_ROOT)
    original_load_yaml = migrate_module.load_yaml
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            migrate_module,
            "load_yaml",
            lambda candidate: doc if candidate == path else original_load_yaml(candidate),
        )
        migrator._migrate_extract(path)

    row = next(
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.startswith(prefix)
        and observation.identity.temperature_K.value == target_t
    )
    composition = row.identity.composition
    assert composition is not None and composition.is_unknown
    assert composition.reason is not None
    assert "unsupported component" in composition.reason
    printed = row.point_conditions["printed_composition"]
    assert printed.state.is_value and printed.state.value == expected_printed_map
    condition = row.point_conditions["composition"]
    assert condition.state.is_unknown
    assert "unsupported component" in condition.state.reason
    waypoint = normalized_composition(
        migrator.result.experiments[row.experiment_id], _bench(), row
    )
    assert waypoint.selected is None
    assert waypoint.absence is not None


def test_markova_invalid_point_composition_stays_refused_under_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dropping a component refusal cannot promote the initial charge to a datum."""
    from simulator.battery.waypoints import normalized_composition
    from tests.battery.test_waypoints import _bench

    path = REPO_ROOT / "data/literature/extracts/kems-025-markova-1983.yaml"
    doc = migrate_module.load_yaml(path)
    raw = next(
        observation
        for body in doc["species"].values()
        for observation in body.get("observations", [])
        if any(
            "composition_wt_pct" in point
            for point in observation.get("values", {}).get("points", [])
        )
    )
    point = next(
        point
        for point in raw["values"]["points"]
        if "composition_wt_pct" in point
    )
    raw["values"]["composition_wt_pct"] = dict(point["composition_wt_pct"])
    point["composition_wt_pct"] = dict(point["composition_wt_pct"], XxO=10)
    original_parse = migrate_module._oxide_map_from_mapping

    def discard_refusal(
        obj,
        *,
        refusal_reason=None,
        refusal_classification=None,
        declared_map=False,
        declared_component_map=None,
        closure_context=None,
        preserve_printed_map_on_refusal=False,
    ):
        return original_parse(
            obj,
            declared_map=declared_map,
            declared_component_map=declared_component_map,
            closure_context=closure_context,
            preserve_printed_map_on_refusal=preserve_printed_map_on_refusal,
        )

    monkeypatch.setattr(migrate_module, "_oxide_map_from_mapping", discard_refusal)
    original_load_yaml = migrate_module.load_yaml
    monkeypatch.setattr(
        migrate_module,
        "load_yaml",
        lambda candidate: doc if candidate == path else original_load_yaml(candidate),
    )
    target_t = migrate_module.as_decimal(point["T_C"]) + Decimal("273.15")
    migrator = migrate_one_extract(REPO_ROOT, path)
    prefix = f"{doc['source_id']}::{raw['observation_id']}"
    row = next(
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.startswith(prefix)
        and observation.identity.temperature_K.value == target_t
    )
    assert row.identity.composition.is_unknown
    assert "XxO" in row.identity.composition.reason
    assert normalized_composition(
        migrator.result.experiments[row.experiment_id], _bench(), row
    ).selected is None


def test_plante_declared_map_mutation_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dropping declaration at the composition owner erases Plante lineage."""
    doc = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/kems-042-plante-1979.yaml").read_text()
    )
    values = next(
        observation["values"]
        for species in doc["species"].values()
        for observation in species["observations"]
        if observation["observation_id"]
        == "plante1979_table2_s1123_r030_quoted"
    )
    original_reader = migrate_module._initial_oxide_map_from_values

    def drop_declaration(
        values,
        *,
        refusal_reason=None,
        declared_map=False,
        declared_component_map=None,
        closure_context=None,
    ):
        return original_reader(
            values,
            refusal_reason=refusal_reason,
            declared_map=False,
            declared_component_map=declared_component_map,
            closure_context=closure_context,
        )

    monkeypatch.setattr(
        migrate_module, "_initial_oxide_map_from_values", drop_declaration
    )
    assert _composition_located_from_values(values, None) is None


def test_wt_composition_declaration_requires_a_component_map() -> None:
    yakovlev = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/kems-029-yakovlev-shornikov-2011.yaml").read_text()
    )
    vapor_values = next(
        observation["values"]
        for species in yakovlev["species"].values()
        for observation in species["observations"]
        if observation["observation_id"]
        == "yakovlev_shornikov_2011_complementary_vapor_wt_pct"
    )
    assert not _declared_wt_composition_point_map(
        vapor_values, "wt percent as published"
    )

    nasa = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/nasa-tm-2024-simulant-guide.yaml").read_text()
    )
    table_values = next(
        observation["values"]
        for observation in nasa["species"]["lunar_regolith_simulants"]["observations"]
        if observation["observation_id"] == "nasa_tm_2024_table6_apollo_bulk_chemistry"
    )
    assert _declared_wt_composition_point_map(table_values, "wt.% as printed")


def test_wt_percent_derivation_ignores_printed_totals() -> None:
    derivation = wt_pct_to_mole_fraction_derivation(
        {
            "SiO2": Decimal("50"),
            "MgO": Decimal("49"),
            "Total": Decimal("99"),
        },
        None,
    )

    assert "M_Total_g_mol" not in dict(derivation.parameters)


def test_nested_map_counts_numeric_conditions_but_flat_row_skips_them() -> None:
    components = {"SiO2": Decimal("60"), "MgO": Decimal("40")}
    refusal: list[str] = []
    assert _initial_oxide_map_from_values(
        {"composition_wt_pct": {**components, "T_C": 0, "mass_loss_wt_pct": 10}},
        refusal_reason=refusal,
    ) is None
    assert len(refusal) == 1 and "mass_loss_wt_pct=10 wt%" in refusal[0]
    assert _initial_oxide_map_from_values(
        {**components, "mass_loss_wt_pct": 10}, declared_map=True
    ) == components


def test_declared_map_skips_sample_codes_flags_and_condition_fields() -> None:
    components = {"SiO2": Decimal("60"), "MgO": Decimal("40")}

    assert _initial_oxide_map_from_values(
        {
            "composition_wt_pct": components,
            "MS123": Decimal("10"),
            "is_initial": Decimal("1"),
            "T_C": Decimal("0"),
        }
    ) == components


def test_explicit_point_condition_composition_keeps_its_locator(
    tmp_path: Path,
) -> None:
    """A printed point-condition composition is the identity, at its own locator.

    Locator A is the composition table. Locator B is the observation table.
    A row oxide map must not replace A, and a row with no explicit point
    composition still anchors to its observation locator.
    """

    explicit = {"SiO2": "60", "MgO": "40"}
    conflicting_explicit = {"SiO2": "70", "MgO": "30"}
    conflicting_row = {"SiO2": "10", "MgO": "90"}
    row_only = {"SiO2": "55", "CaO": "45"}
    locator_a = {
        "page": 2,
        "table": "2",
        "note": "slag composition printed in Table 2",
    }
    locator_b = {
        "page": 8,
        "table": "6",
        "note": "mass loss rate printed in Table 6",
    }

    def composition_condition(components: dict[str, str], locator: dict[str, object]):
        return {
            "state": {
                "tag": "value",
                "value": {
                    "amount_basis": "mass_percent",
                    "components": components,
                },
            },
            "locator": locator,
        }

    def observation(
        observation_id: str,
        *,
        locator: dict[str, object],
        point_composition: dict[str, object] | None,
        composition_wt_pct: dict[str, str] | None,
    ) -> dict[str, object]:
        values: dict[str, object] = {
            "quantity": "mass_loss_rate",
            "method_class": "measured_direct",
            "mass_loss_rate": "1.5",
            "T_C": 1300,
        }
        if composition_wt_pct is not None:
            values["composition_wt_pct"] = composition_wt_pct
        point_conditions: dict[str, object] = {
            "T_C": {
                "state": {"tag": "value", "value": 1300},
                "locator": locator,
            }
        }
        if point_composition is not None:
            point_conditions["composition"] = point_composition
        return {
            "observation_id": observation_id,
            "type": "rate_series",
            "locator": locator,
            "phase": "l",
            "units": "1/s",
            "values": values,
            "point_conditions": point_conditions,
        }

    document = {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {
            "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
            "doi": "10.1234/FIXTURE",
        },
        "extraction": {
            "method": "unit_test",
            "date": "2026-10-27",
            "worker": "pytest",
        },
        "review_status": "draft",
        "fidelity_samples": [],
        "species": {
            "slag": {
                "observations": [
                    observation(
                        "explicit-point-composition",
                        locator=locator_b,
                        point_composition=composition_condition(explicit, locator_a),
                        composition_wt_pct=None,
                    ),
                    observation(
                        "explicit-point-plus-row-map",
                        locator=locator_b,
                        point_composition=composition_condition(
                            conflicting_explicit, locator_a
                        ),
                        composition_wt_pct=conflicting_row,
                    ),
                    observation(
                        "row-map-only",
                        locator=locator_b,
                        point_composition=None,
                        composition_wt_pct=row_only,
                    ),
                ]
            }
        },
    }
    result = migrate(_write_min_tree(tmp_path / "base", document), write=False)

    def migrated(observation_id: str):
        return result.observations[f"fixture-source::{observation_id}"]

    explicit_row = migrated("explicit-point-composition")
    assert explicit_row.identity.composition is not None
    assert explicit_row.identity.composition.is_value
    assert explicit_row.identity.composition.value == wt_pct_to_mole_fraction(
        {name: Decimal(amount) for name, amount in explicit.items()}
    )
    explicit_condition = explicit_row.point_conditions["composition"]
    assert explicit_condition.state.value == explicit_row.identity.composition.value
    assert explicit_condition.locator is not None
    assert explicit_condition.locator.page == 2
    assert explicit_condition.locator.table == "2"
    assert explicit_condition.locator.note == locator_a["note"]
    assert explicit_row.locator is not None
    assert explicit_row.locator.page == 8
    assert explicit_row.locator.table == "6"

    conflict_row = migrated("explicit-point-plus-row-map")
    assert conflict_row.identity.composition is not None
    assert conflict_row.identity.composition.is_value
    assert conflict_row.identity.composition.value == wt_pct_to_mole_fraction(
        {name: Decimal(amount) for name, amount in conflicting_explicit.items()}
    )
    assert conflict_row.identity.composition.value != wt_pct_to_mole_fraction(
        {name: Decimal(amount) for name, amount in conflicting_row.items()}
    )
    conflict_condition = conflict_row.point_conditions["composition"]
    assert conflict_condition.locator is not None
    assert conflict_condition.locator.page == 2
    assert conflict_condition.locator.table == "2"
    assert conflict_condition.state.value == conflict_row.identity.composition.value

    row_only_observation = migrated("row-map-only")
    assert row_only_observation.identity.composition is not None
    assert row_only_observation.identity.composition.is_value
    assert row_only_observation.identity.composition.value == wt_pct_to_mole_fraction(
        {name: Decimal(amount) for name, amount in row_only.items()}
    )
    row_only_condition = row_only_observation.point_conditions["composition"]
    assert row_only_condition.locator is not None
    assert row_only_condition.locator.page == 8
    assert row_only_condition.locator.table == "6"
    assert row_only_condition.locator.note == locator_b["note"]

    mutated = deepcopy(document)
    mutated_components = mutated["species"]["slag"]["observations"][0][
        "point_conditions"
    ]["composition"]["state"]["value"]["components"]
    mutated_components["SiO2"] = "55"
    mutated_components["MgO"] = "45"
    mutated_result = migrate(
        _write_min_tree(tmp_path / "mutated", mutated), write=False
    )
    mutated_row = mutated_result.observations[
        "fixture-source::explicit-point-composition"
    ]
    assert mutated_row.identity.composition is not None
    assert mutated_row.identity.composition.value == wt_pct_to_mole_fraction(
        {"SiO2": Decimal("55"), "MgO": Decimal("45")}
    )
    assert mutated_row.identity.composition.value != explicit_row.identity.composition.value
    mutated_condition = mutated_row.point_conditions["composition"]
    assert mutated_condition.locator.page == 2
    assert mutated_condition.locator.table == "2"


def test_activity_row_without_numeric_point_keeps_explicit_point_composition(
    tmp_path: Path,
) -> None:
    """An activity refusal with no numeric point still keeps locator A.

    Seto Table 1 prints mol% on point_conditions and leaves activity null.
    The exploded-point copy never runs, so the parent identity must carry
    the explicit composition.
    """

    printed = {
        "basis": "printed_mole_percent",
        "amount_basis": "mole_percent",
        "components": [["SiO2", "84"], ["Na2O", "16"], ["CaO", "0"]],
    }
    locator_a = {"page": 2, "table": "1", "note": "row 1 composition"}
    locator_b = {"page": 4, "table": "3", "note": "activity row with no numeric point"}
    document = {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {
            "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
            "doi": "10.1234/FIXTURE",
        },
        "extraction": {
            "method": "unit_test",
            "date": "2026-10-27",
            "worker": "pytest",
        },
        "review_status": "draft",
        "fidelity_samples": [],
        "species": {
            "Na2O": {
                "observations": [
                    {
                        "observation_id": "activity-without-numeric-point",
                        "type": "activity_coefficient",
                        "locator": locator_b,
                        "T_K": "1473",
                        "phase": "l",
                        "units": "dimensionless",
                        "point_conditions": {
                            "composition": {
                                "state": {"tag": "value", "value": printed},
                                "locator": locator_a,
                            }
                        },
                        "values": {
                            "quantity": "activity",
                            "method_class": "quoted_attributed",
                            "status": "typed_refusal",
                            "reason": "no numeric activity point is printed",
                            "activity": None,
                        },
                    }
                ]
            }
        },
    }
    expected = migrate_module._composition_from_plain(printed)
    result = migrate(_write_min_tree(tmp_path / "base", document), write=False)
    row = result.observations["fixture-source::activity-without-numeric-point"]
    assert row.value.kind is not ValueKind.POINT
    assert row.identity.composition is not None
    assert row.identity.composition.is_value
    assert row.identity.composition.value == expected
    condition = row.point_conditions["composition"]
    assert condition.state.value == row.identity.composition.value
    assert condition.locator is not None
    assert condition.locator.page == 2
    assert condition.locator.table == "1"
    assert condition.locator.note == locator_a["note"]
    assert row.locator is not None
    assert row.locator.page == 4
    assert row.locator.table == "3"

    mutated = deepcopy(document)
    mutated_components = mutated["species"]["Na2O"]["observations"][0][
        "point_conditions"
    ]["composition"]["state"]["value"]["components"]
    mutated_components[0][1] = "80"
    mutated_components[1][1] = "20"
    mutated_printed = mutated["species"]["Na2O"]["observations"][0][
        "point_conditions"
    ]["composition"]["state"]["value"]
    mutated_result = migrate(
        _write_min_tree(tmp_path / "mutated", mutated), write=False
    )
    mutated_row = mutated_result.observations[
        "fixture-source::activity-without-numeric-point"
    ]
    assert mutated_row.identity.composition is not None
    assert mutated_row.identity.composition.value == migrate_module._composition_from_plain(
        mutated_printed
    )
    assert mutated_row.identity.composition.value != expected
    assert mutated_row.point_conditions["composition"].locator.page == 2
    assert mutated_row.point_conditions["composition"].locator.table == "1"


def test_exploded_activity_child_renormalizes_high_mass_percent_composition(
    tmp_path: Path,
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    parent = extract["species"]["Na"]["observations"][0]
    parent.update(
        {
            "type": "activity_coefficient",
            "phase": "l",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "method_class": "measured_direct",
                "series": [
                    {
                        "T_K": 1473,
                        "gamma": "0.5",
                        "composition_wt_pct": {
                            "SiO2": "55",
                            "MgO": "47.8",
                            "XxO": "0.2",
                        },
                        "locator": {"table": "2", "page": 3},
                    }
                ],
            },
        }
    )

    result = migrate(_write_min_tree(tmp_path / "exploded", extract), write=False)
    children = [
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith("fixture-source::na_psat::T=1473")
    ]
    assert len(children) == 1
    child = children[0]

    condition = child.point_conditions["composition"]
    assert condition.state.is_value
    composition = condition.state.value
    expected = wt_pct_to_mole_fraction(
        {"SiO2": Decimal("55"), "MgO": Decimal("47.8")}
    )
    actual = (
        composition
        if composition.amount_basis is AmountBasis.MOLE_FRACTION
        else wt_pct_to_mole_fraction(composition.as_map())
    )
    assert actual == expected
    projection_notices = [
        notice
        for notice in child.notices
        if notice.kind is NoticeKind.COMPOSITION_PROJECTED
    ]
    assert len(projection_notices) == 1
    projection_notice = projection_notices[0]
    assert projection_notice.dropped == ("XxO",)
    renormalization_notices = [
        notice
        for notice in child.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.band == "95-102 wt% kept oxide total"
    ]
    assert len(renormalization_notices) == 1
    renormalization_notice = renormalization_notices[0]
    assert renormalization_notice.original == Decimal("102.8")
    assert renormalization_notice.affected_quantities == (
        Quantity.ACTIVITY_COEFFICIENT,
    )
    assert "renormalized to 100 wt%" in renormalization_notice.reason
    assert "d-336 item 2" in renormalization_notice.reason
    carried = child.point_conditions["composition"]
    assert carried.inference is not None
    assert any(
        item.startswith(
            "projected trace components omitted from engine composition: XxO=0.2 wt%"
        )
        for item in carried.inference.inputs
    )
    assert any(
        item.startswith("projected trace mass fraction: ")
        for item in carried.inference.inputs
    )
    assert result.validation is not None
    assert not result.validation.hard_issues
    assert condition.locator is not None
    assert condition.locator.table == "2"
    assert condition.locator.page == 3


def test_exploded_children_recompute_renormalization_notice_after_closure(
    tmp_path: Path,
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    parent = extract["species"]["Na"]["observations"][0]
    parent.update(
        {
            "type": "activity_coefficient",
            "phase": "l",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "method_class": "measured_direct",
                "composition_wt_pct": {"SiO2": "55", "MgO": "49"},
                "series": [
                    {
                        "T_K": 1473,
                        "gamma": "0.5",
                    },
                    {
                        "T_K": 1573,
                        "gamma": "0.4",
                        "composition_wt_pct": {"SiO2": "56", "MgO": "50"},
                    },
                    {
                        "T_K": 1673,
                        "gamma": "0.3",
                        "composition_wt_pct": {"SiO2": "55", "MgO": "48"},
                    },
                    {
                        "T_K": 1773,
                        "gamma": "0.2",
                        "composition_wt_pct": {"SiO2": "52", "MgO": "48"},
                    },
                ],
            },
        }
    )

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    children = [
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith("fixture-source::na_psat::T=")
    ]
    inherited = next(
        child
        for child in children
        if child.identity.temperature_K.value == Decimal("1473")
    )
    refused = next(
        child
        for child in children
        if child.identity.temperature_K.value == Decimal("1573")
    )
    admitted = next(
        child
        for child in children
        if child.identity.temperature_K.value == Decimal("1673")
    )
    normalized = next(
        child
        for child in children
        if child.identity.temperature_K.value == Decimal("1773")
    )

    assert inherited.identity.composition is not None
    assert inherited.identity.composition.is_value
    inherited_notices = [
        notice
        for notice in inherited.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.band == "95-102 wt% kept oxide total"
    ]
    assert len(inherited_notices) == 1
    assert inherited_notices[0].original == Decimal("104")

    assert refused.identity.composition is not None
    refused_condition = refused.point_conditions["composition"]
    assert refused_condition.state.is_unknown
    assert not any(
        notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.band == "95-102 wt% kept oxide total"
        for notice in refused.notices
    )
    admitted_notices = [
        notice
        for notice in admitted.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.band == "95-102 wt% kept oxide total"
    ]
    assert len(admitted_notices) == 1
    assert admitted_notices[0].original == Decimal("103")
    assert normalized.identity.composition is not None
    assert normalized.identity.composition.is_value
    assert not any(
        notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.band == "95-102 wt% kept oxide total"
        for notice in normalized.notices
    )



@pytest.mark.parametrize(
    ("identity_fields", "catalogue"),
    (
        # Green refused the parallel ambiguous mass map and wrote unknown identity.
        pytest.param(
            {"composition_mol": {"SiO2": "0.5", "MgO": "0.5"}},
            False,
            id="green-refusal-overwrites-mole-identity",
        ),
        # Green refused the parallel ambiguous mass map and wrote unknown identity.
        pytest.param(
            {
                "composition_from_sample_catalog": True,
                "composition_source": "fixture catalogue source",
                "sample_oxide_composition_wt_pct": {"SiO2": "50", "MgO": "50"},
            },
            True,
            id="green-refusal-overwrites-catalogue-identity",
        ),
    ),
)
def test_unflagged_mass_refusal_overwrites_parallel_point_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identity_fields: dict[str, object],
    catalogue: bool,
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    parent = extract["species"]["Na"]["observations"][0]
    parent.update(
        {
            "type": "activity_coefficient",
            "phase": "l",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "method_class": "measured_direct",
                "series": [
                    {
                        "T_K": 1473,
                        "gamma": "0.5",
                        **identity_fields,
                        "composition_wt_pct": {
                            "SiO2": "50",
                            "FeO": "20",
                            "FeOT": "30",
                        },
                    }
                ],
            },
        }
    )
    catalogue_calls: list[object] = []
    if catalogue:
        valid_catalogue = _catalogue_composition_located_from_values(
            {
                "composition_from_sample_catalog": True,
                "sample_oxide_composition_wt_pct": {"SiO2": "50", "MgO": "50"},
            },
            None,
        )
        assert valid_catalogue is not None

        def return_catalogue(values: object, locator: Locator | None):
            catalogue_calls.append(values)
            return replace(valid_catalogue, locator=locator)

        monkeypatch.setattr(
            migrate_module,
            "_catalogue_composition_located_from_values",
            return_catalogue,
        )

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    child = next(
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith("fixture-source::na_psat::T=1473")
    )

    if catalogue:
        assert catalogue_calls
    assert child.identity.composition is not None
    assert child.identity.composition.is_unknown
    assert child.identity.composition.reason == (
        "ambiguous total iron components: FeOT with FeO"
    )


def test_bulk_observation_withholds_unsupported_composition_with_key_reason(
    tmp_path: Path,
) -> None:
    root = _write_min_tree(
        tmp_path,
        {
            "schema_version": "literature_extract.v1",
            "source_id": "fixture-source",
            "source": {
                "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
                "doi": "10.1234/FIXTURE",
            },
            "extraction": {
                "method": "unit_test",
                "date": "2026-09-19",
                "worker": "pytest",
            },
            "review_status": "draft",
            "fidelity_samples": [],
            "species": {
                "MLS-1A": {
                    "observations": [
                        {
                            "observation_id": "unsupported-composition",
                            "type": "measurement",
                            "locator": {"table": "1", "page": 3},
                            "phase": "mixed_simulants",
                            "units": "%",
                            "values": {
                                "quantity": "mass_loss_fraction",
                                "method_class": "measured_direct",
                                "mass_loss_fraction": 0.2,
                                "composition_wt_pct": {
                                    "SiO2": 50,
                                    "MgO": 40,
                                    "XxO": 10,
                                },
                            },
                        }
                    ]
                }
            },
        },
    )
    result = migrate(root, write=False)
    observation = result.observations[
        "fixture-source::unsupported-composition"
    ]

    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    assert "XxO" in observation.identity.composition.reason


def test_nonbulk_observation_identity_keeps_unknown_component_reason(
    tmp_path: Path,
) -> None:
    root = _write_min_tree(
        tmp_path,
        {
            "schema_version": "literature_extract.v1",
            "source_id": "fixture-source",
            "source": {
                "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
                "doi": "10.1234/FIXTURE",
            },
            "extraction": {
                "method": "unit_test",
                "date": "2026-09-19",
                "worker": "pytest",
            },
            "review_status": "draft",
            "fidelity_samples": [],
            "species": {
                "SiO2": {
                    "observations": [
                        {
                            "observation_id": "nonbulk-unsupported-composition",
                            "type": "measurement",
                            "locator": {"table": "1", "page": 3},
                            "phase": "silicate_melt",
                            "units": "dimensionless",
                            "values": {
                                "quantity": "activity",
                                "method_class": "measured_direct",
                                "activity": 0.2,
                                "T_K": 1400,
                                "composition_wt_pct": {
                                    "SiO2": 50,
                                    "MgO": 40,
                                    "XxO": 10,
                                },
                            },
                        }
                    ]
                }
            },
        },
    )
    result = migrate(root, write=False)
    observation = result.observations[
        "fixture-source::nonbulk-unsupported-composition"
    ]

    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    assert "XxO" in observation.identity.composition.reason


def test_feot_conversion_notice_is_pinned_to_observation_locator(tmp_path: Path) -> None:
    root = _write_min_tree(
        tmp_path,
        {
            "schema_version": "literature_extract.v1",
            "source_id": "fixture-source",
            "source": {
                "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
                "doi": "10.1234/FIXTURE",
            },
            "extraction": {
                "method": "unit_test",
                "date": "2026-09-19",
                "worker": "pytest",
            },
            "review_status": "draft",
            "fidelity_samples": [],
            "species": {
                "SiO2": {
                    "observations": [
                        {
                            "observation_id": "feot-notice",
                            "type": "measurement",
                            "locator": {"table": "3", "page": 9},
                            "phase": "silicate_melt",
                            "units": "%",
                            "values": {
                                "quantity": "mass_loss_fraction",
                                "method_class": "measured_direct",
                                "mass_loss_fraction": 0.2,
                                "T_K": 1400,
                                "composition_wt_pct": {
                                    "SiO2": 50,
                                    "MgO": 40,
                                    "FeOT": 10,
                                },
                            },
                        }
                    ]
                }
            },
        },
    )
    observation = migrate(root, write=False).observations[
        "fixture-source::feot-notice"
    ]

    assert observation.identity.composition is not None
    assert observation.identity.composition.is_value
    assert "FeO" in dict(observation.identity.composition.value.components)
    notice, = (
        notice
        for notice in observation.notices
        if notice.kind is NoticeKind.TOTAL_IRON_REPORTED_AS_FEO
    )
    assert notice.reason == (
        "FeOT (total iron) treated as FeO for conversion; printed key FeOT"
    )
    assert notice.affected_quantities == (observation.identity.quantity.value,)
    assert notice.origin == observation.observation_id
    assert observation.locator is not None
    assert observation.locator.table == "3"
    assert observation.locator.page == 9


def test_flat_point_composition_ignores_temperature_and_loss_fields() -> None:
    assert _initial_oxide_map_from_values(
        {
            "points": [
                {
                    "composition_wt_pct": {
                        "SiO2": Decimal("60"),
                        "MgO": Decimal("40"),
                    },
                    "T_C": Decimal("0"),
                    "mass_loss_pct": Decimal("0"),
                }
            ]
        }
    ) == {"SiO2": Decimal("60"), "MgO": Decimal("40")}


def test_mass_percent_composition_keeps_printed_map_and_derives_moles() -> None:
    raw = {
        "initial_composition": {
            "locator": {"table": "2", "page": 14},
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": [["SiO2", "60"], ["MgO", "40"]],
                },
            },
        }
    }

    sample = _sample_from_plain(raw)

    assert sample.printed_composition is not None
    assert sample.printed_composition.state.value == {"SiO2": "60", "MgO": "40"}
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert sample.initial_composition.inference is not None
    assert sample.initial_composition.inference.relation == "wt_pct_to_mole_fraction"
    assert dict(sample.initial_composition.state.value.components) == dict(
        wt_pct_to_mole_fraction({"SiO2": Decimal("60"), "MgO": Decimal("40")}).components
    )


def test_typed_mass_percent_initial_preserves_blank_printed_component() -> None:
    initial = {
        "locator": {"table": "3"},
        "state": {
            "tag": "value",
            "value": {
                "basis": "printed_oxides",
                "amount_basis": "mass_percent",
                "components": [["SiO2", None], ["MgO", "100"]],
            },
        },
    }

    printed = migrate_module._mass_percent_printed_from_plain(initial)
    sample = _sample_from_plain({"initial_composition": initial})

    assert printed is not None
    assert printed.state.is_value
    assert printed.state.value == {"SiO2": None, "MgO": "100"}
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown
    assert sample.printed_composition is not None
    assert sample.printed_composition.state.value == printed.state.value


def test_typed_mass_percent_blank_volatile_is_absent_to_composition_readers() -> None:
    composition = {
        "basis": "printed_oxides",
        "amount_basis": "mass_percent",
        "components": [["SiO2", "50"], ["MgO", "50"], ["H2O", None]],
    }
    serialized = {"tag": "value", "value": composition}

    located = migrate_module._composition_located_from_plain(serialized)
    printed = migrate_module._mass_percent_printed_from_plain(composition)
    identity = migrate_module._identity_from_plain(
        {
            "quantity": {"tag": "value", "value": "activity"},
            "composition": serialized,
        }
    )

    assert located.state.is_value
    assert set(dict(located.state.value.components)) == {"SiO2", "MgO"}
    assert printed is not None and printed.state.is_value
    assert printed.state.value == composition
    assert identity.composition is not None and identity.composition.is_value
    assert set(dict(identity.composition.value.components)) == {"SiO2", "MgO"}


def test_typed_mass_percent_as_printed_echo_is_ignored_before_classification() -> None:
    payload = {
        "basis": "printed_oxides",
        "amount_basis": "mass_percent",
        "components": [
            ["SiO2", "100"],
            ["H2O", "0"],
            ["H2O_wt_pct_as_printed", "″"],
        ],
    }

    located = migrate_module._composition_located_from_plain(payload)
    wt = migrate_module._mass_percent_components(payload)

    assert located.state.is_value
    assert wt == {"SiO2": Decimal("100"), "H2O": Decimal("0")}
    assert migrate_module._printed_volatile_mass_percent(
        {"composition_mass_percent": payload}
    ) == {"H2O": Decimal("0")}


def test_typed_mass_percent_printed_map_keeps_uncertainty_text_verbatim() -> None:
    payload = {
        "basis": "printed_oxides",
        "amount_basis": "mass_percent",
        "components": [["SiO2", "50.0 ± 2.0"], ["MgO", "50.0"]],
    }

    printed = migrate_module._mass_percent_printed_from_plain(payload)

    assert printed is not None and printed.state.is_value
    assert printed.state.value == {"SiO2": "50.0 ± 2.0", "MgO": "50.0"}


def test_point_condition_printed_map_keeps_uncertainty_text_verbatim() -> None:
    payload = {
        "state": {
            "tag": "value",
            "value": {"SiO2": "50 ± 1", "MgO": "50.0"},
        }
    }

    printed = migrate_module._point_condition_from_plain(
        payload, key="printed_composition"
    )

    assert printed.state.is_value
    assert printed.state.value == {
        "SiO2": "50 ± 1",
        "MgO": Decimal("50.0"),
    }


def test_point_condition_printed_map_refuses_scalar_locator_and_ignores_real_locator() -> None:
    printed = migrate_module._point_condition_from_plain(
        {"SiO2": "50", "MgO": "50", "locator": 1},
        key="printed_composition",
    )

    assert printed.state.is_unknown
    assert "composition map has a scalar value under reserved key 'locator'" in (
        printed.state.reason or ""
    )
    refused, reason = migrate_module._printed_mass_percent_map_refusal(
        {"SiO2": "50", "MgO": "50", "locator": 1},
        {},
        reject_dropped_components=True,
    )
    assert refused
    assert reason is not None and "reserved key 'locator'" in reason

    real_locator = {"page": 2, "table": "1", "note": "printed composition"}
    with_real_locator = migrate_module._point_condition_from_plain(
        {"SiO2": "50", "MgO": "50", "locator": real_locator},
        key="printed_composition",
    )
    assert with_real_locator.state.is_value
    assert with_real_locator.state.value == {
        "SiO2": Decimal("50"),
        "MgO": Decimal("50"),
    }
    assert with_real_locator.locator is not None


@pytest.mark.parametrize(
    ("reserved_key", "value"),
    (
        ("state", Decimal("1")),
        ("tag", Decimal("1")),
        ("kind", Decimal("1")),
        ("components", Decimal("0.3")),
        ("amount_basis", "0.3"),
        ("basis", Decimal("1")),
        ("locator", Decimal("1")),
        ("value", Decimal("1")),
    ),
)
def test_reserved_scalar_composition_keys_are_unflagged_malformed_input(
    reserved_key: str, value: object
) -> None:
    wt = {"SiO2": Decimal("49.85"), "MgO": Decimal("49.85"), reserved_key: value}

    converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
        wt, closure_context=wt, declared_component_map=wt
    )

    assert converted is None
    assert refusal is not None and not refusal.closure_refusal
    assert refusal.reason == (
        "composition map has a scalar value under reserved key "
        f"'{reserved_key}'"
    )


def test_point_condition_printed_map_kind_scalar_is_refused_without_decoding() -> None:
    printed = migrate_module._point_condition_from_plain(
        {"SiO2": "50", "MgO": "50", "kind": "0.3"},
        key="printed_composition",
    )

    assert printed.state.is_unknown
    assert "composition map has a scalar value under reserved key 'kind'" in (
        printed.state.reason or ""
    )


def test_point_condition_printed_map_tag_scalar_is_refused() -> None:
    printed = migrate_module._point_condition_from_plain(
        {"SiO2": "50", "MgO": "50", "tag": 1},
        key="printed_composition",
    )

    assert printed.state.is_unknown
    assert "composition map has a scalar value under reserved key 'tag'" in (
        printed.state.reason or ""
    )


def test_point_condition_invalid_state_tag_is_refused_without_decoding() -> None:
    printed = migrate_module._point_condition_from_plain(
        {"state": {"tag": 1, "value": {"SiO2": "50", "MgO": "50"}}},
        key="printed_composition",
    )

    assert printed.state.is_unknown
    assert printed.state.reason == "malformed point-condition state wrapper: invalid tag"


def test_reserved_key_inside_typed_components_map_is_refused() -> None:
    refused, reason = migrate_module._printed_mass_percent_map_refusal(
        {
            "amount_basis": "mass_percent",
            "components": {"SiO2": "49.85", "MgO": "49.85", "basis": 1},
        },
        {},
        reject_dropped_components=True,
    )

    assert refused
    assert reason == "composition map has a scalar value under reserved key 'basis'"


@pytest.mark.parametrize(
    ("amount_basis", "components_parser"),
    (
        (AmountBasis.MASS_PERCENT, migrate_module._mass_percent_components),
        (AmountBasis.MOLE_PERCENT, migrate_module._mole_percent_components),
    ),
)
def test_percent_component_identity_validation_is_pinned(
    amount_basis: AmountBasis, components_parser
) -> None:
    def payload(components):
        return {
            "amount_basis": amount_basis.value,
            "components": components,
        }

    assert components_parser(payload([["SiO2", "60"], ["MgO", "40"]])) == {
        "SiO2": Decimal("60"),
        "MgO": Decimal("40"),
    }
    assert components_parser(
        payload([["SiO2", "60"], ["SiO2", "40"]])
    ) is None
    unsupported = payload([["SiO2", "60"], ["unknown-component", "40"]])
    if amount_basis is AmountBasis.MASS_PERCENT:
        assert components_parser(unsupported) == {
            "SiO2": Decimal("60"),
            "unknown-component": Decimal("40"),
        }
    else:
        assert components_parser(unsupported) is None


def test_mass_percent_map_with_small_assay_closure_error_converts() -> None:
    # The printed 60.00 + 39.75 wt% assay totals 99.75, inside 95–102.
    composition = migrate_module._composition_located_from_plain(
        {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": [["SiO2", "60.00"], ["MgO", "39.75"]],
                },
            }
        }
    )

    assert composition.state.is_value
    assert composition.state.value == wt_pct_to_mole_fraction(
        {"SiO2": Decimal("60.00"), "MgO": Decimal("39.75")}
    )


@pytest.mark.parametrize(
    ("total", "accepted"),
    (
        ("94.99", False),
        ("95", True),
        ("102", True),
        ("102.01", True),
        ("105", True),
        ("105.01", False),
    ),
)
def test_b704_kept_mass_acceptance_boundaries(total: str, accepted: bool) -> None:
    # Kept mass from 95 through 105 wt% is accepted; totals above 102 normalize.
    half = Decimal(total) / Decimal("2")
    converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": half, "MgO": half}
    )
    assert (converted is not None) is accepted
    assert (refusal is None) is accepted


def test_b1128_mass_percent_migration_renormalizes_kept_map() -> None:
    printed = {"SiO2": Decimal("40"), "MgO": Decimal("64")}
    state = migrate_module._mass_percent_composition_state(
        printed, basis="printed_phase_composition"
    )

    assert state.is_value
    assert state.value.amount_basis is AmountBasis.MASS_PERCENT
    assert sum(state.value.as_map().values(), Decimal("0")) == Decimal("100")
    expected_moles = wt_pct_to_mole_fraction(
        {
            name: amount * Decimal("100") / Decimal("104")
            for name, amount in printed.items()
        }
    )
    assert wt_pct_to_mole_fraction(state.value.as_map()) == expected_moles


@pytest.mark.parametrize(
    "basis", ("printed_oxides", "printed_phase_composition")
)
def test_b1128_renormalization_input_is_additive_to_base_store_load(
    basis: str,
) -> None:
    written = migrate_module._mass_percent_composition_located(
        {"SiO2": Decimal("55"), "MgO": Decimal("49")},
        basis=basis,
        locator=None,
    )
    serialized = to_plain(written)
    assert isinstance(serialized, dict)
    # The base loader ignored serialized inference and recomputed this derivation.
    base_payload = {
        key: value for key, value in serialized.items() if key != "inference"
    }
    base_loaded = migrate_module._point_condition_from_plain(
        base_payload, key="composition"
    )
    loaded = migrate_module._point_condition_from_plain(
        serialized, key="composition"
    )

    assert loaded.state == base_loaded.state
    assert loaded.locator == base_loaded.locator
    assert loaded.inference is not None
    assert base_loaded.inference is not None
    renormalization_input = (
        "renormalized to 100 wt% from kept oxide total S=104 wt% "
        "(d-336 item 2)"
    )
    assert renormalization_input not in base_loaded.inference.inputs
    assert loaded.inference == replace(
        base_loaded.inference,
        inputs=(*base_loaded.inference.inputs, renormalization_input),
    )
    assert (
        renormalization_input in loaded.inference.inputs
    )


def test_retained_phase_composition_closes_with_same_row_sulfur() -> None:
    located = migrate_module._mass_percent_composition_located(
        {"SiO2": Decimal("52"), "MgO": Decimal("52")},
        basis="printed_phase_composition",
        locator=None,
        closure_context={
            "_migrate_closure_only_components": {"S": "2"},
        },
    )

    assert located.state.is_unknown
    assert "sum=106 wt% is above 105 wt%" in located.state.reason


@pytest.mark.parametrize("unsupported", ("XxO", "Na2O_plus_K2O"))
def test_retained_phase_composition_refuses_unsupported_components_over_drop_limit(
    unsupported: str,
) -> None:
    located = migrate_module._mass_percent_composition_located(
        {
            "SiO2": Decimal("49.5"),
            "MgO": Decimal("49.5"),
            unsupported: Decimal("1"),
        },
        basis="printed_phase_composition",
        locator=None,
    )

    assert located.state.is_unknown
    assert located.state.reason.endswith(
        "partial analysis contains unsupported component(s) above 0.5 wt%: "
        f"{unsupported}=1 wt%"
    )


@pytest.mark.parametrize(
    ("components", "reason"),
    (
        pytest.param(
            {
                "SiO2": Decimal("10"),
                "MgO": Decimal("10"),
                "FeO": Decimal("25"),
                "FeOT": Decimal("25"),
            },
            "ambiguous total iron components: FeOT with FeO",
            id="ambiguous-feot",
        ),
        pytest.param(
            {
                "SiO2": Decimal("50"),
                "MgO": Decimal("51"),
                "Na2O_plus_K2O": Decimal("-1"),
            },
            "negative or non-finite amount",
            id="negative-amount",
        ),
        pytest.param(
            {
                "SiO2": Decimal("50"),
                "MgO": Decimal("50"),
                "XxO": Decimal("1"),
                "Na2O_plus_K2O": Decimal("-1"),
            },
            "negative or non-finite amount",
            id="negative-cancels-unsupported",
        ),
    ),
)
def test_retained_phase_composition_obeys_shared_admission_refusals(
    components: dict[str, Decimal], reason: str
) -> None:
    located = migrate_module._mass_percent_composition_located(
        components,
        basis="printed_phase_composition",
        locator=None,
    )

    assert located.state.is_unknown
    assert reason in located.state.reason


@pytest.mark.parametrize(
    ("components", "context_extra", "expected_reason"),
    (
        pytest.param(
            {"Fe": "100", "Ni": None},
            {},
            "invalid component cells",
            id="blank-element-cell",
        ),
        pytest.param(
            {"Fe": "100"},
            {"absent_table_entries": ["SiO2"]},
            "missing major oxides: SiO2",
            id="missing-major-oxide",
        ),
        pytest.param(
            {"Fe": "100", "Ni": "-1"},
            {},
            "negative or non-finite",
            id="negative-element-amount",
        ),
        pytest.param(
            {"Fe": "100", "Ni": "unreadable"},
            {},
            "malformed printed component amount for 'Ni'",
            id="malformed-element-amount",
        ),
        pytest.param(
            {"Fe": "99", "Xx": "1"},
            {},
            "unsupported component(s) above 0.5 wt%",
            id="unsupported-element-over-drop-limit",
        ),
        pytest.param(
            {"Fe": "99", "unknown-component": "1"},
            {},
            "unsupported component(s) above 0.5 wt%",
            id="nonchemical-label-over-drop-limit",
        ),
        pytest.param(
            {"Fe": "50", "Fe wt%": "50"},
            {},
            "duplicate component keys",
            id="duplicate-element-alias",
        ),
        pytest.param(
            {"Fe": "99.6", "XxO": "0.2", "XxO wt%": "0.2"},
            {},
            "duplicate component keys",
            id="duplicate-unsupported-alias",
        ),
        pytest.param(
            {"Fe": "94"},
            {},
            "partial analysis",
            id="elemental-below-closure",
        ),
        pytest.param(
            {"Fe": "106"},
            {},
            "exceeds the accepted kept-sum limit",
            id="elemental-above-closure",
        ),
        pytest.param(
            {"Fe": "104"},
            {"_migrate_closure_only_components": {"S": "2"}},
            "sum=106 wt% is above 105 wt%",
            id="same-row-sulfur-closes-elemental-vector",
        ),
        pytest.param(
            {"Fe": "100"},
            {"_migrate_closure_only_components": {"S": "-1"}},
            "negative or non-finite amount",
            id="negative-elemental-sulfur",
        ),
    ),
)
def test_elemental_vocabulary_uses_shared_admission_refusals(
    components: dict[str, object],
    context_extra: dict[str, object],
    expected_reason: str,
) -> None:
    numeric_components = {
        name: Decimal(str(amount))
        for name, amount in components.items()
        if migrate_module._classify_composition_cell(amount)[0] == "number"
    }
    closure_context = {"printed_composition": components, **context_extra}
    validation = migrate_module._wt_percent_conversion_or_refusal(
        numeric_components,
        closure_context=closure_context,
        declared_component_map=components,
        component_vocabulary="elemental",
    )
    assert validation.composition is None
    assert validation.refusal is not None
    assert expected_reason in validation.refusal.reason


@pytest.mark.parametrize(
    ("case", "components", "expected_reason"),
    (
        pytest.param(
            "blank-metal-cell",
            {"Fe": "100", "Ni": None},
            "mass-percent composition contains invalid component cells",
            id="blank-retained-metal-cell",
        ),
        pytest.param(
            "blank-major-cell",
            {"Fe": "100", "SiO2": None},
            "mass-percent composition contains invalid component cells",
            id="blank-major-cell",
        ),
        pytest.param(
            "missing-major",
            {"Fe": "100"},
            "missing major oxides: SiO2",
            id="explicitly-missing-major",
        ),
        pytest.param(
            "ambiguous-total-iron",
            {"SiO2": "10", "MgO": "10", "FeO": "40", "FeOT": "40"},
            "ambiguous total iron components: FeOT with FeO",
            id="ambiguous-feot",
        ),
        pytest.param(
            "negative-amount",
            {"SiO2": "50", "MgO": "51", "Na2O_plus_K2O": "-1"},
            "negative or non-finite amount",
            id="negative-amount",
        ),
        pytest.param(
            "negative-cancels-unsupported",
            {
                "SiO2": "50",
                "MgO": "50",
                "XxO": "1",
                "Na2O_plus_K2O": "-1",
            },
            "negative or non-finite amount",
            id="negative-cancels-unsupported",
        ),
        pytest.param(
            "invalid-amount",
            {"Fe": "100", "Ni": "unreadable"},
            "malformed printed component amount for 'Ni'",
            id="invalid-amount",
        ),
        pytest.param(
            "non-finite-amount",
            {"Fe": "100", "Ni": float("nan")},
            "malformed printed component amount for 'Ni'",
            id="non-finite-amount",
        ),
        pytest.param(
            "unsupported-over-limit",
            {"SiO2": "49.5", "MgO": "49.5", "XxO": "1"},
            "partial analysis contains unsupported component(s) above 0.5 wt%",
            id="unsupported-over-drop-limit",
        ),
        pytest.param(
            "unrecognized-label-over-limit",
            {
                "SiO2": "49.5",
                "MgO": "49.5",
                "unknown-component": "1",
            },
            "partial analysis contains unsupported component(s) above 0.5 wt%",
            id="unrecognized-label-over-drop-limit",
        ),
        pytest.param(
            "trace-label-no-oxide",
            {"Fe": "99", "note": "1"},
            "partial analysis contains unsupported component(s) above 0.5 wt%",
            id="nonchemical-trace-label-over-drop-limit",
        ),
        pytest.param(
            "duplicate-unsupported-aliases",
            {
                "SiO2": "49.7",
                "MgO": "49.7",
                "XxO": "0.3",
                "XxO wt%": "0.3",
            },
            "duplicate",
            id="unsupported-aliases-are-not-collapsed-below-drop-limit",
        ),
        pytest.param(
            "duplicate-component",
            {"SiO2": "25", "MgO": "50", "SiO2 wt%": "25"},
            "duplicate",
            id="duplicate-canonical-component",
        ),
        pytest.param(
            "zero-mass",
            {"SiO2": "0", "MgO": "0"},
            "printed oxide wt% map has no positive mass",
            id="zero-mass",
        ),
        pytest.param(
            "below-closure",
            {"SiO2": "47", "MgO": "47"},
            "mass-percent composition is a partial analysis",
            id="below-95-closure",
        ),
        pytest.param(
            "above-closure",
            {"SiO2": "53", "MgO": "53"},
            "mass-percent composition exceeds the accepted kept-sum limit",
            id="above-105-closure",
        ),
        pytest.param(
            "same-row-sulfur",
            {"SiO2": "52", "MgO": "52"},
            "sum=106 wt% is above 105 wt%",
            id="same-row-sulfur-closes-above-105",
        ),
        pytest.param(
            "negative-same-row-sulfur",
            {"SiO2": "50", "MgO": "50"},
            "negative or non-finite amount",
            id="negative-same-row-sulfur",
        ),
        pytest.param(
            "malformed-same-row-sulfur",
            {"SiO2": "50", "MgO": "50"},
            "malformed printed closure component amount for 'S'",
            id="malformed-same-row-sulfur",
        ),
    ),
)
def test_retained_phase_refusals_reach_validator_and_full_migration(
    tmp_path: Path,
    case: str,
    components: dict[str, object],
    expected_reason: str,
) -> None:
    numeric_components = {
        name: amount
        for name, amount in components.items()
        if migrate_module._classify_composition_cell(amount)[0] == "number"
    }
    closure_context = components
    if case == "missing-major":
        closure_context = {"absent_table_entries": ["SiO2"]}
    elif case == "same-row-sulfur":
        closure_context = {"_migrate_closure_only_components": {"S": "2"}}
    elif case == "negative-same-row-sulfur":
        closure_context = {"_migrate_closure_only_components": {"S": "-1"}}
    elif case == "malformed-same-row-sulfur":
        closure_context = {
            "_migrate_closure_only_components": {"S": "unreadable"}
        }
    validated = migrate_module._mass_percent_composition_located(
        numeric_components,
        basis="printed_phase_composition",
        locator=None,
        closure_context=closure_context,
        declared_component_map=components,
    )
    assert validated.state.is_unknown, case
    assert expected_reason in validated.state.reason, (
        case,
        validated.state.reason,
    )

    extract = deepcopy(FIXTURE_EXTRACT)
    extract["experiments"] = [
        {
            "experiment_id": "retained-phase-refusal",
            "sample": {
                "printed_composition": {
                    "state": {"tag": "value", "value": components},
                    "locator": {"table": "1", "row": "1"},
                }
            },
        }
    ]
    observation = extract["species"]["Na"]["observations"][0]
    observation.update(
        {
            "observation_id": "retained-phase-refusal",
            "experiment": "retained-phase-refusal",
            "type": "composition_series",
            "units": "wt percent",
        }
    )
    observation["values"] = {
        "quantity": "equilibrium_phase_composition",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "phase_label": "melt",
        "basis": "wt_percent",
        "component_amount": "50",
    }
    if case == "missing-major":
        observation["values"]["absent_table_entries"] = ["SiO2"]
    elif case == "same-row-sulfur":
        observation["values"]["_migrate_closure_only_components"] = {"S": "2"}
    elif case == "negative-same-row-sulfur":
        observation["values"]["_migrate_closure_only_components"] = {"S": "-1"}
    elif case == "malformed-same-row-sulfur":
        observation["values"]["_migrate_closure_only_components"] = {
            "S": "unreadable"
        }

    result = migrate(
        _write_min_tree(tmp_path / case, extract),
        write=False,
    )
    migrated = result.observations[
        "fixture-source::retained-phase-refusal"
    ]
    assert migrated.identity.composition is not None
    assert migrated.identity.composition.is_unknown, case
    migration_reason = (
        "missing major oxides"
        if case == "missing-major"
        else expected_reason
    )
    assert migration_reason in migrated.identity.composition.reason, (
        case,
        migrated.identity.composition.reason,
    )
    condition = migrated.point_conditions.get("composition")
    assert condition is not None, case
    assert condition.state.is_unknown, case
    assert migration_reason in condition.state.reason, (
        case,
        condition.state.reason,
    )


def test_retained_phase_102_to_105_total_renormalizes_with_notice(
    tmp_path: Path,
) -> None:
    components = {"Fe": "103"}
    amount = Decimal("103")
    validation = migrate_module._wt_percent_conversion_or_refusal(
        {"Fe": amount},
        closure_context=components,
        declared_component_map=components,
        component_vocabulary="elemental",
    )
    assert validation.refusal is None
    assert validation.composition is not None
    assert validation.kept_total == amount
    assert sum(
        (value for _name, value in validation.composition.components), Decimal("0")
    ) == Decimal("100")

    extract = deepcopy(FIXTURE_EXTRACT)
    extract["experiments"] = [
        {
            "experiment_id": "retained-phase-renormalization",
            "sample": {
                "printed_composition": {
                    "state": {"tag": "value", "value": components},
                    "locator": {"table": "1", "row": "1"},
                }
            },
        }
    ]
    observation = extract["species"]["Na"]["observations"][0]
    observation.update(
        {
            "observation_id": "retained-phase-renormalization",
            "experiment": "retained-phase-renormalization",
            "type": "composition_series",
            "units": "wt percent",
        }
    )
    observation["values"] = {
        "quantity": "equilibrium_phase_composition",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "phase_label": "melt",
        "basis": "wt_percent",
        "component_amount": "50",
    }
    result = migrate(
        _write_min_tree(tmp_path, extract),
        write=False,
    )
    migrated = result.observations[
        "fixture-source::retained-phase-renormalization"
    ]
    assert migrated.identity.composition is not None
    assert migrated.identity.composition.is_value
    assert sum(
        migrated.identity.composition.value.as_map().values(), Decimal("0")
    ) == Decimal("100")
    condition = migrated.point_conditions["composition"]
    assert condition.state.is_value
    assert condition.inference is not None
    assert any(
        "printed phase total S=103 wt%" in item
        for item in condition.inference.inputs
    )
    notice = next(
        notice
        for notice in migrated.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    )
    assert notice.original == amount
    assert notice.band == "95-102 wt% printed phase total"


@pytest.mark.parametrize(
    ("trace_name", "case_id"),
    (("XxO", "unrecognized-oxide"), ("note", "unrecognized-label")),
)
def test_retained_elemental_trace_keeps_projection_notice_after_load(
    tmp_path: Path,
    trace_name: str,
    case_id: str,
) -> None:
    components = {"Fe": "99.8", trace_name: "0.2"}
    extract = deepcopy(FIXTURE_EXTRACT)
    extract["experiments"] = [
        {
            "experiment_id": "retained-elemental-trace",
            "sample": {
                "printed_composition": {
                    "state": {"tag": "value", "value": components},
                    "locator": {"table": "1", "row": "1"},
                }
            },
        }
    ]
    observation = extract["species"]["Na"]["observations"][0]
    observation.update(
        {
            "observation_id": "retained-elemental-trace",
            "experiment": "retained-elemental-trace",
            "type": "composition_series",
            "units": "wt percent",
        }
    )
    observation["values"] = {
        "quantity": "equilibrium_phase_composition",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "phase_label": "melt",
        "basis": "wt_percent",
        "component_amount": "50",
    }

    result = migrate(
        _write_min_tree(tmp_path / case_id, extract),
        write=False,
    )
    assert result.validation is not None
    assert not result.validation.hard_issues
    migrated = result.observations[
        "fixture-source::retained-elemental-trace"
    ]
    assert migrated.identity.composition is not None
    assert migrated.identity.composition.is_value
    assert migrated.identity.composition.value.as_map() == {
        "Fe": Decimal("99.8")
    }
    condition = migrated.point_conditions["composition"]
    assert condition.state.is_value
    assert condition.inference is not None
    assert any(
        item
        == "projected trace components omitted from engine composition: "
        f"{trace_name}=0.2 wt%"
        for item in condition.inference.inputs
    )
    assert "projected trace mass fraction: 0.002" in condition.inference.inputs
    projection_notices = [
        notice
        for notice in migrated.notices
        if notice.kind is NoticeKind.COMPOSITION_PROJECTED
    ]
    assert len(projection_notices) == 1
    assert projection_notices[0].dropped == (trace_name,)
    assert projection_notices[0].dropped_mass_fraction == Decimal("0.002")

    loaded = migrate_module._point_condition_from_plain(
        to_plain(condition), key="composition"
    )
    assert loaded.state == condition.state
    assert loaded.locator == condition.locator
    assert loaded.inference == condition.inference
    loaded_notice = migrate_module._composition_projection_notice(
        loaded,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        origin="loaded-retained-elemental-trace",
    )
    assert loaded_notice is not None
    assert loaded_notice.dropped == (trace_name,)
    assert loaded_notice.dropped_mass_fraction == Decimal("0.002")


def test_taniguchi_407_composition_load_preserves_elemental_component() -> None:
    extract_path = (
        REPO_ROOT
        / "data/literature/extracts/taniguchi-1997-feo-cas.yaml"
    )
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(extract_path)
    migrator.finalize()
    observation = next(
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.endswith(
            "taniguchi_1997_table5_sample_407_slag_fe_composition"
        )
    )
    written = (observation.point_conditions or {})["composition"]
    serialized = to_plain(written)
    assert isinstance(serialized, dict)
    # The recognized printed Fe component stays in the phase vector on load.
    base_payload = {
        key: value for key, value in serialized.items() if key != "inference"
    }

    base_loaded = migrate_module._point_condition_from_plain(
        base_payload, key="composition"
    )
    loaded = migrate_module._point_condition_from_plain(
        serialized, key="composition"
    )

    assert loaded.state == base_loaded.state
    assert loaded.locator == base_loaded.locator
    assert loaded.state.is_value
    assert loaded.state.value.basis == "printed_phase_composition"
    assert loaded.state.value.amount_basis is AmountBasis.MASS_PERCENT
    assert loaded.state.value.components == base_loaded.state.value.components
    assert dict(loaded.state.value.components) == {
        "Fe": Decimal("0.0524"),
        "CaO": Decimal("36.8"),
        "Al2O3": Decimal("55.1"),
        "CaF2": Decimal("8.01"),
    }
    assert loaded.inference is None


def test_b1128_kept_total_and_notice_include_printed_volatile() -> None:
    printed = {
        "SiO2": Decimal("50"),
        "MgO": Decimal("47"),
        "H2O": Decimal("7"),
    }
    located = migrate_module._mass_percent_composition_located(
        printed,
        basis="printed_oxides",
        locator=None,
        closure_context=printed,
    )

    assert located.state.is_value
    assert located.state.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert migrate_module._mass_percent_kept_total(
        printed, closure_context=printed
    ) == Decimal("104")
    assert located.inference is not None
    assert (
        "renormalized to 100 wt% from kept oxide total S=104 wt% (d-336 item 2)"
        in located.inference.inputs
    )


@pytest.mark.parametrize(
    ("echo", "resolved", "oxide_total", "expected_water"),
    (
        ("″", "0", "100", Decimal("0")),
        ("5.21", "5.21", "99.5", Decimal("5.21")),
        ("5.21", None, "99.5", None),
    ),
)
def test_m1_as_printed_fields_are_not_composition_or_closure_components(
    echo: str,
    resolved: str | None,
    oxide_total: str,
    expected_water: Decimal | None,
) -> None:
    oxides = {
        "SiO2": Decimal("50"),
        "MgO": Decimal(oxide_total) - Decimal("50"),
    }
    payload = {
        "composition_wt_pct": oxides,
        "H2O_WT_PCT_AS_PRINTED": echo,
        "_migrate_closure_only_components": {
            "H2O_wt_pct_as_printed": echo,
        },
    }
    if resolved is not None:
        payload["H2O_wt_pct"] = resolved

    diagnostics: list[tuple[str, str]] = []
    expected_volatile = (
        {} if expected_water is None else {"H2O": expected_water}
    )
    assert migrate_module._printed_volatile_mass_percent(
        payload, diagnostics=diagnostics
    ) == expected_volatile
    assert diagnostics == []
    assert migrate_module._mass_percent_kept_total(
        oxides, closure_context=payload
    ) == Decimal(oxide_total) + (expected_water or Decimal("0"))
    converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
        oxides, closure_context=payload, declared_component_map=oxides
    )
    assert converted is not None
    assert refusal is None

    assert migrate_module._printed_composition_map(
        {"components": {"SiO2": "50", "FeO_as_printed": "″"}}
    ) == {"SiO2": "50"}
    oxide_diagnostics: list[tuple[str, str]] = []
    assert migrate_module._oxide_mass_percent_components(
        {
            "SiO2": "50",
            "MgO": "50",
            "FeO_AS_PRINTED": "″",
        },
        diagnostics=oxide_diagnostics,
    ) == {"SiO2": Decimal("50"), "MgO": Decimal("50")}
    assert oxide_diagnostics == []
    closure_only_diagnostics: list[tuple[str, str]] = []
    assert migrate_module._printed_composition_closure_components(
        {
            "_migrate_closure_only_components": {
                "FeO_AS_PRINTED": "″"
            }
        },
        diagnostics=closure_only_diagnostics,
    ) == {}
    assert closure_only_diagnostics == []


def test_gaillard_water_echoes_do_not_change_initial_charge_proxy() -> None:
    extract_path = (
        REPO_ROOT
        / "data/literature/extracts/gaillard-2003-hydrous-silicic-melt-activity.yaml"
    )
    document = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    series_rows = [
        row
        for species in document["species"].values()
        for observation in species.get("observations", [])
        for row in (observation.get("values", {}).get("series", []) or [])
        if isinstance(row, dict) and "H2O_wt_pct_as_printed" in row
    ]
    ditto_row = next(
        row
        for row in series_rows
        if row["H2O_wt_pct_as_printed"] == "″"
        and row.get("H2O_wt_pct") == "0"
    )
    numeric_row = next(
        row
        for row in series_rows
        if row["H2O_wt_pct_as_printed"] == "5.21"
        and row.get("H2O_wt_pct") == "5.21"
    )
    for row, water in ((ditto_row, Decimal("0")), (numeric_row, Decimal("5.21"))):
        diagnostics: list[tuple[str, str]] = []
        assert migrate_module._printed_volatile_mass_percent(
            row, diagnostics=diagnostics
        ) == {"H2O": water}
        assert diagnostics == []
        composition_condition = row["point_conditions"]["composition"]
        source_map = migrate_module._printed_composition_source_map(
            composition_condition
        )
        assert source_map is not None
        oxide_total = sum(
            migrate_module._oxide_mass_percent_components(source_map).values(),
            Decimal("0"),
        )
        assert migrate_module._mass_percent_kept_total(
            {}, closure_context=composition_condition
        ) == oxide_total
        converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
            {
                name: Decimal(str(amount))
                for name, amount in source_map.items()
            },
            closure_context=composition_condition,
            declared_component_map=source_map,
        )
        assert converted is not None
        assert refusal is None

    migrator = migrate_one_extract(REPO_ROOT, extract_path)
    migrator.finalize()
    compositions = [
        observation.point_conditions["composition"]
        for observation in migrator.result.observations.values()
        if observation.source_id == extract_path.stem
        and observation.point_conditions is not None
        and "composition" in observation.point_conditions
    ]
    value_compositions = [
        composition for composition in compositions if composition.state.is_value
    ]
    # 96 before the 52 Table 5 Fe3+/Fe2+ rows were added. 42 of those carry their
    # run's starting composition; the 10 rows of runs 8 and 9 have none recorded.
    assert len(value_compositions) == 96 + 42
    redox_compositions = [
        (observation.point_conditions or {}).get("composition")
        for observation in migrator.result.observations.values()
        if observation.source_id == extract_path.stem
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.FE3_FE2_RATIO
    ]
    assert len(redox_compositions) == 52
    assert sum(composition is None for composition in redox_compositions) == 10
    # Printed water must stay out of the starting charge.
    assert not any(
        "H2O" in composition.state.value.as_map()
        for composition in value_compositions
    )
    assert all(
        composition.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
        for composition in value_compositions
    )
    composition_condition = ditto_row["point_conditions"]["composition"]
    source_map = migrate_module._printed_composition_source_map(
        composition_condition
    )
    assert source_map is not None
    expected_composition, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {
            name: Decimal(str(amount))
            for name, amount in source_map.items()
        },
        closure_context=composition_condition,
        declared_component_map=source_map,
    )
    assert expected_composition is not None
    assert refusal is None
    assert any(
        composition.state.is_value
        and composition.state.value.as_map() == expected_composition.as_map()
        and composition.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
        for composition in value_compositions
    )


def _assert_gaillard_reasons_do_not_name_source_fields(result) -> None:
    assert result is not None
    assert result.observations

    def reason_texts(value, *, under_reason=False):
        if isinstance(value, dict):
            for key, child in value.items():
                key_text = str(key).lower()
                reason_field = (
                    "reason" in key_text
                    or key_text in {"why", "detail", "message"}
                )
                yield from reason_texts(
                    child, under_reason=under_reason or reason_field
                )
        elif isinstance(value, (list, tuple)):
            for child in value:
                yield from reason_texts(child, under_reason=under_reason)
        elif under_reason and isinstance(value, str):
            yield value

    reasons = list(reason_texts(migrate_module.to_plain(result)))
    # An empty reason set is the expected current Gaillard state; any later
    # refusal or diagnostic is still checked here.
    offenders = [reason for reason in reasons if "_as_printed" in reason.lower()]
    assert not offenders, offenders


def test_gaillard_migration_reasons_do_not_name_as_printed_fields() -> None:
    extract_path = (
        REPO_ROOT
        / "data/literature/extracts/gaillard-2003-hydrous-silicic-melt-activity.yaml"
    )
    migrator = migrate_one_extract(REPO_ROOT, extract_path)
    migrator.finalize()
    assert migrator.result is not None
    _assert_gaillard_reasons_do_not_name_source_fields(migrator.result)


def test_gaillard_reason_guard_rejects_as_printed_mutation(monkeypatch) -> None:
    extract_path = (
        REPO_ROOT
        / "data/literature/extracts/gaillard-2003-hydrous-silicic-melt-activity.yaml"
    )
    original = migrate_module._initial_charge_only_composition_proxy
    injected = False

    def add_source_field_reason(*args, **kwargs):
        nonlocal injected
        identity, conditions, notices = original(*args, **kwargs)
        if notices and not injected:
            notices = [
                *notices,
                replace(notices[0], reason="composition_as_printed"),
            ]
            injected = True
        return identity, conditions, notices

    monkeypatch.setattr(
        migrate_module,
        "_initial_charge_only_composition_proxy",
        add_source_field_reason,
    )
    migrator = migrate_one_extract(REPO_ROOT, extract_path)
    migrator.finalize()
    assert migrator.result is not None and migrator.result.observations
    assert injected
    with pytest.raises(AssertionError, match="composition_as_printed"):
        _assert_gaillard_reasons_do_not_name_source_fields(migrator.result)


def test_refused_high_kept_total_has_no_projection_notice() -> None:
    printed = {
        "SiO2": Decimal("40"),
        "MgO": Decimal("64"),
        "XxO": Decimal("1.0"),
    }
    converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
        printed,
        closure_context=printed,
        declared_component_map=printed,
    )

    assert converted is None
    assert refusal is not None
    notice = _projection_notice_from_printed_map(
        printed,
        closure_context=printed,
        quantity=Quantity.ACTIVITY_COEFFICIENT,
        origin="fixture",
        declared_component_map=printed,
    )
    assert notice is None


@pytest.mark.parametrize(
    "components",
    (
        {"SiO2": "60.00", "MgO": "39.75"},
        {"SiO2": "49.85", "MgO": "49.85", "unknown-component": "0.3"},
        {"SiO2": "55.00", "MgO": "40.00", "H2O": "5.00"},
    ),
    ids=("near-complete", "trace-unsupported", "hydrous"),
)
def test_mass_closure_is_identical_through_plain_and_full_migration(
    tmp_path: Path,
    components: dict[str, str],
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    row = extract["species"]["Na"]["observations"][0]
    row["values"]["composition_role"] = "datum_state"
    row["values"]["composition_wt_pct"] = components
    plain = migrate_module._composition_located_from_plain(
        {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": list(components.items()),
                },
            }
        }
    )
    assert plain.state.is_value
    public_components = {
        name: Decimal(value)
        for name, value in components.items()
        if name != "unknown-component"
    }
    public = wt_pct_to_mole_fraction(public_components)
    assert plain.state.value == public
    if "unknown-component" in components:
        assert plain.inference is not None
        assert any("unknown-component" in item for item in plain.inference.inputs)

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    migrated = next(
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith("fixture-source::na_psat::")
    )
    # A p_sat identity does not compare composition; the migrated row stores it in point_conditions.
    composition = (migrated.point_conditions or {}).get("composition")
    assert isinstance(composition, Located)
    assert composition.state.is_value
    assert composition.state.value == plain.state.value
    if "unknown-component" in components:
        assert composition.inference is not None
        assert any("unknown-component" in item for item in composition.inference.inputs)
        projected = [
            notice
            for notice in migrated.notices
            if notice.kind is NoticeKind.COMPOSITION_PROJECTED
        ]
        assert len(projected) == 1
        assert projected[0].dropped == ("unknown-component",)


@pytest.mark.parametrize(
    ("trace_amount", "accepted"),
    (("0.3", True), ("10", False)),
    ids=("trace-start-accepted", "large-unknown-start-refused"),
)
def test_equilibrium_starting_bulk_uses_mass_closure_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trace_amount: str,
    accepted: bool,
) -> None:
    trace_name = "Na2O_plus_K2O" if accepted else "XxO"
    wt = {"SiO2": "49.85", "MgO": "49.85", trace_name: trace_amount}
    extract = deepcopy(FIXTURE_EXTRACT)
    extract["experiments"] = [
        {
            "experiment_id": "phase-start",
            "sample": {
                "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
                "printed_composition": {
                    "state": {
                        "tag": "value",
                        "value": {
                            "basis": "printed_oxides",
                            "amount_basis": "mass_percent",
                            "components": list(wt.items()),
                        },
                    },
                    "locator": {"table": "1", "row": "1"},
                },
            },
        }
    ]
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "observation_id": "phase-starting-bulk",
            "experiment": "phase-start",
            "type": "composition_series",
            "units": "wt percent",
        }
    )
    row["values"] = {
        "quantity": "equilibrium_phase_composition",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "phase_label": "melt",
        "basis": "wt_percent",
        "component_amount": "49.85",
    }

    mass_closure_checks: list[dict[str, Decimal]] = []
    convert = migrate_module._wt_percent_conversion_or_refusal

    def track_mass_closure(
        components: dict[str, Decimal],
        *,
        closure_context: object = None,
        declared_component_map: dict[str, object] | None = None,
        component_vocabulary: str = "oxide",
    ):
        mass_closure_checks.append(dict(components))
        return convert(
            components,
            closure_context=closure_context,
            declared_component_map=declared_component_map,
            component_vocabulary=component_vocabulary,
        )

    monkeypatch.setattr(
        migrate_module,
        "_wt_percent_conversion_or_refusal",
        track_mass_closure,
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))
    experiment = result.experiments[observation.experiment_id]
    initial = experiment.sample.initial_composition
    assert initial is not None
    assert (initial.state.is_value) is accepted
    # Exact count rejects a skipped guard (0) and a repeated guard (2).
    assert len(mass_closure_checks) == 1, mass_closure_checks

    composition = observation.identity.composition
    assert composition is not None
    assert (composition.is_value) is accepted
    if accepted:
        projection_notices = [
            notice
            for notice in observation.notices
            if notice.kind is NoticeKind.COMPOSITION_PROJECTED
        ]
        assert len(projection_notices) == 1
        assert projection_notices[0].dropped == (trace_name,)
        assert f"{trace_name}=0.3 wt%" in projection_notices[0].reason
        assert initial.inference is not None
        assert any(trace_name in item for item in initial.inference.inputs)
        assert composition == initial.state
        assert composition.value.components == wt_pct_to_mole_fraction(
            {
                name: Decimal(value)
                for name, value in wt.items()
                if name != trace_name
            }
        ).components
    else:
        assert "XxO=10 wt%" in initial.state.reason
        assert composition.reason == initial.state.reason


def test_phase_printed_blank_major_oxide_is_refused(tmp_path: Path) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    extract["experiments"] = [
        {
            "experiment_id": "phase-blank-major",
            "sample": {
                "printed_composition": {
                    "state": {
                        "tag": "value",
                        "value": {"SiO2": None, "MgO": "50", "CaO": "50"},
                    },
                    "locator": {"table": "1", "row": "1"},
                }
            },
        }
    ]
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "observation_id": "phase-blank-major",
            "experiment": "phase-blank-major",
            "type": "composition_series",
            "units": "wt percent",
        }
    )
    row["values"] = {
        "quantity": "equilibrium_phase_composition",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "phase_label": "melt",
        "basis": "wt_percent",
        "component_amount": "50",
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    assert (
        "mass-percent composition contains invalid component cells"
        in observation.identity.composition.reason
    )


def test_printed_phase_vector_checks_mass_closure_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    extract["experiments"] = [
        {
            "experiment_id": "phase-vector",
            "sample": {
                "printed_composition": {
                    "state": {
                        "tag": "value",
                        "value": {"SiO2": "60", "MgO": "40"},
                    },
                    "locator": {"table": "1", "row": "1"},
                }
            },
        }
    ]
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "observation_id": "phase-vector",
            "experiment": "phase-vector",
            "type": "composition_series",
            "units": "wt percent",
        }
    )
    row["values"] = {
        "quantity": "equilibrium_phase_composition",
        "method_class": "measured_direct",
        "admission_status": "admitted",
        "phase_label": "melt",
        "basis": "wt_percent",
        "component_amount": "60",
    }

    mass_closure_checks: list[dict[str, Decimal]] = []
    convert = migrate_module._wt_percent_conversion_or_refusal

    def track_mass_closure(
        components: dict[str, Decimal],
        *,
        closure_context: object = None,
        declared_component_map: dict[str, object] | None = None,
        component_vocabulary: str = "oxide",
    ):
        mass_closure_checks.append(dict(components))
        return convert(
            components,
            closure_context=closure_context,
            declared_component_map=declared_component_map,
            component_vocabulary=component_vocabulary,
        )

    monkeypatch.setattr(
        migrate_module, "_wt_percent_conversion_or_refusal", track_mass_closure
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(iter(result.observations.values()))

    assert len(mass_closure_checks) == 1, mass_closure_checks
    assert mass_closure_checks[0] == {"SiO2": Decimal("60"), "MgO": Decimal("40")}
    assert observation.identity.composition is not None
    assert observation.identity.composition.is_value


def _residue_ppm_extract(
    printed_composition: dict[str, str | None], observation_id: str
) -> dict:
    extract = deepcopy(FIXTURE_EXTRACT)
    extract["experiments"] = [
        {
            "experiment_id": "residue-run",
            "sample": {
                "initial_composition": {
                    "state": {
                        "tag": "value",
                        "value": {
                            "basis": "measured",
                            "amount_basis": "mole_fraction",
                            "components": [["SiO2", "0.5"], ["MgO", "0.5"]],
                        },
                    },
                    "locator": {"table": "1"},
                },
                "printed_composition": {
                    "state": {
                        "tag": "value",
                        "value": printed_composition,
                    },
                    "locator": {"table": "1", "row": "1"},
                },
            },
        }
    ]
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "observation_id": observation_id,
            "experiment": "residue-run",
            "type": "residue_component_composition",
            "units": "ppm",
        }
    )
    row["values"] = {
        "quantity": "residue_component_composition",
        "method_class": "measured_direct",
        "series": [
            {"T_C": "1200", "run_id": "residue-run", "residue_ppm": "12.59"}
        ],
    }
    return extract


def _residue_ppm_observation(result):
    observation = next(
        item
        for item in result.observations.values()
        if item.identity.quantity.is_value
        and item.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and item.identity.temperature_K.is_value
        and item.identity.temperature_K.value == Decimal("1473.15")
    )
    return observation


def test_residue_ppm_starting_map_refuses_blank_major_oxide(tmp_path: Path) -> None:
    extract = _residue_ppm_extract(
        {"SiO2": None, "MgO": "50", "CaO": "50"}, "residue-blank-major"
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = _residue_ppm_observation(result)

    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    assert (
        "mass-percent composition contains invalid component cells"
        in observation.identity.composition.reason
    )


def test_residue_ppm_experiment_inherited_renormalization_notice(
    tmp_path: Path,
) -> None:
    extract = _residue_ppm_extract(
        {"SiO2": "55", "MgO": "49"}, "residue-renormalized"
    )
    result = migrate(_write_min_tree(tmp_path / "residue", extract), write=False)
    observation = _residue_ppm_observation(result)
    notices = [
        notice
        for notice in observation.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.band == "95-102 wt% kept oxide total"
    ]

    assert observation.identity.composition is not None
    assert observation.identity.composition.is_value
    assert len(notices) == 1
    assert notices[0].original == Decimal("104")


def test_residue_ppm_inherited_projection_uses_full_printed_total(
    tmp_path: Path,
) -> None:
    extract = _residue_ppm_extract(
        {"CaO": "39.9", "Al2O3": "59.6", "Fe": "0.435"},
        "residue-inherited-projection",
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = _residue_ppm_observation(result)
    notices = [
        notice
        for notice in observation.notices
        if notice.kind is NoticeKind.COMPOSITION_PROJECTED
    ]

    assert len(notices) == 1
    assert notices[0].dropped == ("Fe",)
    assert notices[0].dropped_mass_fraction == Decimal("0.435") / Decimal(
        "99.935"
    )
    composition = observation.point_conditions["composition"]
    assert composition.inference is not None
    projection_inputs = [
        item
        for item in composition.inference.inputs
        if item.startswith("projected trace mass fraction: ")
    ]
    assert projection_inputs == [
        "projected trace mass fraction: "
        + str(Decimal("0.435") / Decimal("99.935"))
    ]


def test_residue_ppm_inherited_renormalization_uses_closure_kept_total(
    tmp_path: Path,
) -> None:
    extract = _residue_ppm_extract(
        {"SiO2": "50", "MgO": "47", "H2O": "7"},
        "residue-inherited-renormalization",
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = _residue_ppm_observation(result)
    notices = _renormalization_notices(observation)

    assert len(notices) == 1
    assert notices[0].original == Decimal("104")
    composition = observation.point_conditions["composition"]
    assert composition.inference is not None
    renormalization_inputs = [
        item
        for item in composition.inference.inputs
        if item.startswith("renormalized to 100 wt% from kept oxide total S=")
    ]
    assert renormalization_inputs == [
        "renormalized to 100 wt% from kept oxide total S=104 wt% "
        "(d-336 item 2)"
    ]


@pytest.mark.parametrize(
    ("components", "notice_kind"),
    (
        (
            {"CaO": "39.9", "Al2O3": "59.6", "Fe": "0.435"},
            NoticeKind.COMPOSITION_PROJECTED,
        ),
        (
            {"SiO2": "50", "MgO": "47", "H2O": "7"},
            NoticeKind.OUT_OF_CERTIFIED_BAND,
        ),
    ),
    ids=("projection", "renormalization"),
)
def test_row_local_composition_notices_use_closure_result(
    tmp_path: Path,
    components: dict[str, str],
    notice_kind: NoticeKind,
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "type": "activity_coefficient",
            "phase": "l",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "method_class": "measured_direct",
                "series": [
                    {
                        "T_K": 1473,
                        "gamma": "0.5",
                        "composition_wt_pct": components,
                    }
                ],
            },
        }
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith("fixture-source::na_psat::T=1473")
    )
    condition = observation.point_conditions["composition"]
    assert condition.inference is not None

    if notice_kind is NoticeKind.COMPOSITION_PROJECTED:
        notices = [
            notice
            for notice in observation.notices
            if notice.kind is NoticeKind.COMPOSITION_PROJECTED
        ]
        assert len(notices) == 1
        assert notices[0].dropped == ("Fe",)
        assert notices[0].dropped_mass_fraction == Decimal("0.435") / Decimal(
            "99.935"
        )
        assert sum(
            item.startswith("projected trace mass fraction: ")
            for item in condition.inference.inputs
        ) == 1
    else:
        notices = _renormalization_notices(observation)
        assert len(notices) == 1
        assert notices[0].original == Decimal("104")
        assert sum(
            item.startswith(
                "renormalized to 100 wt% from kept oxide total S="
            )
            for item in condition.inference.inputs
        ) == 1


def _renormalization_notices(observation):
    return tuple(
        notice
        for notice in observation.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.band == "95-102 wt% kept oxide total"
    )


def test_liu_child_rebuild_keeps_composition_renormalization_notice(
    tmp_path: Path,
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    extract["source_id"] = "liu-2023-chromium-oxide-activity"
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "type": "activity_coefficient",
            "phase": "l",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_coefficient",
                "method_class": "measured_direct",
                "composition_wt_pct": {"SiO2": "55", "MgO": "49"},
                "series": [
                    {
                        "T_K": 1473,
                        "gamma": "0.5",
                        "phase_as_printed": "melt",
                        "composition_wt_pct": {"SiO2": "55", "MgO": "49"},
                    }
                ],
            },
        }
    )

    result = migrate(_write_min_tree(tmp_path / "liu", extract), write=False)
    child = next(
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith(
            "liu-2023-chromium-oxide-activity::na_psat::T=1473"
        )
    )

    notices = _renormalization_notices(child)
    assert len(notices) == 1
    assert notices[0].original == Decimal("104")


@pytest.mark.parametrize(
    ("quantity", "point_value", "units", "valence_basis"),
    (
        ("density", {"density_kg_m3": "3000"}, "kg/m3", None),
        (
            "valence_ratio",
            {"value": "0.5"},
            "dimensionless",
            {
                "numerator_oxidation_states": [1],
                "denominator_kind": "total_element",
                "value_form": "fraction",
            },
        ),
    ),
)
def test_late_child_composition_conversion_keeps_renormalization_notice(
    tmp_path: Path,
    quantity: str,
    point_value: dict[str, str],
    units: str,
    valence_basis: dict | None,
) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    row = extract["species"]["Na"]["observations"][0]
    values = {
        "quantity": quantity,
        "method_class": "measured_direct",
        "series": [
            {
                "T_K": 1473,
                **point_value,
                "point_conditions": {
                    "composition": {
                        "state": {
                            "tag": "value",
                            "value": {"SiO2": "55", "MgO": "49"},
                        },
                        "locator": {"table": "2", "page": 3},
                    }
                },
            }
        ],
    }
    if valence_basis is not None:
        values["valence_basis"] = valence_basis
    row.update(
        {
            "type": quantity,
            "phase": "l",
            "units": units,
            "values": values,
        }
    )

    result = migrate(_write_min_tree(tmp_path / quantity, extract), write=False)
    child = next(
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith(f"fixture-source::na_psat::T=1473")
    )

    notices = _renormalization_notices(child)
    assert len(notices) == 1
    assert notices[0].original == Decimal("104")


_INDEPENDENT_KEPT_COMPONENTS = {
    "Al2O3",
    "CaF2",
    "CaO",
    "FeO",
    "K2O",
    "MgO",
    "Na2O",
    "P2O5",
    "SiO2",
    "T.Fe",
    "TiO2",
}

_INDEPENDENT_TOTAL_IRON_ELEMENT_KEYS = {
    "t.fe",
    "tfe",
    "total fe",
    "total iron",
}


def _independent_kept_oxide_total(cells: object) -> Decimal | None:
    if not isinstance(cells, dict):
        return None
    total = Decimal("0")
    for name, raw in cells.items():
        if name not in _INDEPENDENT_KEPT_COMPONENTS:
            continue
        try:
            amount = Decimal(str(raw))
        except (InvalidOperation, TypeError):
            continue
        if amount.is_finite() and amount >= 0:
            total += amount
    return total


def _independent_total_iron_element_only(cells: object) -> bool:
    if not isinstance(cells, dict):
        return False
    names = {str(name).strip().casefold() for name in cells}
    return bool(names & _INDEPENDENT_TOTAL_IRON_ELEMENT_KEYS) and not bool(
        names & {"feo", "fe2o3", "feot", "feo_t", "feo*"}
    )


def _printed_cells_for_source_row(row: dict, experiments: dict) -> object:
    values = row.get("values") or {}
    for field in (
        "oxide_wt_pct_as_printed",
        "composition_wt_percent_as_printed",
        "composition_wt_pct",
    ):
        cells = values.get(field)
        if isinstance(cells, dict):
            return cells
    experiment = experiments.get(row.get("experiment"))
    sample = experiment.get("sample") if isinstance(experiment, dict) else None
    printed = sample.get("printed_composition") if isinstance(sample, dict) else None
    state = printed.get("state") if isinstance(printed, dict) else None
    cells = state.get("value") if isinstance(state, dict) else None
    return cells if isinstance(cells, dict) else None


def test_renormalization_notice_follows_composition_across_source_stores() -> None:
    extract_names = (
        "doyle-1988-feo-activity-multicomponent-magma.yaml",
        "doyle-1989-tio2-feo-activity-magma.yaml",
        "kunisada-1986-na-silicate-dephosphorization.yaml",
        "taniguchi-1997-feo-cas.yaml",
    )
    oxide_band = "95-102 wt% kept oxide total"
    elemental_band = "95-102 wt% printed phase total"
    kunisada_flux_eh_refusals = 0

    for name in extract_names:
        extract_path = REPO_ROOT / "data/literature/extracts" / name
        source = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
        source_id = source["source_id"]
        source_rows = [
            row
            for species in source["species"].values()
            for row in species["observations"]
        ]
        experiments = {
            experiment["experiment_id"]: experiment
            for experiment in source.get("experiments", [])
        }
        migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
        migrator._migrate_extract(extract_path)
        migrator.finalize()
        for observation in migrator.result.observations.values():
            source_observation_id = observation.observation_id.removeprefix(
                f"{source_id}::"
            )
            source_row = max(
                (
                    row
                    for row in source_rows
                    if source_observation_id == row.get("observation_id")
                    or source_observation_id.startswith(
                        f"{row.get('observation_id')}::"
                    )
                ),
                key=lambda row: len(str(row.get("observation_id", ""))),
                default=None,
            )
            assert source_row is not None, observation.observation_id
            cells = _printed_cells_for_source_row(source_row, experiments)
            kept_total = _independent_kept_oxide_total(cells)
            elemental_total_iron = _independent_total_iron_element_only(cells)
            elemental_cells = (
                {
                    name: Decimal(str(raw))
                    for name, raw in cells.items()
                    if name in ATOMIC_WEIGHTS_G_PER_MOL
                    and migrate_module._printed_mass_percent_number(raw)
                    is not None
                }
                if isinstance(cells, dict)
                else {}
            )
            phase_total = (
                kept_total
                + sum(elemental_cells.values(), Decimal("0"))
                if kept_total is not None
                else None
            )
            expected_band = elemental_band if elemental_cells else oxide_band
            composition = observation.identity.composition
            admitted_composition = composition is not None and composition.is_value
            if admitted_composition:
                assert cells is not None, observation.observation_id
            notices = tuple(
                notice
                for notice in observation.notices
                if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
                and notice.band == expected_band
            )
            should_notice = (
                admitted_composition
                and phase_total is not None
                and Decimal("102") < phase_total <= Decimal("105")
                and not elemental_total_iron
            )
            assert len(notices) == int(should_notice), observation.observation_id
            if should_notice:
                assert len(notices) == 1
                assert notices[0].original == phase_total
            source_experiment = str(source_row.get("experiment") or "")
            if (
                source_id == "kunisada-1986-na-silicate-dephosphorization"
                and source_experiment
                in {
                    "kunisada-1986-na2co3-flux-e",
                    "kunisada-1986-na2co3-flux-h",
                }
                and composition is not None
                and elemental_total_iron
                and kept_total is not None
                and Decimal("102") < kept_total <= Decimal("105")
            ):
                kunisada_flux_eh_refusals += 1
                assert composition is not None and composition.is_unknown
                assert (
                    "total iron printed as element: renormalisation waits on the "
                    "owner-accepted T.Fe valence-bracket rule (d-343), not yet implemented (t-1651)"
                    in composition.reason
                )
            loaded = migrate_module.observation_from_plain(to_plain(observation))
            loaded_notices = tuple(
                notice
                for notice in loaded.notices
                if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
                and notice.band == expected_band
            )
            assert len(loaded_notices) == int(should_notice), observation.observation_id
            if should_notice:
                assert loaded_notices[0].original == phase_total
                composition = (loaded.point_conditions or {}).get("composition")
                assert isinstance(composition, Located)
                assert composition.inference is not None
                renormalization_source = (
                    "printed phase total" if elemental_cells else "kept oxide total"
                )
                assert (
                    f"renormalized to 100 wt% from {renormalization_source} "
                    f"S={phase_total} wt% (d-336 item 2)"
                    in composition.inference.inputs
                ), observation.observation_id
    assert kunisada_flux_eh_refusals == 16


def test_initial_charge_mass_loss_map_refuses_blank_suffixed_major_oxide() -> None:
    values = {
        "quantity": "composition_wt_pct",
        "points": [
            {
                "T_C": 0,
                "mass_loss_pct": 0,
                "SiO2_wt_pct": None,
                "MgO_wt_pct": 50,
                "CaO_wt_pct": 50,
            }
        ],
    }
    refusal: list[str] = []

    assert (
        _initial_oxide_map_from_values(
            values,
            declared_map=True,
            refusal_reason=refusal,
        )
        is None
    )
    assert refusal and "invalid component cells" in refusal[0]


def test_nested_oxide_wt_percent_parser_refuses_blank_major_oxide() -> None:
    values = {
        "quantity": "composition_wt_pct",
        "oxide_wt_percent": {"SiO2": None, "MgO": 50, "CaO": 50},
    }
    refusal: list[str] = []

    assert (
        _initial_oxide_map_from_values(
            values,
            declared_map=True,
            refusal_reason=refusal,
        )
        is None
    )
    assert refusal and "missing major oxides: SiO2" in refusal[0]


def test_equipment_printed_fingerprint_retains_blank_major_oxide() -> None:
    sample = sample_from_equipment(
        {
            "locator": {"table": "1"},
            "starting_glass_wt_pct": {
                "SiO2": None,
                "MgO": "50",
                "CaO": "50",
            },
        },
        values={},
    )

    assert sample.printed_composition is not None
    assert sample.printed_composition.state.is_value
    assert sample.printed_composition.state.value["SiO2"] is None
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown
    assert "missing major oxides: SiO2" in sample.initial_composition.state.reason


_BLANK_MAJOR_READERS = (
    "untyped_observation",
    "nested_oxide_wt_percent",
    "mass_loss_t0",
    "equipment_starting_glass",
    "residue_ppm",
    "phase_vector",
)
_BLANK_MAJOR_KEYS = (
    "SiO2",
    "SiO2_wt_pct",
    "SiO2_wt_percent",
    "SiO2 wt%",
    "AlO1.5",
)
_BAD_COMPOSITION_CELLS = (
    None,
    "",
    " ",
    "n/a",
    "not reported",
    False,
    "abc",
    "50 (1)",
)


def _composition_map_with_bad_major(key: str, cell: object) -> dict:
    if key == "AlO1.5":
        return {"SiO2": "50", "MgO": "25", "CaO": "25", key: cell}
    return {"MgO": "50", "CaO": "50", key: cell}


def _migrate_composition_reader_case(
    tmp_path: Path,
    reader: str,
    printed_map: dict,
):
    extract = deepcopy(FIXTURE_EXTRACT)
    experiment_id = f"blank-cell-{reader}"
    sample = {
        "printed_composition": {
            "state": {"tag": "value", "value": printed_map},
            "locator": {"table": "1", "row": "1"},
        }
    }
    if reader == "residue_ppm":
        sample["initial_composition"] = {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "measured",
                    "amount_basis": "mole_fraction",
                    "components": [
                        ["SiO2", "0.5"],
                        ["MgO", "0.25"],
                        ["CaO", "0.25"],
                    ],
                },
            },
            "locator": {"table": "1"},
        }
    else:
        sample["composition_role"] = INITIAL_CHARGE_ONLY_PROXY_FLAG
    extract["experiments"] = [
        {"experiment_id": experiment_id, "sample": sample}
    ]
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "observation_id": experiment_id,
            "experiment": experiment_id,
            "type": (
                "residue_component_composition"
                if reader == "residue_ppm"
                else "composition_series"
            ),
            "units": "ppm" if reader == "residue_ppm" else "wt percent",
        }
    )
    if reader == "residue_ppm":
        row["values"] = {
            "quantity": "residue_component_composition",
            "method_class": "measured_direct",
            "series": [
                {
                    "T_C": "1200",
                    "run_id": experiment_id,
                    "residue_ppm": "12.59",
                }
            ],
        }
    else:
        row["values"] = {
            "quantity": "equilibrium_phase_composition",
            "method_class": "measured_direct",
            "admission_status": "admitted",
            "phase_label": "melt",
            "basis": "wt_percent",
            "component_amount": "50",
        }
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            f"fixture-source::{experiment_id}"
        )
    )
    return observation.identity.composition


def _composition_reader_outcome(
    tmp_path: Path,
    reader: str,
    printed_map: dict,
) -> tuple[bool, str | None, object]:
    if reader == "untyped_observation":
        _printed, initial = migrate_module._located_printed_and_initial(
            printed_map,
            Locator(table="1"),
            closure_context=printed_map,
            declared_component_map=printed_map,
        )
        assert initial is not None
        if initial.state.is_unknown:
            return False, initial.state.reason, None
        return True, None, initial.state.value.components
    if reader == "nested_oxide_wt_percent":
        refusal: list[str] = []
        components = _initial_oxide_map_from_values(
            {"quantity": "composition_wt_pct", "oxide_wt_percent": printed_map},
            declared_map=True,
            refusal_reason=refusal,
        )
        return components is not None, "; ".join(refusal) or None, components
    if reader == "mass_loss_t0":
        refusal = []
        components = _initial_oxide_map_from_values(
            {
                "quantity": "composition_wt_pct",
                "points": [
                    {
                        "T_C": 0,
                        "mass_loss_pct": 0,
                        **printed_map,
                    }
                ],
            },
            declared_map=True,
            refusal_reason=refusal,
        )
        return components is not None, "; ".join(refusal) or None, components
    if reader == "equipment_starting_glass":
        sample = sample_from_equipment(
            {
                "locator": {"table": "1"},
                "starting_glass_wt_pct": printed_map,
            },
            values={},
        )
        initial = sample.initial_composition
        if initial is None:
            return False, "equipment reader did not produce an initial state", None
        if initial.state.is_unknown:
            return False, initial.state.reason, None
        return True, None, initial.state.value.components

    composition = _migrate_composition_reader_case(tmp_path, reader, printed_map)
    if composition is None:
        return False, "migration reader did not produce a composition state", None
    if composition.is_unknown:
        return False, composition.reason, None
    return True, None, composition.value.components


@pytest.mark.parametrize(
    ("reader", "key", "cell"),
    [
        (reader, key, cell)
        for reader in _BLANK_MAJOR_READERS
        for key in _BLANK_MAJOR_KEYS
        for cell in _BAD_COMPOSITION_CELLS
    ],
)
def test_bad_declared_major_cells_refuse_through_every_reader(
    tmp_path: Path,
    reader: str,
    key: str,
    cell: object,
) -> None:
    printed_map = _composition_map_with_bad_major(key, cell)
    valid, refusal, _components = _composition_reader_outcome(
        tmp_path, reader, printed_map
    )

    assert not valid, (reader, key, cell)
    assert refusal


@pytest.mark.parametrize("reader", _BLANK_MAJOR_READERS)
def test_valid_major_map_is_unchanged_through_every_reader(
    tmp_path: Path,
    reader: str,
) -> None:
    printed_map = {"SiO2": "50", "MgO": "25", "CaO": "25"}
    valid, refusal, components = _composition_reader_outcome(
        tmp_path, reader, printed_map
    )

    assert valid, refusal
    expected = wt_pct_to_mole_fraction(
        {name: Decimal(value) for name, value in printed_map.items()}
    ).components
    if reader in {"nested_oxide_wt_percent", "mass_loss_t0", "residue_ppm"}:
        assert dict(components) == {
            name: Decimal(value) for name, value in printed_map.items()
        }
    else:
        assert dict(components) == dict(expected)


def test_malformed_minor_component_is_not_treated_as_missing_major() -> None:
    printed_map = {
        "SiO2": "50",
        "MgO": "25",
        "CaO": "25",
        "ZrO2": "abc",
    }
    _printed, initial = migrate_module._located_printed_and_initial(
        printed_map,
        Locator(table="1"),
        closure_context=printed_map,
        declared_component_map=printed_map,
    )

    assert initial is not None
    assert initial.state.is_unknown
    assert "missing major oxides" not in initial.state.reason


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ("50 ± 1", Decimal("50")),
        ("50±1", Decimal("50")),
        ("50 +/- 1", Decimal("50")),
        ("50+/-1", Decimal("50")),
        ("50 (1)", None),
    ],
)
def test_composition_cell_classifier_matches_printed_amount_reader(
    printed: str,
    expected: Decimal | None,
) -> None:
    assert migrate_module._printed_composition_amount(printed) == expected
    kind, amount = migrate_module._classify_composition_cell(printed)

    if expected is None:
        assert kind == "malformed"
        assert amount is None
    else:
        assert (kind, amount) == ("number", expected)


def test_composition_cell_classifier_matches_green_numeric_reader_union() -> None:
    # Green's typed map / point-map scalar readers use as_decimal via
    # _as_dec_or_none; its printed-oxide reader additionally strips ±, and
    # _point_condition_from_plain unwraps state/value wrappers.
    cases = (
        ("decimal string", "5.00", Decimal("5.00"), Decimal("5.00"), Decimal("5.00")),
        ("decimal object", Decimal("5.00"), Decimal("5.00"), Decimal("5.00"), Decimal("5.00")),
        ("integer", 5, Decimal("5"), Decimal("5"), Decimal("5")),
        ("float", 5.0, Decimal("5.0"), Decimal("5.0"), Decimal("5.0")),
        ("exponent", "5e0", Decimal("5"), Decimal("5"), Decimal("5")),
        ("unicode uncertainty", "5.00 ± 0.1", None, Decimal("5.00"), None),
        ("ascii uncertainty", "5.00+/-0.1", None, Decimal("5.00"), None),
        (
            "state wrapper",
            {"state": {"tag": "value", "value": "5.00"}},
            None,
            None,
            Decimal("5.00"),
        ),
        (
            "implicit value state wrapper",
            {"state": {"value": "5.00"}},
            None,
            None,
            Decimal("5.00"),
        ),
        (
            "bare value wrapper",
            {"value": "5.00"},
            None,
            None,
            Decimal("5.00"),
        ),
        (
            "tagged value wrapper",
            {"tag": "value", "value": "5.00"},
            None,
            None,
            Decimal("5.00"),
        ),
        ("sigma uncertainty", "5.00 (1σ)", None, None, None),
        ("sigma marker", "5.00 (σ)", None, None, None),
        ("range", "5.00–6.00", None, None, None),
        ("bound", ">5.00", None, None, None),
        (
            "structured bound",
            {"kind": "bound", "bound_operator": ">", "bound_value": "5.00"},
            None,
            None,
            None,
        ),
        ("structured range", {"range": ["5.00", "6.00"]}, None, None, None),
    )

    for label, raw, strict_amount, printed_amount, located_amount in cases:
        strict_amount_read = migrate_module._as_dec_or_none(raw)
        assert strict_amount_read == strict_amount, label
        assert migrate_module._printed_composition_amount(raw) == printed_amount, label
        try:
            located = migrate_module._point_condition_from_plain(
                raw, key="H2O_EMPA"
            )
        except (
            TypeError,
            ValueError,
            ArithmeticError,
        ):
            located_amount_read = None
        else:
            located_amount_read = (
                located.state.value
                if located.state.is_value
                and isinstance(located.state.value, Decimal)
                else None
            )
        assert located_amount_read == located_amount, label

        kind, amount = migrate_module._classify_composition_cell(raw)
        expected = next(
            (
                amount
                for amount in (strict_amount, printed_amount, located_amount)
                if amount is not None
            ),
            None,
        )
        typed_components = migrate_module._mass_percent_components(
            {"amount_basis": "mass_percent", "components": [["SiO2", raw]]}
        )
        assert (
            typed_components.get("SiO2") if typed_components is not None else None
        ) == expected, label
        assert migrate_module._printed_mass_percent_number(raw) == expected, label
        assert (kind, amount) == (
            ("number", expected) if expected is not None else ("malformed", None)
        ), label


def test_uncertainty_cells_count_as_a_declared_wt_composition_point() -> None:
    assert _declared_wt_composition_point_map(
        {
            "quantity": "equilibrium_phase_composition",
            "points": [{"SiO2": "50 ± 1", "MgO": "50±1"}],
        },
        "wt percent",
    )


def test_residue_component_reader_uses_printed_central_amount() -> None:
    selection = migrate_module.select_declared_source(
        migrate_module.Quantity.RESIDUE_COMPONENT_COMPOSITION,
        "ppm",
        {"residue_ppm": "12.59 ± 0.2"},
    )

    assert selection.available
    assert selection.amount == Decimal("12.59")


@pytest.mark.parametrize(
    ("printed", "amount"),
    [
        ("50 ± 1", Decimal("50")),
        ("50±1", Decimal("50")),
        ("50 +/- 1", Decimal("50")),
        ("50+/-1", Decimal("50")),
    ],
)
@pytest.mark.parametrize("reader", _BLANK_MAJOR_READERS)
def test_printed_composition_uncertainty_uses_central_amount_in_every_reader(
    tmp_path: Path,
    reader: str,
    printed: str,
    amount: Decimal,
) -> None:
    printed_map = {"SiO2": printed, "MgO": "25", "CaO": "25"}
    valid, refusal, components = _composition_reader_outcome(
        tmp_path / "uncertainty", reader, printed_map
    )

    assert valid, refusal
    baseline_valid, baseline_refusal, baseline = _composition_reader_outcome(
        tmp_path / "baseline", reader, {"SiO2": "50", "MgO": "25", "CaO": "25"}
    )
    assert baseline_valid, baseline_refusal
    assert components == baseline
    assert migrate_module._printed_composition_amount(printed) == amount


def _migrate_residue_oxide_columns(
    tmp_path: Path,
    columns: dict[str, object],
    *,
    printed_starting_map: dict[str, object] | None = None,
    include_initial_composition: bool = True,
):
    extract = deepcopy(FIXTURE_EXTRACT)
    experiment_id = "residue-oxide-columns"
    sample = {
        "printed_composition": {
            "state": {
                "tag": "value",
                "value": printed_starting_map
                or {"SiO2": "50", "MgO": "50"},
            },
            "locator": {"table": "1", "row": "1"},
        }
    }
    if include_initial_composition:
        sample["initial_composition"] = {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "measured",
                    "amount_basis": "mole_fraction",
                    "components": [["SiO2", "0.5"], ["MgO", "0.5"]],
                },
            },
            "locator": {"table": "1"},
        }
    extract["experiments"] = [
        {
            "experiment_id": experiment_id,
            "sample": sample,
        }
    ]
    row = extract["species"]["Na"]["observations"][0]
    row.update(
        {
            "observation_id": experiment_id,
            "experiment": experiment_id,
            "type": "residue_component_composition",
            "units": "ppm",
            "values": {
                "quantity": "residue_component_composition",
                "method_class": "measured_direct",
                "series": [
                    {
                        "T_C": "1200",
                        "run_id": experiment_id,
                        **columns,
                    }
                ],
            },
        }
    )
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    return [
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(f"fixture-source::{experiment_id}")
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is migrate_module.Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]


def test_residue_fallback_refuses_malformed_printed_start_without_aborting(
    tmp_path: Path,
) -> None:
    observations = _migrate_residue_oxide_columns(
        tmp_path,
        {"residue_ppm": "12"},
        printed_starting_map={"SiO2": "abc", "MgO": "100"},
        include_initial_composition=False,
    )

    assert len(observations) == 1
    composition = observations[0].identity.composition
    assert composition is not None
    assert composition.is_unknown
    # SiO2's malformed cell is in the Green-read oxide map, so (a) wins.
    assert "malformed printed component amount for 'SiO2'" in composition.reason


def test_mass_percent_printed_provenance_keeps_noncanonical_source_envelope() -> None:
    raw = {
        "state": {
            "tag": "value",
            "value": {
                "amount_basis": "mass_percent",
                "components": {"SiO2_wt_pct": "60", "AlO1.5": "40"},
            },
        },
        "locator": {"table": "2", "row": "4"},
    }
    sample = migrate_module._sample_from_plain({"printed_composition": raw})
    printed = sample.printed_composition

    assert printed is not None
    assert printed.state.is_value
    assert printed.state.value == raw["state"]["value"]


def test_queue_deduplication_keeps_list_scan_equality_and_first_order() -> None:
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator.result.works["work"] = None
    entries = [
        migrate_module.QueueEntry(
            "work", {"table": "2", "nested": {"row": [1, "a"]}},
            ["composition", "phase"], "same", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"nested": {"row": [1, "a"]}, "table": "2"},
            ["composition", "phase"], "same", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"table": "2", "nested": {"row": [2, "a"]}},
            ["composition", "phase"], "different", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"table": "2", "nested": {"row": [1, "a"]}},
            ["phase", "composition"], "same", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"table": "3", "raw": b"x"},
            ["composition"], "unhashable duplicate", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": bytearray(b"x"), "table": "3"},
            ["composition"], "unhashable duplicate", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"table": "3", "raw": bytearray(b"y")},
            ["composition"], "unhashable distinct", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": b"y", "table": "3"},
            ["composition"], "unhashable distinct", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": OrderedDict((("a", 1), ("b", 2)))},
            ["composition"], "ordered mapping", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": OrderedDict((("b", 2), ("a", 1)))},
            ["composition"], "ordered mapping", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": Counter(a=1)},
            ["composition"], "counter mapping", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": Counter(a=1, b=0)},
            ["composition"], "counter mapping", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": [1]},
            ["composition"], "list and tuple", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": (1,)},
            ["composition"], "list and tuple", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": 1},
            ["composition"], "equal numeric scalars", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": 1.0},
            ["composition"], "equal numeric scalars", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": True},
            ["composition"], "equal numeric scalars", "source", None,
        ),
        migrate_module.QueueEntry(
            "work", {"raw": Decimal("1")},
            ["composition"], "equal numeric scalars", "source", None,
        ),
    ]
    expected = []
    for entry in entries:
        if entry not in expected:
            expected.append(entry)
    migrator.result.queue[:] = entries

    migrator._resolve_queue_ids()

    assert migrator.result.queue == expected
    assert [
        next(index for index, original in enumerate(entries) if original is entry)
        for entry in migrator.result.queue
    ] == [0, 2, 3, 4, 6, 8, 9, 10, 12, 13, 14]


@pytest.mark.parametrize("surviving_numeric_count", (0, 1, 2))
def test_residue_explosion_keeps_blank_oxide_sibling_for_closure(
    tmp_path: Path,
    surviving_numeric_count: int,
) -> None:
    columns: dict[str, object] = {
        "SiO2_wt_pct": None,
        "MgO_wt_pct": None,
        "CaO_wt_pct": None,
    }
    if surviving_numeric_count == 1:
        columns["MgO_wt_pct"] = "100"
    elif surviving_numeric_count == 2:
        columns["MgO_wt_pct"] = "50"
        columns["CaO_wt_pct"] = "50"

    if surviving_numeric_count == 0:
        printed, composition = migrate_module._located_printed_and_initial(
            {}, None, closure_context=columns, declared_component_map=columns
        )
        assert printed is not None
        assert printed.state.value == columns
        assert composition is not None
        assert composition.state.is_unknown
        # Green refuses declared blank cells before closure accounting.
        assert "invalid component cells" in composition.state.reason
        return

    observations = _migrate_residue_oxide_columns(tmp_path, columns)
    component_rows = [
        observation
        for observation in observations
        if observation.identity.species.formula in {"MgO", "CaO"}
    ]
    assert len(component_rows) == surviving_numeric_count
    for observation in component_rows:
        composition = (observation.point_conditions or {}).get("composition")
        assert isinstance(composition, Located)
        assert composition.state.is_unknown
        assert "invalid component cells" in composition.state.reason
        printed = (observation.point_conditions or {}).get("printed_composition")
        assert isinstance(printed, Located)
        assert printed.state.is_value
        assert printed.state.value == columns


def test_residue_explosion_accepts_a_declared_pure_oxide_map(
    tmp_path: Path,
) -> None:
    observations = _migrate_residue_oxide_columns(
        tmp_path, {"MgO_wt_pct": "100"}
    )

    component_rows = [
        observation
        for observation in observations
        if observation.identity.species.formula == "MgO"
    ]
    assert len(component_rows) == 1
    composition = component_rows[0].point_conditions["composition"]
    assert isinstance(composition, Located)
    assert composition.state.is_value
    assert dict(composition.state.value.components) == {"MgO": Decimal("1")}


def test_residue_ppm_without_oxide_cells_skips_point_composition_guard(
    tmp_path: Path,
) -> None:
    observations = _migrate_residue_oxide_columns(
        tmp_path, {"residue_ppm": "12"}
    )

    assert len(observations) == 1
    assert "printed_composition" not in (observations[0].point_conditions or {})


@pytest.mark.parametrize(
    "field",
    ("MgO_wt_pct", "MgO_wt_percent", "MgO wt%", "MgO_wt%"),
)
def test_residue_oxide_column_suffix_selects_its_species(
    tmp_path: Path,
    field: str,
) -> None:
    observations = _migrate_residue_oxide_columns(
        tmp_path,
        {"SiO2_wt_pct": "50", field: "50"},
    )

    assert any(
        observation.identity.species.formula == "MgO"
        for observation in observations
    )


def test_owner_starting_map_ambiguous_iron_is_typed_unknown() -> None:
    printed_map = {"SiO2": "50", "FeOT": "20", "FeO": "30"}
    sample = _sample_from_plain(
        {
            "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
            "printed_composition": {
                "state": {"tag": "value", "value": printed_map},
                "locator": {"table": "1"},
            },
        }
    )

    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown
    assert "FeOT with FeO" in sample.initial_composition.state.reason


def test_located_starting_map_ambiguous_iron_is_typed_unknown() -> None:
    printed_map = {"SiO2": "50", "FeOT": "20", "FeO": "30"}
    _printed, initial = migrate_module._located_printed_and_initial(
        printed_map,
        None,
        closure_context={"printed_composition": printed_map},
        declared_component_map=printed_map,
    )

    assert initial is not None
    assert initial.state.is_unknown
    assert "FeOT with FeO" in initial.state.reason


def test_mass_percent_refusal_matches_for_flat_hydrous_unknown_component(
    tmp_path: Path,
) -> None:
    components = {
        "SiO2": "54.90",
        "MgO": "40.00",
        "XxO": "10",
        "H2O_wt_pct": "5.10",
    }
    plain = migrate_module._composition_located_from_plain(
        {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": list(components.items()),
                },
            }
        }
    )
    assert plain.state.is_unknown
    assert "XxO=10 wt%" in plain.state.reason
    with pytest.raises(ValueError, match="XxO=10 wt%"):
        wt_pct_to_mole_fraction(
            {name: Decimal(value) for name, value in components.items()}
        )

    extract = _markova_vi_extract()
    values = extract["species"]["SiO2"]["observations"][0]["values"]
    values["points"] = [
        {
            "T_C": 0,
            "mass_loss_pct": 0,
            **components,
            "T_C_is_initial_composition": True,
        }
    ]
    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    point = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "fixture-source::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
    )

    assert point.identity.composition is not None
    assert point.identity.composition.is_unknown
    assert "XxO=10 wt%" in point.identity.composition.reason
    printed = point.point_conditions["printed_composition"]
    assert printed.state.is_value
    assert printed.state.value == {
        "SiO2": Decimal("54.90"),
        "MgO": Decimal("40.00"),
        "XxO": Decimal("10"),
        "H2O_wt_pct": Decimal("5.10"),
    }


def test_b704_projection_fraction_uses_as_printed_alias_total() -> None:
    source = {
        "composition_wt_pct": {
            "SiO2": "69.7",
            "FeO*": "30",
            "unknown-component": "0.3",
        }
    }
    wt = migrate_module._oxide_map_from_mapping(
        source,
        declared_map=True,
        closure_context=source,
    )
    assert wt is not None

    notice = _projection_notice_from_printed_map(
        wt,
        closure_context=source,
        quantity=Quantity.ACTIVITY,
        origin="fixture",
        declared_component_map=source["composition_wt_pct"],
    )

    assert notice is not None
    assert notice.dropped_mass_fraction == Decimal("0.003")


def test_b704_nonclosing_mass_percent_stays_printed_and_refuses_engine_composition() -> None:
    sample = _sample_from_plain(
        {
            "initial_composition": {
                "locator": {"table": "1"},
                "state": {
                    "tag": "value",
                    "value": {
                        "basis": "printed_oxides",
                        "amount_basis": "mass_percent",
                        "components": [["SiO2", "45"], ["MgO", "45"]],
                    },
                },
            }
        }
    )

    assert sample.printed_composition is not None
    assert sample.printed_composition.state.value == {"SiO2": "45", "MgO": "45"}
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown
    assert sample.initial_composition.state.reason == (
        "mass-percent composition is not usable: mass-percent composition is a partial analysis: "
        "kept sum=90 wt% is below 95 wt%"
    )


def test_plain_composition_reader_refuses_suffixed_nonclosing_oxide_map() -> None:
    composition = migrate_module._composition_located_from_plain(
        {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": {"SiO2_wt_pct": "45", "MgO_wt_pct": "45"},
                },
            }
        }
    )

    assert composition.state.is_unknown
    assert composition.state.reason == (
        "mass-percent composition is not usable: mass-percent composition is a partial analysis: "
        "kept sum=90 wt% is below 95 wt%"
    )


def test_plain_identity_reader_turns_nonoxide_mass_assay_into_unknown() -> None:
    # Taniguchi Table 1 row 101 prints metallic Fe alone, with no oxide map.
    identity = migrate_module._identity_from_plain(
        {
            "quantity": {"tag": "value", "value": "activity"},
            "composition": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": [["Fe", "0.437"]],
                },
            },
        }
    )

    assert identity.composition is not None
    assert identity.composition.is_unknown
    # Fe is a recognized element trace; this Fe-only map has no oxide mass.
    assert identity.composition.reason == (
        "printed oxide wt% map has no positive mass"
    )


def test_plain_identity_reader_refuses_large_unsupported_mass_component() -> None:
    identity = migrate_module._identity_from_plain(
        {
            "quantity": {"tag": "value", "value": "activity"},
            "composition": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": [
                        ["SiO2", "60"],
                        ["MgO", "40"],
                        ["unknown-component", "40"],
                    ],
                },
            },
        }
    )

    assert identity.composition is not None
    assert identity.composition.is_unknown
    assert identity.composition.reason == (
        "partial analysis contains unsupported component(s) above 0.5 wt%: "
        "unknown-component=40 wt%"
    )


def test_plain_mass_percent_trace_accepts_and_retains_dropped_name_provenance() -> None:
    serialized_composition = {
        "tag": "value",
        "value": {
            "basis": "printed_oxides",
            "amount_basis": "mass_percent",
            "components": [
                ["SiO2", "60"],
                ["MgO", "40"],
                ["unknown-component", "0.3"],
            ],
        },
    }
    identity = migrate_module._identity_from_plain(
        {
            "quantity": {"tag": "value", "value": "activity"},
            "composition": serialized_composition,
        }
    )
    composition = migrate_module._composition_located_from_plain(
        serialized_composition
    )

    assert identity.composition is not None and identity.composition.is_value
    assert composition.state.is_value
    assert composition.state.value == wt_pct_to_mole_fraction(
        {"SiO2": Decimal("60"), "MgO": Decimal("40")}
    )
    assert composition.inference is not None
    assert "omitted trace components: unknown-component" in composition.inference.inputs


def test_observation_reader_projects_unknown_mass_percent_trace_with_notice(
    tmp_path: Path,
) -> None:
    observation = next(
        iter(migrate(_write_min_tree(tmp_path), write=False).observations.values())
    )
    payload = to_plain(observation)
    payload["identity"]["quantity"] = {"tag": "value", "value": "activity"}
    payload["identity"]["composition"] = {
        "tag": "value",
        "value": {
            "basis": "printed_oxides",
            "amount_basis": "mass_percent",
            "components": [
                ["SiO2", "49.85"],
                ["MgO", "49.85"],
                ["XxO", "0.3"],
            ],
        },
    }
    payload["point_conditions"] = None
    payload["notices"] = []

    loaded = migrate_module.observation_from_plain(payload)

    assert loaded.identity.composition is not None
    assert loaded.identity.composition.is_value
    projected = [
        notice
        for notice in loaded.notices
        if notice.kind is NoticeKind.COMPOSITION_PROJECTED
    ]
    assert len(projected) == 1
    assert projected[0].dropped == ("XxO",)
    assert "XxO=0.3 wt%" in projected[0].reason


def test_observation_reader_refuses_trace_when_quantity_cannot_be_noticed(
    tmp_path: Path,
) -> None:
    observation = next(
        iter(migrate(_write_min_tree(tmp_path), write=False).observations.values())
    )
    payload = to_plain(observation)
    payload["identity"]["quantity"] = {
        "tag": "unknown",
        "reason": "quantity not reported",
    }
    payload["identity"]["composition"] = {
        "tag": "value",
        "value": {
            "basis": "printed_oxides",
            "amount_basis": "mass_percent",
            "components": [
                ["SiO2", "49.85"],
                ["MgO", "49.85"],
                ["XxO", "0.3"],
            ],
        },
    }
    payload["point_conditions"] = None
    payload["notices"] = []

    loaded = migrate_module.observation_from_plain(payload)

    assert loaded.identity.composition is not None
    assert loaded.identity.composition.is_unknown
    assert "XxO=0.3 wt%" in loaded.identity.composition.reason
    assert not any(
        notice.kind is NoticeKind.COMPOSITION_PROJECTED
        for notice in loaded.notices
    )


def test_plain_identity_with_recognized_oxide_composition_round_trips() -> None:
    payload = {
        "quantity": {"tag": "value", "value": "activity"},
        "composition": {
            "tag": "value",
            "value": {
                "basis": "printed_oxides",
                "amount_basis": "mole_fraction",
                "components": [["SiO2", "0.6"], ["MgO", "0.4"]],
            },
        },
    }

    assert to_plain(migrate_module._identity_from_plain(payload)) == payload


@pytest.mark.parametrize(
    "water_context",
    (
        {"H2O_wt_pct": "5.00"},
        {"H2O_wt_pct": {"state": {"tag": "value", "value": "5.00"}}},
        {
            "point_conditions": {
                "H2O_EMPA": {"state": {"tag": "value", "value": "5.00"}}
            }
        },
    ),
)
def test_b704_hydrous_mass_percent_closes_only_with_row_printed_water(
    water_context: dict[str, object],
) -> None:
    # The dry sum is 94.90 wt%; printed water raises the closure sum to 99.90.
    oxides = {"SiO2": Decimal("54.90"), "MgO": Decimal("40.00")}
    hydrous_row = {
        "composition_wt_pct": {name: str(amount) for name, amount in oxides.items()},
        **water_context,
    }
    refusal: list[str] = []

    parsed = migrate_module._oxide_map_from_mapping(
        hydrous_row, refusal_reason=refusal, declared_map=True
    )
    assert parsed == oxides
    assert refusal == []

    _printed, initial = migrate_module._located_printed_and_initial(
        parsed, None, closure_context=hydrous_row
    )
    assert initial is not None and initial.state.is_value
    assert set(dict(initial.state.value.components)) == set(oxides)
    assert _printed is not None and _printed.state.is_value
    assert set(_printed.state.value) == set(oxides)

    dry_row = {
        "composition_wt_pct": {
            name: str(amount) for name, amount in oxides.items()
        }
    }
    refusal = []
    assert (
        migrate_module._oxide_map_from_mapping(
            dry_row, refusal_reason=refusal, declared_map=True
        )
        is None
    )
    assert refusal == [
        "mass-percent composition is a partial analysis: kept sum=94.90 wt% is below 95 wt%"
    ]


@pytest.mark.parametrize(
    ("water", "converts"),
    (("abc", False), (None, True), ("n/a", True)),
)
def test_b704_volatile_cells_are_classified_before_closure(
    water: object,
    converts: bool,
) -> None:
    declared = {"SiO2": "50", "MgO": "50", "H2O": water}
    converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": Decimal("50"), "MgO": Decimal("50")},
        closure_context={"composition_wt_pct": declared},
        declared_component_map=declared,
    )

    assert (converted is not None) is converts
    if converts:
        assert refusal is None
    else:
        assert refusal is not None
        # Green did not read the volatile; its rejection is an m1 closure refusal.
        assert refusal.closure_refusal
        assert (
            "malformed printed volatile component amount for 'H2O'"
            in refusal.reason
        )


def test_b704_hydrous_datum_state_completes_full_migration(tmp_path: Path) -> None:
    extract = deepcopy(FIXTURE_EXTRACT)
    row = extract["species"]["Na"]["observations"][0]
    row["values"]["composition_role"] = "datum_state"
    row["values"]["composition_wt_pct"] = {
        "SiO2": "55.00",
        "MgO": "40.00",
        "H2O": "5.00",
    }

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    observation = next(
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith("fixture-source::na_psat::")
    )
    # A p_sat identity does not compare composition; this datum's mixture is row-local.
    composition = (observation.point_conditions or {}).get("composition")
    assert isinstance(composition, Located) and composition.state.is_value
    assert composition.state.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert set(composition.state.value.as_map()) == {"SiO2", "MgO"}
    # At 28-digit Decimal precision, about ten divisions leave at most n*1e-28 residue.
    assert (
        abs(sum(composition.state.value.as_map().values()) - Decimal("1"))
        <= Decimal("1e-25")
    )
    printed = (observation.point_conditions or {}).get("printed_composition")
    assert isinstance(printed, Located)
    assert printed is not None and printed.state.is_value
    assert as_decimal(str(printed.state.value["H2O"])) == Decimal("5.00")


def test_b704_jsc_partial_oxide_map_refuses_engine_composition_with_missing_major() -> None:
    path = REPO_ROOT / "data/literature/extracts/jsc-lunar-catalog-12023.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    source_row = next(
        row
        for species in document["species"].values()
        for row in species["observations"]
        if row["observation_id"] == "jsc_12023_table1_warren78_composition"
    )
    assert {"SiO2", "P2O5"} <= set(source_row["values"]["absent_table_entries"])
    assert sum(
        Decimal(str(amount))
        for amount in source_row["values"]["oxide_wt_pct"].values()
    ) == Decimal("50.59")

    sample = sample_from_equipment(
        None,
        values=source_row["values"],
        locator=migrate_module.locator_from_mapping(source_row["locator"]),
    )
    assert sample.printed_composition is not None
    assert sample.printed_composition.state.value == {
        name: str(amount)
        for name, amount in source_row["values"]["oxide_wt_pct"].items()
    }

    migrator = migrate_one_extract(REPO_ROOT, path)
    observation = migrator.result.observations[
        "jsc-lunar-catalog-12023::jsc_12023_table1_warren78_composition"
    ]
    row_printed = observation.point_conditions["printed_composition"]
    assert row_printed.state.is_value
    assert row_printed.state.value == sample.printed_composition.state.value

    assert observation.identity.composition is not None
    assert observation.identity.composition.is_unknown
    assert observation.identity.composition.reason == (
        "missing major oxides: SiO2, P2O5; "
        "mass-percent composition is a partial analysis: "
        "kept sum=50.59 wt% is below 95 wt%"
    )


def test_mole_percent_composition_converts_to_mole_fraction() -> None:
    composition = migrate_module._composition_located_from_plain(
        {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_mole_percent",
                    "amount_basis": "mole_percent",
                    "components": [["SiO2", "75.0"], ["MgO", "25.0"]],
                },
            },
            "locator": {"table": "1"},
        }
    )

    assert composition.state.is_value
    assert composition.state.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert composition.state.value.as_map() == {
        "SiO2": Decimal("0.75"),
        "MgO": Decimal("0.25"),
    }
    assert composition.locator is not None
    assert composition.locator.table == "1"


def test_composition_mol_as_printed_ditto_is_skipped_before_amount_parse() -> None:
    composition, omitted = migrate_module._mole_fraction_composition_from_values(
        {
            "composition_mol": {
                "SiO2": "0.5",
                "MgO": "0.5",
                "H2O": "0",
                "H2O_wt_pct_as_printed": "″",
            }
        }
    )

    assert composition is not None
    assert composition.amount_basis is AmountBasis.MOLE_FRACTION
    assert composition.as_map() == {
        "SiO2": Decimal("0.5"),
        "MgO": Decimal("0.5"),
        "H2O": Decimal("0"),
    }
    assert omitted == ()


def test_numeric_composition_mol_echo_is_not_an_omitted_component() -> None:
    composition, omitted = migrate_module._mole_fraction_composition_from_values(
        {
            "composition_mol": {
                "SiO2": "0.5",
                "MgO": "0.5",
                "H2O": "0",
                "H2O_wt_pct_as_printed": "5.21",
            }
        }
    )

    assert composition is not None
    assert composition.as_map() == {
        "SiO2": Decimal("0.5"),
        "MgO": Decimal("0.5"),
        "H2O": Decimal("0"),
    }
    assert omitted == ()


def test_numeric_composition_mole_fraction_echo_is_not_omitted() -> None:
    composition, omitted = migrate_module._mole_fraction_composition_from_values(
        {
            "composition_mole_fraction": {
                "SiO2": "0.5",
                "MgO": "0.5",
                "SiO2_AS_PRINTED": "0.1",
            }
        }
    )

    assert composition is not None
    assert composition.amount_basis is AmountBasis.MOLE_FRACTION
    assert composition.as_map() == {
        "SiO2": Decimal("0.5"),
        "MgO": Decimal("0.5"),
    }
    assert omitted == ()


def test_nonclosing_mole_percent_composition_is_flagged() -> None:
    composition = migrate_module._composition_located_from_plain(
        {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_mole_percent",
                    "amount_basis": "mole_percent",
                    "components": [["SiO2", "45"], ["MgO", "45"]],
                },
            }
        }
    )

    assert composition.state.is_unknown
    assert composition.state.reason == (
        "mole-percent composition does not close to 100 (sum=90)"
    )


def test_existing_percent_fraction_conversion_outputs_are_pinned() -> None:
    composition = migrate_module._composition_located_from_plain(
        {
            "basis": "printed_mole_percent",
            "amount_basis": "mole_percent",
            "components": [["SiO2", "51.93"], ["MgO", "48.07"]],
        }
    )
    selection = migrate_module.select_declared_source(
        Quantity.MASS_LOSS_FRACTION,
        "wt%",
        {"mass_loss_wt_pct": "51.93"},
    )

    assert composition.state.is_value
    assert composition.state.value.as_map() == {
        "SiO2": Decimal("0.5193"),
        "MgO": Decimal("0.4807"),
    }
    assert selection.amount == Decimal("0.5193")
    assert selection.unit_trail == "percent_to_fraction"


def test_phase_component_mol_percent_scales_exactly_and_preserves_printed() -> None:
    printed = "51.93 mol%"
    payload = {
        "basis": "mole_fraction",
        "component_amount": "51.93",
        "component_amount_as_published": printed,
        "value_units_as_published": "mol%",
    }
    selection = migrate_module.select_declared_source(
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        "mole fraction",
        payload,
    )

    assert selection.amount == Decimal("0.5193")
    assert selection.unit_trail == "percent_to_fraction"
    assert payload["component_amount_as_published"] == "51.93 mol%"


def test_phase_component_wt_percent_keeps_mass_basis_scale() -> None:
    selection = migrate_module.select_declared_source(
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        "wt%",
        {
            "basis": "wt_percent",
            "component_amount": "51.93",
            "value_units_as_published": "wt%",
        },
    )

    assert selection.amount == Decimal("51.93")
    assert selection.unit_trail == "identity:wt_percent"


def test_phase_component_bare_percent_uses_declared_wt_percent_basis() -> None:
    payload = {
        "basis": "wt_percent",
        "component_amount": "32.80",
        "component_amount_as_published": "32.80 (0.67)",
    }
    selection = migrate_module.select_declared_source(
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        "%",
        payload,
    )

    assert selection.amount == Decimal("32.80")
    assert selection.unit_trail == "identity:wt_percent"
    assert payload["component_amount_as_published"] == "32.80 (0.67)"


def test_phase_component_at_percent_refuses_missing_atom_fraction_basis() -> None:
    selection = migrate_module.select_declared_source(
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        "mole_fraction",
        {
            "basis": "mole_fraction",
            "component_amount": "0.27",
            "value_as_published": "0.27 at.%",
            "value_units_as_published": "at.%",
        },
    )

    assert not selection.available
    assert selection.reason is not None
    assert "atom_fraction" in selection.reason


def test_phase_component_unrecognized_percent_unit_is_typed_refusal() -> None:
    selection = migrate_module.select_declared_source(
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        "vol%",
        {
            "basis": "mole_fraction",
            "component_amount": "51.93",
            "value_units_as_published": "vol%",
        },
    )

    assert not selection.available
    assert selection.reason is not None
    assert "unrecognized percent unit" in selection.reason


def test_phase_component_already_fractional_mol_percent_is_not_rescaled() -> None:
    selection = migrate_module.select_declared_source(
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        None,
        {
            "basis": "mole_fraction",
            "component_amount": "0.5193",
            "component_amount_as_published": "51.93 mol%",
            "component_amount_printed_unit": "mol%",
        },
    )

    assert selection.amount == Decimal("0.5193")
    assert selection.unit_trail == "identity:mole_fraction"


def test_phase_component_float_fraction_artifact_is_retained_verbatim() -> None:
    selection = migrate_module.select_declared_source(
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        "mol.% as printed",
        {
            "basis": "mole_fraction",
            "component_amount": 0.6459999999999999,
            "component_amount_as_published": "64.6 ± 0.90 mol.%",
        },
    )

    assert selection.amount == Decimal("0.6459999999999999")
    assert selection.unit_trail == "identity:mole_fraction"


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize(
    "components",
    [
        None,
        [],
        [["SiO2", None], ["MgO", "25.0"]],
        [["SiO2", "not printed"], ["MgO", "25.0"]],
    ],
    ids=["missing", "empty", "null-amount", "nonnumeric-amount"],
)
def test_invalid_declared_mole_percent_composition_is_unknown_with_locator(
    wrapped: bool, components
) -> None:
    body = {
        "basis": "printed_mole_percent",
        "amount_basis": "mole_percent",
    }
    if components is not None:
        body["components"] = components
    payload = {
        "locator": {"table": "9", "note": "invalid printed map"},
        "state": {"tag": "value", "value": body},
    } if wrapped else {
        **body,
        "locator": {"table": "9", "note": "invalid printed map"},
    }

    composition = migrate_module._composition_located_from_plain(payload)

    assert composition.state.is_unknown
    assert composition.locator is not None
    assert composition.locator.table == "9"


@pytest.mark.parametrize("row_consumer", [False, True], ids=["sample", "row"])
def test_inferred_mole_percent_matches_mole_fraction_consumer_provenance(
    row_consumer: bool,
) -> None:
    from types import SimpleNamespace

    from simulator.battery.waypoints import normalized_composition
    from tests.battery.test_waypoints import _bench

    def source_composition(amount_basis: str, amounts: list[list[str]]):
        return {
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_composition",
                    "amount_basis": amount_basis,
                    "components": amounts,
                },
            },
            "inferred": True,
            "locator": {"table": "1", "note": "author-derived map"},
        }

    def consume(amount_basis: str, amounts: list[list[str]]):
        source = source_composition(amount_basis, amounts)
        experiment = tabulation_experiment("inferred-mole-percent")
        if not row_consumer:
            sample = _sample_from_plain({"initial_composition": source})
            experiment = replace(experiment, sample=sample)
            return normalized_composition(experiment, _bench())
        located = migrate_module._composition_located_from_plain(source)
        row = SimpleNamespace(
            observation_id="inferred-composition-row",
            experiment_id=experiment.experiment_id,
            point_conditions={"composition": located},
        )
        return normalized_composition(experiment, _bench(), row)

    percent_result = consume(
        "mole_percent", [["SiO2", "75.0"], ["MgO", "25.0"]]
    )
    fraction_result = consume(
        "mole_fraction", [["SiO2", "0.75"], ["MgO", "0.25"]]
    )

    assert percent_result.selected is None
    assert percent_result.absence is not None
    assert fraction_result.selected is None
    assert fraction_result.absence is not None
    assert percent_result.absence.reason is fraction_result.absence.reason
    assert percent_result.absence.reason.value == "unsupported_print_form"


def test_mole_percent_rounding_tolerance_does_not_renormalize() -> None:
    composition = migrate_module._composition_located_from_plain(
        {
            "basis": "printed_mole_percent",
            "amount_basis": "mole_percent",
            "components": {
                "SiO2": "33.3",
                "MgO": "33.3",
                "CaO": "33.3",
            },
        }
    )

    assert composition.state.is_value
    assert composition.state.value.as_map() == {
        "SiO2": Decimal("0.333"),
        "MgO": Decimal("0.333"),
        "CaO": Decimal("0.333"),
    }
    assert sum(composition.state.value.as_map().values()) == Decimal("0.999")


def test_printed_wt_percent_does_not_replace_a_typed_initial_composition() -> None:
    printed = {"SiO2": "50", "FeOT": "30", "SO3": "20"}
    raw = {
        "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
        "printed_composition": {
            "state": {"tag": "value", "value": printed},
            "locator": {"note": "Printed starting material composition"},
        },
        "initial_composition": {
            "basis": "printed_oxides",
            "amount_basis": "mole_fraction",
            "components": [["SiO2", "1"]],
        },
    }

    sample = _sample_from_plain(raw)
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_value
    assert sample.initial_composition.inference is None
    assert dict(sample.initial_composition.state.value.components) == {
        "SiO2": Decimal("1")
    }


@pytest.mark.parametrize("duplicate_name", ("SiO2", " SiO2 "))
def test_duplicate_mass_percent_pairs_are_refused_without_collapsing(
    duplicate_name: str,
) -> None:
    sample = _sample_from_plain(
        {
            "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
            "printed_composition": {
                "locator": {"note": "Printed starting material composition"},
                "state": {
                    "tag": "value",
                    "value": {
                        "basis": "printed_oxides",
                        "amount_basis": "mass_percent",
                        "components": [
                            ["SiO2", "60"],
                            [duplicate_name, "10"],
                            ["MgO", "30"],
                        ],
                    },
                }
            }
        }
    )

    assert sample.initial_composition is not None
    assert not sample.initial_composition.state.is_value
    assert "duplicate component key(s): SiO2" in sample.initial_composition.state.reason


@pytest.mark.parametrize(
    ("source", "expected_experiments"),
    (
        ("britt-2019-asteroid-simulants", 6),
        ("hendrix-2024-reactivity-reduced-simulants", 3),
    ),
)
def test_real_pretyped_experiment_initials_match_printed_composition_owner(
    source: str, expected_experiments: int
) -> None:
    migrator = migrate_one_extract(
        REPO_ROOT, REPO_ROOT / "data/literature/extracts" / f"{source}.yaml"
    )
    experiments = [
        experiment
        for experiment in migrator.result.experiments.values()
        if experiment.sample.printed_composition is not None
        and experiment.sample.initial_composition is not None
        and experiment.sample.printed_composition.state.is_value
    ]

    assert len(experiments) == expected_experiments
    for experiment in experiments:
        printed = experiment.sample.printed_composition.state.value
        initial = experiment.sample.initial_composition
        assert initial is not None and initial.state.is_value
        expected = wt_pct_to_mole_fraction(
            {key: as_decimal(value) for key, value in printed.items()}
        )
        assert dict(initial.state.value.components) == pytest.approx(
            dict(expected.components), abs=Decimal("1e-12")
        ), experiment.experiment_id


def test_swept_source_maps_refused_to_converted_and_populate_identity() -> None:
    migrator = Migrator()
    count_mismatches: list[str] = []
    source_count_report: list[str] = []
    for (
        _label,
        source,
        _field,
        _species,
        _count,
        _refusal_count,
    ) in _SWEPT_COMPOSITION_MAPS:
        migrator._migrate_extract(REPO_ROOT / "data/literature/extracts" / f"{source}.yaml")

    for (
        label,
        source,
        field,
        species,
        expected_count,
        expected_refusal_count,
    ) in _SWEPT_COMPOSITION_MAPS:
        doc = yaml.safe_load(
            (REPO_ROOT / "data/literature/extracts" / f"{source}.yaml").read_text()
        )
        converted = 0
        refused = 0
        feot_derivations = 0
        for body in (doc.get("species") or {}).values():
            for raw_observation in (body.get("observations") or []):
                values = raw_observation.get("values") or {}
                raw_composition = values.get(field)
                if not isinstance(raw_composition, dict) or species not in raw_composition:
                    continue
                refusal: list[str] = []
                wt = _initial_oxide_map_from_values(
                    {field: raw_composition}, refusal_reason=refusal
                )
                if wt is None:
                    refused += 1
                    continue
                expected = wt_pct_to_mole_fraction(wt)
                observation_prefix = (
                    f"{source}::{raw_observation.get('observation_id')}"
                )
                rows = [
                    observation
                    for observation_id, observation in migrator.result.observations.items()
                    if observation_id == observation_prefix
                    or observation_id.startswith(f"{observation_prefix}::")
                ]
                assert rows, observation_prefix
                for observation in rows:
                    composition = observation.identity.composition
                    assert composition is not None and composition.is_value
                    # This sweep pins composition conversion; the typed initial-charge proxy is asserted by its owner test.
                    assert replace(composition.value, proxy_flag=None) == expected, (
                        observation.observation_id
                    )
                    if label == "LPI" and "S" in raw_composition:
                        assert expected.as_map()["S"] > 0
                        # Four distinct specimen maps share these experiments, so sulfur stays row-local.
                        row_printed = (observation.point_conditions or {}).get(
                            "printed_composition"
                        )
                        assert row_printed is not None and row_printed.state.is_value
                        assert isinstance(row_printed.state.value["S"], str)
                        assert row_printed.state.value["S"] == dict(
                            migrate_module._printed_fingerprint(raw_composition)
                        )["S"]
                    if "FeOT" in raw_composition:
                        assert observation.identity.quantity.is_unknown
                        assert not any(
                            notice.kind is NoticeKind.TOTAL_IRON_REPORTED_AS_FEO
                            for notice in observation.notices
                        )
                        printed_composition = (observation.point_conditions or {}).get(
                            "composition"
                        )
                        assert printed_composition is not None
                        assert printed_composition.inference is not None
                        assert (
                            "FeOT (total iron) treated as FeO; printed key FeOT"
                            in printed_composition.inference.inputs
                        )
                        feot_derivations += 1
                converted += 1
        expected_counts = (expected_refusal_count, expected_count)
        actual_counts = (refused, converted)
        source_count_report.append(
            f"{label}: refused/converted expected={expected_counts}, "
            f"actual={actual_counts}"
        )
        if actual_counts != expected_counts:
            count_mismatches.append(
                f"{label}: expected refused/converted={expected_counts}, "
                f"got {actual_counts}"
            )
        if label == "Britt" and feot_derivations != expected_count:
            count_mismatches.append(
                f"{label}: expected FeOT derivations={expected_count}, "
                f"got {feot_derivations}"
            )

    assert not count_mismatches, (
        "composition sweep counts differ:\n"
        + "\n".join(source_count_report)
        + "\nMismatches:\n"
        + "\n".join(count_mismatches)
    )


def test_untyped_printed_composition_note_does_not_create_initial_composition() -> None:
    raw = {
        "printed_composition": {
            "locator": {
                "table": "2",
                "page": 14,
                "note": "Printed starting material composition",
            },
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": [["SiO2", "60"], ["MgO", "40"]],
                },
            },
        }
    }

    sample = _sample_from_plain(raw)

    # Cl closes the printed mass map but stays outside the oxide engine vector.
    assert sample.printed_composition is not None
    assert sample.printed_composition.state.value == {"SiO2": "60", "MgO": "40"}
    assert sample.initial_composition is None


def test_sample_catalogue_composition_is_typed_proxy_not_printed() -> None:
    values = {
        "composition_from_sample_catalog": True,
        "composition_source": (
            "Lunar Sample Compendium entry 10017. "
            "Selection rule: first complete named whole-sample analysis."
        ),
        "sample_oxide_composition_wt_pct": {"SiO2": 50, "CaO": 50},
    }

    located = _catalogue_composition_located_from_values(values, None)
    assert located is not None
    composition = located.state.value
    assert composition.basis == "sample_catalog_proxy"
    assert composition.proxy_flag == "composition_from_sample_catalog"
    assert composition.proxy_source.startswith("Lunar Sample Compendium")
    assert composition.analysis_selection_rule == (
        "first complete named whole-sample analysis"
    )

    sample = sample_from_equipment({}, values=values)
    assert sample.printed_composition is None
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.value.proxy_flag == (
        "composition_from_sample_catalog"
    )


def _located_initial_composition(
    components: dict[str, Decimal | str],
    *,
    amount_basis: AmountBasis,
    proxy_flag: str | None = None,
    proxy_source: str | None = None,
    analysis_selection_rule: str | None = None,
):
    payload = {
        "basis": "test_initial_composition",
        "amount_basis": amount_basis.value,
        "components": [[oxide, str(amount)] for oxide, amount in components.items()],
    }
    if proxy_flag is not None:
        payload["proxy_flag"] = proxy_flag
    if proxy_source is not None:
        payload["proxy_source"] = proxy_source
    if analysis_selection_rule is not None:
        payload["analysis_selection_rule"] = analysis_selection_rule
    return migrate_module._composition_located_from_plain(payload)


def _merge_sample_initials(existing_initial, incoming_initial):
    experiment = tabulation_experiment("initial-authority-merge")
    experiment = replace(
        experiment,
        sample=replace(
            experiment.sample, initial_composition=existing_initial
        ),
    )
    merged = migrate_module._merge_experiment_lab_params(
        experiment,
        replace(experiment.sample, initial_composition=incoming_initial),
        experiment.apparatus,
        experiment.pressure_environment,
    )
    return merged.sample.initial_composition


def test_equivalent_initial_inventories_keep_higher_authority_owner() -> None:
    starting_glass = {
        "composition_material_state": "starting_glass",
        "composition_wt_pct": {"SiO2": 60, "MgO": 40},
    }
    catalogue = {
        "composition_from_sample_catalog": True,
        "composition_source": (
            "Lunar Sample Compendium entry 10017. "
            "Selection rule: first complete named whole-sample analysis."
        ),
        "sample_oxide_composition_wt_pct": {"SiO2": 60, "MgO": 40},
    }
    existing_initial = sample_from_equipment(
        {}, values=starting_glass
    ).initial_composition
    incoming_initial = sample_from_equipment({}, values=catalogue).initial_composition
    assert existing_initial is not None and incoming_initial is not None
    assert not migrate_module._initial_compositions_conflict(
        existing_initial, incoming_initial
    )
    mass_percent_initial = replace(
        existing_initial,
        state=replace(
            existing_initial.state,
            value=Composition(
                basis="different_engine_label",
                components=(("SiO2", Decimal("60")), ("MgO", Decimal("40"))),
                amount_basis=AmountBasis.MASS_PERCENT,
            ),
        ),
    )
    assert not migrate_module._initial_compositions_conflict(
        existing_initial, mass_percent_initial
    )
    mole_inventory_initial = replace(
        existing_initial,
        state=replace(
            existing_initial.state,
            value=Composition(
                basis="molar_inventory",
                components=tuple(
                    (oxide, amount * Decimal("10"))
                    for oxide, amount in existing_initial.state.value.components
                ),
                amount_basis=AmountBasis.MOL_INVENTORY,
            ),
        ),
    )
    assert not migrate_module._initial_compositions_conflict(
        existing_initial, mole_inventory_initial
    )

    experiment = tabulation_experiment("equivalent-owner-initials")
    experiment = replace(
        experiment,
        sample=replace(
            experiment.sample, initial_composition=existing_initial
        ),
    )
    migrator = Migrator()
    migrator.result.experiments[experiment.experiment_id] = experiment

    merged = migrator._ensure_experiment(
        work_id=experiment.work_id,
        experiment_id=experiment.experiment_id,
        locator=experiment.locator,
        method=experiment.method,
        equipment={},
        values=catalogue,
    )

    initial = merged.sample.initial_composition
    assert initial is not None and initial.state.is_value
    assert initial == existing_initial
    assert not any(
        "initial_composition_conflict" in issue.detail
        for issue in migrator.result.registry_issues
    )

    measured_initial = replace(
        existing_initial,
        state=replace(
            existing_initial.state,
            value=replace(
                existing_initial.state.value,
                analysis_selection_rule=(
                    "directly measured starting-material analysis"
                ),
            ),
        ),
    )
    assert _merge_sample_initials(incoming_initial, existing_initial) == existing_initial
    assert _merge_sample_initials(existing_initial, measured_initial) == existing_initial

    initial_charge = _located_initial_composition(
        {"SiO2": "0.5015472170832676561113000772", "MgO": "0.4984527829167323438886999228"},
        amount_basis=AmountBasis.MOLE_FRACTION,
        proxy_flag=INITIAL_CHARGE_ONLY_PROXY_FLAG,
    )
    assert _merge_sample_initials(incoming_initial, initial_charge) == initial_charge

    generic_proxy = _located_initial_composition(
        {"SiO2": "0.5015472170832676561113000772", "MgO": "0.4984527829167323438886999228"},
        amount_basis=AmountBasis.MOLE_FRACTION,
        proxy_flag="model_proxy",
        proxy_source="model estimate",
    )
    assert _merge_sample_initials(existing_initial, generic_proxy) == existing_initial

    tied_initial = replace(
        existing_initial,
        state=replace(
            existing_initial.state,
            value=replace(
                existing_initial.state.value,
                proxy_source="extra provenance without higher authority",
            ),
        ),
    )
    assert _merge_sample_initials(existing_initial, tied_initial) == existing_initial


@pytest.mark.parametrize(
    "prose_location",
    ("analysis_selection_rule", "derivation_input", "locator_note"),
)
def test_prose_does_not_promote_equivalent_incoming_start(
    prose_location: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = "NOT measured starting material; no EPMA was performed"
    typed_start_values = {
        "composition_material_state": "starting_glass",
        "composition_wt_pct": {"SiO2": "60", "MgO": "40"},
    }
    existing_initial = sample_from_equipment({}, values=typed_start_values).initial_composition
    assert existing_initial is not None and existing_initial.state.is_value

    experiment = tabulation_experiment(f"prose-authority-{prose_location}")
    experiment = replace(
        experiment,
        sample=replace(
            experiment.sample,
            initial_composition=existing_initial,
        ),
    )
    migrator = Migrator()
    migrator.result.experiments[experiment.experiment_id] = experiment

    incoming_values = dict(typed_start_values)
    real_sample_from_equipment = migrate_module.sample_from_equipment
    selected_incoming = []

    def sample_with_prose(equipment, **kwargs):
        sample = real_sample_from_equipment(equipment, **kwargs)
        if kwargs.get("values") is not incoming_values:
            return sample
        candidate = sample.initial_composition
        assert candidate is not None and candidate.state.is_value
        composition = replace(candidate.state.value, basis="nominal-recipe")
        if prose_location == "analysis_selection_rule":
            composition = replace(composition, analysis_selection_rule=note)
        candidate = replace(
            candidate,
            state=replace(candidate.state, value=composition),
        )
        if prose_location == "derivation_input":
            assert candidate.inference is not None
            candidate = replace(
                candidate,
                inference=replace(
                    candidate.inference,
                    inputs=(*candidate.inference.inputs, note),
                ),
            )
        elif prose_location == "locator_note":
            candidate = replace(candidate, locator=Locator(note=note))
        selected_incoming.append(candidate)
        return replace(sample, initial_composition=candidate)

    monkeypatch.setattr(migrate_module, "sample_from_equipment", sample_with_prose)
    merged = migrator._ensure_experiment(
        work_id=experiment.work_id,
        experiment_id=experiment.experiment_id,
        locator=None,
        method=experiment.method,
        equipment={},
        values=incoming_values,
    )

    assert selected_incoming
    assert merged.sample.initial_composition == existing_initial
    assert not any(
        "initial_composition_conflict" in issue.detail
        for issue in migrator.result.registry_issues
    )


def test_absolute_mole_inventories_compare_amount_and_prefer_absolute() -> None:
    fraction = _located_initial_composition(
        {"SiO2": "0.6", "MgO": "0.4"},
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    same_absolute_inventory = _located_initial_composition(
        {"SiO2": "0.6", "MgO": "0.4"},
        amount_basis=AmountBasis.MOL_INVENTORY,
    )
    tenfold_absolute_inventory = _located_initial_composition(
        {"SiO2": "6", "MgO": "4"},
        amount_basis=AmountBasis.MOL_INVENTORY,
    )
    assert not migrate_module._initial_compositions_conflict(
        fraction, tenfold_absolute_inventory
    )
    assert _merge_sample_initials(fraction, tenfold_absolute_inventory) == (
        tenfold_absolute_inventory
    )
    assert migrate_module._initial_compositions_conflict(
        same_absolute_inventory, tenfold_absolute_inventory
    )

    rounded_absolute_inventory = _located_initial_composition(
        {"SiO2": "0.6000000000002", "MgO": "0.4"},
        amount_basis=AmountBasis.MOL_INVENTORY,
    )
    assert not migrate_module._initial_compositions_conflict(
        same_absolute_inventory, rounded_absolute_inventory
    )


def test_initial_composition_component_keys_must_match() -> None:
    omitted_trace = _located_initial_composition(
        {"SiO2": "1"}, amount_basis=AmountBasis.MOLE_FRACTION
    )
    stated_trace = _located_initial_composition(
        {"SiO2": "1", "Na2O": "1e-13"},
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    stated_zero = _located_initial_composition(
        {"SiO2": "1", "Na2O": "0"},
        amount_basis=AmountBasis.MOLE_FRACTION,
    )

    assert migrate_module._initial_compositions_conflict(
        omitted_trace, stated_trace
    )
    assert not migrate_module._initial_compositions_conflict(
        stated_zero, stated_trace
    )


def test_conflicting_owner_selected_initials_are_withheld_with_migration_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_initial = sample_from_equipment(
        {},
        values={
            "composition_from_sample_catalog": True,
            "composition_source": "first catalogue source",
            "sample_oxide_composition_wt_pct": {"SiO2": 60, "MgO": 40},
        },
    ).initial_composition
    incoming_initial = sample_from_equipment(
        {},
        values={
            "composition_from_sample_catalog": True,
            "composition_source": "second catalogue source",
            "sample_oxide_composition_wt_pct": {"SiO2": 55, "MgO": 45},
        },
    ).initial_composition
    assert old_initial is not None and incoming_initial is not None
    basis_conflict = replace(
        old_initial,
        state=replace(
            old_initial.state,
            value=replace(old_initial.state.value, basis="other_engine_basis"),
        ),
    )
    # Engine-basis labels are metadata; the physical maps are identical.
    assert not migrate_module._initial_compositions_conflict(
        old_initial, basis_conflict
    )

    experiment_id = "catalogue-initial-conflict"
    registry_printed = migrate_module._located_printed_and_initial(
        {"SiO2": Decimal("70"), "MgO": Decimal("30")}, None
    )[0]
    row_printed = migrate_module._located_printed_and_initial(
        {"SiO2": Decimal("40"), "MgO": Decimal("60")}, None
    )[0]
    assert registry_printed is not None and row_printed is not None
    existing = tabulation_experiment(experiment_id)
    existing = replace(
        existing,
        sample=replace(
            existing.sample,
            initial_composition=old_initial,
            printed_composition=registry_printed,
        ),
    )
    migrator = Migrator()
    migrator.result.experiments[existing.experiment_id] = existing
    migrator._registry_printed_composition_experiments.add(experiment_id)
    current_sample = {
        "value": replace(
            existing.sample,
            initial_composition=incoming_initial,
            printed_composition=row_printed,
        )
    }
    monkeypatch.setattr(
        migrate_module,
        "sample_from_equipment",
        lambda *args, **kwargs: current_sample["value"],
    )
    merged = migrator._ensure_experiment(
        work_id=existing.work_id,
        experiment_id=experiment_id,
        locator=existing.locator,
        method=existing.method,
        equipment={},
    )

    assert merged.sample.initial_composition is None
    conflict = next(
        issue
        for issue in migrator.result.registry_issues
        if "initial_composition_conflict" in issue.detail
    )
    assert conflict.path == (
        "experiment[catalogue-initial-conflict].sample.initial_composition"
    )
    assert conflict.reason is RefusalReason.INVALID_SOURCE
    assert "first catalogue source" in conflict.detail
    assert "second catalogue source" in conflict.detail
    assert "basis=" in conflict.detail
    assert "amount_basis=" in conflict.detail
    assert "proxy_flag='composition_from_sample_catalog'" in conflict.detail

    current_sample["value"] = replace(
        existing.sample,
        initial_composition=old_initial,
        printed_composition=row_printed,
    )
    later = migrator._ensure_experiment(
        work_id=existing.work_id,
        experiment_id=experiment_id,
        locator=existing.locator,
        method=existing.method,
        equipment={},
    )
    assert later.sample.initial_composition is None
    assert len(
        [
            issue
            for issue in migrator.result.registry_issues
            if "initial_composition_conflict" in issue.detail
        ]
    ) == 1


def test_bischof_measured_and_nominal_initials_remain_conflicted() -> None:
    source = REPO_ROOT / "data/literature/extracts/kems-137-bischof-2023.yaml"
    migrator = migrate_one_extract(REPO_ROOT, source)
    migrator.finalize()

    expected_runs = {"an-di-1-low", "an-di-2-low", "an-di-3-high"}
    conflicts = [
        issue
        for issue in migrator.result.registry_issues
        if "initial_composition_conflict" in issue.detail
    ]
    assert len(conflicts) == 3
    assert {
        run
        for run in expected_runs
        if any(f"::{run}]" in issue.path for issue in conflicts)
    } == expected_runs
    assert all(issue.reason is RefusalReason.INVALID_SOURCE for issue in conflicts)
    assert all(
        experiment.sample.initial_composition is None
        for experiment_id, experiment in migrator.result.experiments.items()
        if any(experiment_id.endswith(f"::{run}") for run in expected_runs)
    )


def test_volatile_mass_percent_initial_refuses_excess_chloride() -> None:
    raw = {
        "initial_composition": {
            "locator": {"table": "2", "page": 14},
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": [["SiO2", "60"], ["Cl", "40"]],
                },
            },
        }
    }

    sample = _sample_from_plain(raw)

    assert sample.printed_composition is not None
    assert sample.printed_composition.state.value == raw["initial_composition"][
        "state"
    ]["value"]
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown
    assert "Cl=40 wt%" in sample.initial_composition.state.reason
    from simulator.battery.composition import partition_engine_components
    from simulator.melt_backend.alphamelts import MELTS_OXIDE_BASIS

    kept, excluded = partition_engine_components(
        {"SiO2": Decimal("60"), "Cl": Decimal("40")},
        engine_components=MELTS_OXIDE_BASIS,
        retain_components=(),
    )
    assert dict(kept) == {"SiO2": Decimal("60")}
    assert ("Cl", Decimal("40")) in excluded


def _iter_store_observations() -> list[dict]:
    rows: list[dict] = []
    for folder in _OBS_ROOTS:
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.yaml")):
            raw = path.read_bytes()
            if b"mass_loss_fraction" not in raw and b"yield_fraction" not in raw and b"o2_yield" not in raw:
                continue
            doc = yaml.safe_load(raw.decode("utf-8"))
            if not isinstance(doc, dict):
                continue
            for obs in doc.get("observations") or []:
                if isinstance(obs, dict):
                    rows.append(obs)
    return rows


def _quantity(obs: dict) -> str | None:
    ident = obs.get("identity") or {}
    q = ident.get("quantity") or {}
    if isinstance(q, dict) and q.get("tag") == "value":
        return q.get("value")
    return None


def _formula(obs: dict) -> str:
    ident = obs.get("identity") or {}
    species = ident.get("species") or {}
    return str(species.get("formula") or "")


def _state_value(payload: object) -> object:
    if not isinstance(payload, dict):
        return None
    state = payload.get("state") if "state" in payload else payload
    if not isinstance(state, dict) or state.get("tag") != "value":
        return None
    return state.get("value")


def _printed_wt_map(obs: dict) -> dict[str, Decimal]:
    pc = obs.get("point_conditions") or {}
    raw = _state_value(pc.get("printed_composition"))
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Decimal] = {}
    for key, value in raw.items():
        try:
            out[str(key)] = as_decimal(value)
        except (TypeError, ValueError):
            continue
    return out


def _identity_composition_components(obs: dict) -> dict[str, Decimal]:
    ident = obs.get("identity") or {}
    raw = _state_value(ident.get("composition"))
    if not isinstance(raw, dict):
        return {}
    components = raw.get("components") or ()
    out: dict[str, Decimal] = {}
    for item in components:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out[str(item[0])] = as_decimal(item[1])
    return out


def _markova_vi_extract() -> dict:
    return {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {
            "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
            "doi": "10.1234/FIXTURE",
        },
        "extraction": {"method": "unit_test", "date": "2026-09-19", "worker": "pytest"},
        "review_status": "draft",
        "fidelity_samples": [],
        "species": {
            "SiO2": {
                "observations": [
                    {
                        "observation_id": "markova_1984_table2_residual_melt_VI_lherzolite",
                        "type": "rate_series",
                        "locator": {"table": "2", "published_page": 510, "pdf_page_index": 2},
                        "phase": "residual_silicate_melt_composition_VI_lherzolite",
                        "regime": "kems_effusion",
                        "units": "wt percent as published",
                        "values": {
                            "quantity": "residual_melt_composition_vs_T_and_mass_loss",
                            "method_class": "measured_direct",
                            "composition_id": "VI",
                            "composition_name": "lherzolite",
                            "points": [
                                {
                                    "T_C": 0,
                                    "mass_loss_pct": 0.0,
                                    "SiO2": 44.02,
                                    "Al2O3": 4.56,
                                    "FeO": 8.04,
                                    "MgO": 36.44,
                                    "CaO": 6.95,
                                    "T_C_is_initial_composition": True,
                                },
                                {
                                    "T_C": 2207,
                                    "mass_loss_pct": 95.51,
                                    "SiO2": 0.0,
                                    "Al2O3": 79.28,
                                    "FeO": 0.08,
                                    "MgO": 0.0,
                                    "CaO": 21.64,
                                    "T_K": 2480.15,
                                    "T_C_is_initial_composition": False,
                                },
                            ],
                        },
                    }
                ]
            }
        },
    }


def test_initial_charge_row_ignores_measurement_columns_as_components() -> None:
    row = {
        "T_C": 0,
        "T_C_is_initial_composition": True,
        "SiO2_wt_pct": 70,
        "MgO_wt_pct": 27.55,
        "component_amount": 70,
    }
    refusal: list[str] = []
    # Green treats these as row conditions and a measurement, not components.
    assert _initial_oxide_map_from_values(
        row, refusal_reason=refusal, declared_map=True
    ) == {"SiO2": Decimal("70"), "MgO": Decimal("27.55")}
    assert refusal == []


def test_flat_refused_point_ignores_numeric_condition_columns(tmp_path: Path) -> None:
    extract = _markova_vi_extract()
    values = extract["species"]["SiO2"]["observations"][0]["values"]
    values["points"] = [
        {
            "T_C": 0,
            "mass_loss_pct": 0,
            "SiO2": "45",
            "MgO": "45",
            "p_atm": "0.2",
            "delta_IW": "-1.0",
            "run": 7,
            "T_C_is_initial_composition": True,
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    point = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "fixture-source::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
    )
    # The flat point's oxides total 90 wt%; condition columns do not become components.
    assert point.identity.composition is not None
    assert point.identity.composition.is_unknown
    assert point.identity.composition.reason == (
        "mass-percent composition is a partial analysis: "
        "kept sum=90 wt% is below 95 wt%"
    )
    printed = point.point_conditions["printed_composition"]
    assert printed.state.is_value
    assert set(printed.state.value) == {"SiO2", "MgO"}


@pytest.mark.parametrize(
    "missing_marker",
    (None, "", "-", "–", "—", "n.d.", "nd", "bdl", "--"),
)
def test_flat_refused_point_preserves_blank_and_missing_major_oxide(
    tmp_path: Path,
    missing_marker: str | None,
) -> None:
    extract = _markova_vi_extract()
    values = extract["species"]["SiO2"]["observations"][0]["values"]
    values["points"] = [
        {
            "T_C": 0,
            "mass_loss_pct": 0,
            "SiO2": "54.90",
            "MgO": "40.00",
            "FeO": missing_marker,
            "T_C_is_initial_composition": True,
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    point = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "fixture-source::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
    )

    assert point.identity.composition is not None
    assert point.identity.composition.is_unknown
    printed = point.point_conditions["printed_composition"]
    assert printed.state.is_value
    assert printed.state.value["FeO"] == missing_marker
    assert printed.state.value["SiO2"] == Decimal("54.90")
    assert printed.state.value["MgO"] == Decimal("40.00")


def test_flat_point_refuses_large_unknown_and_preserves_printed_components(
    tmp_path: Path,
) -> None:
    extract = _markova_vi_extract()
    values = extract["species"]["SiO2"]["observations"][0]["values"]
    values["points"] = [
        {
            "T_C": 0,
            "mass_loss_pct": 0,
            "SiO2": "60",
            "MgO": "40",
            "XxO": "10",
            "p_atm": "0.2",
            "delta_IW": "-1.0",
            "run": 7,
            "T_C_is_initial_composition": True,
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    point = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "fixture-source::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
    )
    assert point.identity.composition is not None
    assert point.identity.composition.is_unknown
    assert "XxO=10 wt%" in point.identity.composition.reason
    printed = point.point_conditions["printed_composition"]
    assert printed.state.is_value
    assert printed.state.value == {
        "SiO2": Decimal("60"),
        "MgO": Decimal("40"),
        "XxO": Decimal("10"),
    }


def test_flat_point_projects_recognized_trace_with_notice_and_ignores_conditions(
    tmp_path: Path,
) -> None:
    extract = _markova_vi_extract()
    values = extract["species"]["SiO2"]["observations"][0]["values"]
    values["points"] = [
        {
            "T_C": 0,
            "mass_loss_pct": 0,
            "SiO2": "49.85",
            "MgO": "49.85",
            "Na2O_plus_K2O": "0.3",
            "p_atm": "0.2",
            "delta_IW": "-1.0",
            "run": 7,
            "T_C_is_initial_composition": True,
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    point = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "fixture-source::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
    )
    assert point.identity.composition is not None
    assert point.identity.composition.is_value
    printed = point.point_conditions["printed_composition"]
    assert printed.state.is_value
    assert printed.state.value == {
        "SiO2": "49.85",
        "MgO": "49.85",
        "Na2O_plus_K2O": "0.3",
    }
    projected = [
        notice
        for notice in point.notices
        if notice.kind is NoticeKind.COMPOSITION_PROJECTED
    ]
    assert len(projected) == 1
    assert projected[0].dropped == ("Na2O_plus_K2O",)
    assert "Na2O_plus_K2O=0.3 wt%" in projected[0].reason
    assert projected[0].dropped_mass_fraction == Decimal("0.003")


def test_flat_point_projects_unknown_formula_trace_with_notice(
    tmp_path: Path,
) -> None:
    extract = _markova_vi_extract()
    values = extract["species"]["SiO2"]["observations"][0]["values"]
    values["points"] = [
        {
            "T_C": 0,
            "mass_loss_pct": 0,
            "SiO2": "49.85",
            "MgO": "49.85",
            "XxO": "0.3",
            "p_atm": "0.2",
            "delta_IW": "-1.0",
            "run": 7,
            "T_C_is_initial_composition": True,
        }
    ]

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    point = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "fixture-source::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
    )

    assert point.identity.composition is not None
    assert point.identity.composition.is_value
    printed = point.point_conditions["printed_composition"]
    assert printed.state.is_value and printed.state.value["XxO"] == "0.3"
    projected = [
        notice
        for notice in point.notices
        if notice.kind is NoticeKind.COMPOSITION_PROJECTED
    ]
    assert len(projected) == 1
    assert projected[0].dropped == ("XxO",)
    assert "XxO=0.3 wt%" in projected[0].reason


def test_migrate_lifts_markova_shaped_oxide_map(tmp_path: Path) -> None:
    root = _write_min_tree(tmp_path, _markova_vi_extract())
    result = migrate(root, write=False)
    t0, later = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith(
            "fixture-source::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
    ]
    assert t0.identity.species.formula == "unknown"
    printed = t0.point_conditions["printed_composition"].state.value
    assert as_decimal(printed["SiO2"]) == as_decimal("44.02")
    assert as_decimal(printed["MgO"]) == as_decimal("36.44")
    ident = t0.identity.composition
    assert ident is not None and ident.is_value
    assert ident.value.amount_basis is AmountBasis.MOLE_FRACTION
    t0_expected = wt_pct_to_mole_fraction(
        {name: as_decimal(value) for name, value in printed.items()}
    )
    assert dict(ident.value.components) == dict(t0_expected.components)
    assert dict(ident.value.components)["SiO2"] > 0
    # The T=0 row is the printed initial charge. Later residual measurements
    # stay in point_conditions and never replace the run's input composition.
    assert later.identity.composition == ident
    experiment = result.experiments[t0.experiment_id]
    assert experiment.sample.printed_composition is not None
    assert as_decimal(experiment.sample.printed_composition.state.value["SiO2"]) == as_decimal(
        "44.02"
    )
    assert experiment.sample.initial_composition is not None
    assert experiment.sample.initial_composition.inference is not None
    assert experiment.sample.initial_composition.inference.relation == "wt_pct_to_mole_fraction"
    later_printed = later.point_conditions["printed_composition"].state.value
    assert as_decimal(later_printed["SiO2"]) == as_decimal("0.0")
    assert as_decimal(later_printed["Al2O3"]) == as_decimal("79.28")
    assert later_printed != printed
    later_composition = later.point_conditions["composition"]
    # The recast residue totals 101.00 wt%, within b-704's 95–102 interval.
    later_expected = wt_pct_to_mole_fraction(
        {name: as_decimal(value) for name, value in later_printed.items()}
    )
    assert later_composition.state.is_value
    assert later_composition.state.value.components == later_expected.components


def test_residue_map_does_not_fill_missing_input_composition(tmp_path: Path) -> None:
    extract = _markova_vi_extract()
    values = extract["species"]["SiO2"]["observations"][0]["values"]
    initial = values["points"][0]
    for oxide in ("SiO2", "Al2O3", "FeO", "MgO", "CaO"):
        initial.pop(oxide)
    values["quantity"] = "residue_component_composition"

    result = migrate(_write_min_tree(tmp_path, extract), write=False)
    point = next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.startswith(
            "fixture-source::markova_1984_table2_residual_melt_VI_lherzolite::"
        )
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and observation.identity.temperature_K.is_value
        and observation.identity.temperature_K.value == Decimal("2480.15")
    )

    assert point.identity.quantity.is_value
    assert point.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    assert point.identity.composition is None or point.identity.composition.is_unknown


def test_migrate_keeps_ilmenite_and_drops_sample_code(tmp_path: Path) -> None:
    extract = {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {
            "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
            "doi": "10.1234/FIXTURE",
        },
        "extraction": {"method": "unit_test", "date": "2026-09-19", "worker": "pytest"},
        "review_status": "draft",
        "fidelity_samples": [],
        "species": {
            "MLS-1A": {
                "observations": [
                    {
                        "observation_id": "table1",
                        "type": "rate_series",
                        "locator": {"table": "1", "page": 3},
                        "phase": "mixed_simulants",
                        "regime": "solar_fresnel_vacuum_pyrolysis",
                        "units": "%",
                        "values": {
                            "quantity": "vacuum_pyrolysis_experiment_summary",
                            "method_class": "measured_direct",
                            "tests": [
                                {
                                    "test": "2b",
                                    "sample": "FeTiO3",
                                    "species_as_printed": "FeTiO3",
                                    "mass_loss_pct": 16.0,
                                    "Tmax_C": 800,
                                },
                                {
                                    "test": "11",
                                    "sample": "MLS-1a",
                                    "mass_loss_pct": 10.1,
                                    "Tmax_C": 1474,
                                },
                            ],
                        },
                    }
                ]
            }
        },
    }
    root = _write_min_tree(tmp_path, extract)
    result = migrate(root, write=False)
    ilmenite, mls = [
        obs
        for oid, obs in result.observations.items()
        if oid.startswith("fixture-source::table1::")
    ]
    assert ilmenite.identity.species.formula == "FeTiO3"
    assert mls.identity.species.formula == "unknown"


def test_markova_vi_lherzolite_carries_printed_five_oxide_composition() -> None:
    """Table 2 T=0 recast is a 5-oxide lherzolite, not species SiO2.

    Fail-proof: the current store files the series under SiO2 with
    identity.composition unknown, so this is red until the oxide map is
    lifted onto printed_composition / mole-fraction Composition.
    """

    store = _OBS_ROOTS[0] / "kems-026-markova-1984.yaml"
    assert store.is_file(), "migrated Markova extract-v2 is required"
    doc = yaml.safe_load(store.read_text(encoding="utf-8"))
    rows = [
        obs
        for obs in (doc.get("observations") or [])
        if str(obs.get("observation_id") or "").startswith(_MARKOVA_VI_PREFIX)
        and _quantity(obs) == "mass_loss_fraction"
    ]
    assert rows, "Markova VI residual-melt mass-loss points missing from store"
    t0 = next(
        (obs for obs in rows if str(obs.get("observation_id") or "").endswith("::point:0")),
        None,
    )
    assert t0 is not None, "Markova VI T=0 point missing"
    assert _formula(t0) != "SiO2", (
        "bulk lherzolite mass-loss is still asserted as species SiO2"
    )
    printed = _printed_wt_map(t0)
    assert printed, "T=0 printed wt% map is missing from point_conditions"
    assert set(printed) >= {"SiO2", "Al2O3", "FeO", "MgO", "CaO"}
    assert as_decimal(printed["SiO2"]) == as_decimal("44.02")
    assert as_decimal(printed["MgO"]) == as_decimal("36.44")
    total = sum(printed.values())
    assert as_decimal("99.5") <= total <= as_decimal("100.5"), total
    mole = _identity_composition_components(t0)
    assert mole, "initial mole-fraction Composition is missing on identity"
    converted = wt_pct_to_mole_fraction(printed)
    converted_map = dict(converted.components)
    for oxide, x in mole.items():
        assert abs(x - converted_map[oxide]) < as_decimal("1e-12"), oxide
    m_sio2 = oxide_molar_mass("SiO2")
    m_mgo = oxide_molar_mass("MgO")
    assert m_sio2 == as_decimal(str(ATOMIC_WEIGHTS_G_PER_MOL["Si"] + 2 * ATOMIC_WEIGHTS_G_PER_MOL["O"]))
    expected_ratio = (printed["SiO2"] / m_sio2) / (printed["MgO"] / m_mgo)
    got_ratio = mole["SiO2"] / mole["MgO"]
    assert abs(got_ratio - expected_ratio) < as_decimal("1e-12")
    later = max(
        rows,
        key=lambda obs: Decimal(
            re.search(
                r"::T=([0-9.]+):",
                str(obs.get("observation_id") or ""),
            ).group(1)
        )
        if re.search(r"::T=([0-9.]+):", str(obs.get("observation_id") or ""))
        else Decimal("-1"),
    )
    assert later is not t0
    later_printed = _printed_wt_map(later)
    assert later_printed
    assert later_printed != printed, "ramp residual composition was collapsed into one map"


def test_markova_1984_mass_loss_identity_uses_its_own_panel_initial_charge() -> None:
    """Cumulative mass loss uses each panel's own T=0 charge as X0."""

    store = _OBS_ROOTS[0] / "kems-026-markova-1984.yaml"
    doc = yaml.safe_load(store.read_text(encoding="utf-8"))
    panels = {
        "VI_lherzolite": {"SiO2": "44.02", "MgO": "36.44"},
        "V_alumina_basalt": {"SiO2": "52.32", "Al2O3": "19.13"},
    }

    for panel, signature in panels.items():
        prefix = f"kems-026-markova-1984::markova_1984_table2_residual_melt_{panel}"
        rows = [
            obs
            for obs in (doc.get("observations") or [])
            if str(obs.get("observation_id") or "").startswith(prefix)
            and _quantity(obs) == "mass_loss_fraction"
        ]
        assert len(rows) == 12, (panel, len(rows))
        t0 = next(
            obs
            for obs in rows
            if str(obs.get("observation_id") or "").endswith("::point:0")
        )
        charge = _printed_wt_map(t0)
        for oxide, expected in signature.items():
            assert charge[oxide] == as_decimal(expected), (panel, oxide, charge)
        expected_x0 = dict(wt_pct_to_mole_fraction(charge).components)
        for row in rows:
            identity_x0 = _identity_composition_components(row)
            assert identity_x0, (panel, row.get("observation_id"))
            assert identity_x0.keys() == expected_x0.keys(), (panel, row.get("observation_id"))
            assert all(
                abs(identity_x0[oxide] - value) < as_decimal("1e-12")
                for oxide, value in expected_x0.items()
            ), (panel, row.get("observation_id"), identity_x0)


def test_markova_1984_live_mass_loss_identity_uses_its_own_panel_initial_charge() -> None:
    extract = (
        REPO_ROOT
        / "data"
        / "literature"
        / "extracts"
        / "kems-026-markova-1984.yaml"
    )
    migrator = Migrator(root=REPO_ROOT)
    migrator._migrate_extract(extract)
    migrator.finalize()
    observation = migrator.result.observations[
        "kems-026-markova-1984::markova_1984_table2_residual_melt_VI_lherzolite"
        "::mass_loss_fraction::T=2156.15:h=75d6691efcfd"
    ]

    starting_charge = observation.point_conditions["starting_composition"]
    assert starting_charge.state.is_value
    assert sum(
        (as_decimal(amount) for amount in starting_charge.state.value.values()),
        Decimal("0"),
    ) == Decimal("100.01")
    identity_composition = observation.identity.composition
    assert identity_composition is not None and identity_composition.is_value
    # Green puts the panel X0 in identity and the residual map in
    # point_conditions.composition; closure refusal applies only to the latter.
    assert identity_composition.value == wt_pct_to_mole_fraction(
        starting_charge.state.value
    )

    residual = observation.point_conditions["composition"]
    printed = _printed_wt_map(to_plain(observation))
    assert sum(printed.values()) == Decimal("96.43")
    assert residual.state.value == wt_pct_to_mole_fraction(printed)


def test_residue_below_mass_floor_keeps_printed_cells(tmp_path: Path) -> None:
    rows = _migrate_residue_oxide_columns(
        tmp_path, {"SiO2_wt_pct": "50", "MgO_wt_pct": "44"}
    )
    assert len(rows) == 2
    for row in rows:
        assert sum(_printed_wt_map(to_plain(row)).values()) == Decimal("94")
        residual = row.point_conditions["composition"]
        assert residual.state.is_unknown
        assert "kept sum=94 wt% is below 95 wt%" in residual.state.reason


def test_taniguchi_1997_live_sample_401_slag_retains_fe_component() -> None:
    # These rows carry composition from the sample panel, not a row-local map.
    # The admitted trace Fe component stays in the carried phase composition.
    extract = (
        REPO_ROOT
        / "data"
        / "literature"
        / "extracts"
        / "taniguchi-1997-feo-cas.yaml"
    )
    migrator = Migrator(root=REPO_ROOT)
    migrator._migrate_extract(extract)
    migrator.finalize()

    observation_ids = (
        "taniguchi-1997-feo-cas::taniguchi_1997_table5_sample_401_slag_fe_composition",
        "taniguchi-1997-feo-cas::taniguchi_1997_table5_sample_401_slag_cao_composition",
        "taniguchi-1997-feo-cas::taniguchi_1997_table5_sample_401_slag_al2o3_composition",
    )
    for observation_id in observation_ids:
        observation = migrator.result.observations[observation_id]
        composition = observation.identity.composition
        assert composition is not None and composition.is_value
        assert composition.value.basis == "printed_phase_composition"
        assert composition.value.amount_basis is AmountBasis.MASS_PERCENT
        assert dict(composition.value.components) == {
            "Fe": Decimal("0.435"),
            "CaO": Decimal("39.9"),
            "Al2O3": Decimal("59.6"),
        }

        experiment = migrator.result.experiments[observation.experiment_id]
        printed = experiment.sample.printed_composition
        assert printed is not None and printed.state.is_value
        assert printed.state.value == {
            "Fe": "0.435",
            "CaO": "39.9",
            "Al2O3": "59.6",
        }
        carried = observation.point_conditions["composition"]
        assert carried.state == composition
        assert carried.locator == printed.locator
        assert carried.inference is None
        projected = [
            notice
            for notice in observation.notices
            if notice.kind is NoticeKind.COMPOSITION_PROJECTED
        ]
        assert projected == []


def test_markova_1983_initial_charge_maps_reach_their_own_rows(
    tmp_path: Path,
) -> None:
    source_path = (
        REPO_ROOT
        / "data"
        / "literature"
        / "extracts"
        / "kems-025-markova-1983.yaml"
    )
    source = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    samples = {
        int(sample["sample_number"]): {
            str(oxide): as_decimal(amount)
            for oxide, amount in sample["oxides_wt_pct"].items()
        }
        for block in (source.get("species") or {}).values()
        for source_observation in block.get("observations") or []
        for sample in (source_observation.get("values") or {}).get("samples") or []
        if source_observation.get("observation_id")
        == "markova_1983_initial_compositions_table"
    }
    assert set(samples) == {1, 2, 3, 4}

    result = _migrate_real_extract(tmp_path, source_path.name, write=False)
    rows = [
        to_plain(observation)
        for observation in result.observations.values()
        if observation.point_conditions
        and "printed_composition" in observation.point_conditions
    ]
    assert len(rows) == 25
    assert {
        row["identity"]["quantity"]["value"] for row in rows
    } == {"p_partial"}

    row_by_temperature_k: dict[Decimal, dict] = {}
    for row in rows:
        printed_wt = _printed_wt_map(row)
        expected_sample = next(
            sample_number
            for sample_number, sample_map in samples.items()
            if sample_map == printed_wt
        )
        point = row["point_conditions"]["composition"]
        assert point["state"]["tag"] == "value"
        assert (
            point["state"]["value"]["proxy_flag"]
            == INITIAL_CHARGE_ONLY_PROXY_FLAG
        )
        assert point["locator"]["published_page"] == 461
        assert point["locator"]["figure"] == str(expected_sample)

        identity = row["identity"]["composition"]
        assert identity["tag"] == "value"
        assert identity["value"]["proxy_flag"] == INITIAL_CHARGE_ONLY_PROXY_FLAG
        assert printed_wt == samples[expected_sample]
        temperature_k = as_decimal(row["identity"]["temperature_K"]["value"])
        row_by_temperature_k[temperature_k] = row

    assert len(row_by_temperature_k) == 25
    pinned_samples = {
        as_decimal("1906.20"): 2,
        as_decimal("1889.56"): 3,
        as_decimal("1777.11"): 4,
    }
    for temperature_k, sample_number in pinned_samples.items():
        row = row_by_temperature_k[temperature_k]
        assert samples[sample_number] == _printed_wt_map(row)


def test_hashimoto_residue_cells_keep_full_printed_point_compositions(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import Quantity

    source_id = "kems-015-hashimoto-1983"
    result = _migrate_real_extract(
        tmp_path,
        f"{source_id}.yaml",
        write=False,
    )
    # Hashimoto 1983, Table 3, p. 116. The two C3-(2) run observations at
    # 1700 and 1800 C are the explicitly labelled run rows; the other two
    # pins cover the remaining printed temperatures.
    expected_by_row = {
        (
            "table3_residue_composition_series_quoted__run_17c3-2::"
            "T=1973.15:row=c3-(2):"
        ): {
            "SiO2": Decimal("39.09"),
            "Al2O3": Decimal("3.57"),
            "FeO": Decimal("27.92"),
            "MgO": Decimal("26.32"),
            "CaO": Decimal("3.09"),
        },
        (
            "table3_residue_composition_series_quoted__run_18c3-2::"
            "T=2073.15:row=c3-(2):"
        ): {
            "SiO2": Decimal("45.30"),
            "Al2O3": Decimal("4.33"),
            "FeO": Decimal("12.87"),
            "MgO": Decimal("33.57"),
            "CaO": Decimal("3.93"),
        },
        "table3_residue_composition_series::T=2173.15:row=19b2:": {
            "SiO2": Decimal("37.94"),
            "Al2O3": Decimal("3.55"),
            "FeO": Decimal("29.14"),
            "MgO": Decimal("26.09"),
            "CaO": Decimal("3.29"),
        },
        "table3_residue_composition_series::T=2273.15:row=20b2:": {
            "SiO2": Decimal("40.87"),
            "Al2O3": Decimal("4.14"),
            "FeO": Decimal("20.46"),
            "MgO": Decimal("30.81"),
            "CaO": Decimal("3.72"),
        },
    }
    rows = [
        observation
        for observation in result.observations.values()
        if observation.source_id == source_id
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and observation.identity.species.formula == "SiO2"
    ]
    for locator, expected in expected_by_row.items():
        matching = [row for row in rows if locator in row.observation_id]
        assert len(matching) == 1, locator
        observation = matching[0]
        printed = observation.point_conditions["printed_composition"]
        assert printed.state.is_value
        actual = {
            oxide: as_decimal(str(value))
            for oxide, value in printed.state.value.items()
        }
        assert actual == expected
        starting = result.experiments[
            observation.experiment_id
        ].sample.printed_composition.state.value
        assert actual != {
            oxide: as_decimal(str(value)) for oxide, value in starting.items()
        }


@pytest.mark.parametrize(
    ("observation_token", "temperature_C"),
    (
        (
            "hashimoto_1983_table3_sio2_residue_series_quoted::T=1973.15:row=c5-(1)",
            1700.0,
        ),
        ("hashimoto_1983_table3_cao_residue_series_quoted__run_20b2", 2000.0),
    ),
)
def test_hashimoto_single_oxide_observations_keep_green_starting_composition(
    tmp_path: Path, observation_token: str, temperature_C: float
) -> None:
    result = _migrate_real_extract(
        tmp_path, "kems-015-hashimoto-1983.yaml", write=False
    )
    observation = next(
        row
        for row in result.observations.values()
        if observation_token in row.observation_id
    )
    experiment = result.experiments[observation.experiment_id]
    inputs = collect_consumer_inputs(
        experiment, result.benches[experiment.bench_id], observation
    )
    waypoint = inputs.waypoints["normalized_composition"].selected
    assert waypoint is not None
    assert waypoint.route == "normalized_printed_composition"
    assert waypoint.inputs == ("experiment.sample.printed_composition",)

    requests = engine_point_requests(inputs)
    assert requests
    expected_composition = {
        "SiO2": 0.3379238246485715,
        "Al2O3": 0.017760541249646305,
        "FeO": 0.27949424004418816,
        "MgO": 0.33896696103658575,
        "CaO": 0.02585443302100831,
    }
    for request in requests:
        assert request.readiness.status.value == "ready"
        assert request.payload is not None
        assert request.payload["temperature_C"] == temperature_C
        assert request.payload["composition_mol"] == expected_composition


def test_ta_badro_unparameterized_wt_relation_keeps_sample_waypoint() -> None:
    from simulator.battery.waypoints import normalized_composition

    document = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/ta-badro-2021.yaml").read_text(
            encoding="utf-8"
        )
    )
    raw_experiment = next(
        item for item in document["experiments"]
        if item["experiment_id"] == "vp-series"
    )
    sample = _sample_from_plain(raw_experiment["sample"])
    experiment = replace(tabulation_experiment(), sample=sample)

    waypoint = normalized_composition(experiment, _bench())

    assert waypoint.selected is not None
    assert waypoint.selected.route == "normalized_initial_composition"


@pytest.mark.parametrize(
    ("source", "row_token", "expected"),
    (
        (
            "burnham-2015-europium-redox.yaml",
            "burnham_2015_eu_glasses_ad_1400_fm10p5::T=1673.15",
            {
                "SiO2": Decimal("0.5049458537553273816542552134"),
                "Al2O3": Decimal("0.08953938926861110424495235825"),
                "MgO": Decimal("0.1530185996607377846056063220"),
                "CaO": Decimal("0.2524961573153237294951861064"),
            },
        ),
        (
            "kress-carmichael-1991-iron-redox-calibration.yaml",
            "kc91_fe3_t5_B27::T=1710.15",
            None,
        ),
        (
            "cacciatore-zajacz-2026-v-sc-oxybarometer.yaml",
            "cacciatore-zajacz-2026-v-sc-oxybarometer_e7_0_ii_sb_a_glass_sio2",
            {
                "SiO2": Decimal("0.5237582458997467157482953345"),
                "TiO2": Decimal("0.007008385449743635387759676297"),
                "Al2O3": Decimal("0.09759370232179106209878110540"),
                "MnO": Decimal("0.001753431783019619387703747408"),
                "MgO": Decimal("0.1481341018774051528806595342"),
                "CaO": Decimal("0.1131220758010614130892965607"),
                "P2O5": Decimal("0.0008762931927754530146293270149"),
                "Na2O": Decimal("0.02608939345180641525337614298"),
                "K2O": Decimal("0.004621674859555161565835116089"),
                "FeO": Decimal("0.07704269536309537157366345464"),
            },
        ),
        (
            "lpi-lunar-soils.yaml",
            "lpi_1983_soil_10002_provenance_and_characterization",
            {
                "SiO2": Decimal("0.4482179563822329719411890738"),
                "TiO2": Decimal("0.06198483717310117768844669253"),
                "Al2O3": Decimal("0.08520184745324768904604932940"),
                "Cr2O3": Decimal("0.001260807500710294509781235738"),
                "FeO": Decimal("0.1363876711001578529321725113"),
                "MnO": Decimal("0.001800931385365283375364425907"),
                "MgO": Decimal("0.1229854768329683614376478292"),
                "CaO": Decimal("0.1360065465485117312513237041"),
                "Na2O": Decimal("0.004843918023047031788070297471"),
                "K2O": Decimal("0.001084999714845602663994452366"),
                "P2O5": Decimal("0.0002250078858120033659604482770"),
            },
        ),
        (
            "kems-015-hashimoto-1983.yaml",
            "table3_residue_composition_series::T=2273.15:row=20b2:",
            {
                "SiO2": Decimal("0.3704143841895679608300598825"),
                "Al2O3": Decimal("0.02211082773740152264158571330"),
                "FeO": Decimal("0.1550779101975305617296293917"),
                "MgO": Decimal("0.4162731149967589246044486619"),
                "CaO": Decimal("0.03612376287874103019427635068"),
            },
        ),
        (
            "stolyarova-1995-cao-alumina-kems.yaml",
            "stolyarova_1995_ca_partial_pressure_table2::T=1933",
            {"CaO": Decimal("0.143"), "Al2O3": Decimal("0.857")},
        ),
    ),
)
def test_b704_waypoint_guard_keeps_green_composition_for_real_rows(
    tmp_path: Path,
    source: str,
    row_token: str,
    expected: dict[str, Decimal] | None,
) -> None:
    from simulator.battery.waypoints import GapReason, normalized_composition

    result = _migrate_real_extract(tmp_path, source, write=False)
    observation = next(
        row
        for row in result.observations.values()
        if row_token in row.observation_id
    )
    experiment = result.experiments[observation.experiment_id]

    waypoint = normalized_composition(experiment, _bench(), observation)

    if expected is None:
        assert experiment.sample.initial_composition is None
        assert observation.point_conditions["composition"].state.is_unknown
        assert waypoint.selected is None
        assert waypoint.absence is not None
        assert waypoint.absence.reason is GapReason.UNSUPPORTED_PRINT_FORM
        assert any(
            path.endswith(".point_conditions.composition")
            for path in waypoint.absence.missing
        )
        return

    assert waypoint.absence is None
    assert waypoint.selected is not None
    assert waypoint.selected.value == expected


def test_burnham_redox_engine_point_keeps_green_composition_payload(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path, "burnham-2015-europium-redox.yaml", write=False
    )
    observation = next(
        row
        for row in result.observations.values()
        if "burnham_2015_eu_glasses_ad_qz_1400_fm9p5" in row.observation_id
    )
    experiment = result.experiments[observation.experiment_id]
    assert "printed_composition" not in (observation.point_conditions or {})

    request = next(
        item
        for item in engine_point_requests(
            collect_consumer_inputs(
                experiment, _bench(), observation
            )
        )
        if item.readiness.engine == "internal-analytical"
    )
    assert request.payload == {
        "engine": "internal-analytical",
        "temperature_C": 1400.0,
        "pressure_bar": 1.01325,
        "fO2_log": -9.5,
        "composition_mol": {
            "SiO2": 0.6335121030470231,
            "Al2O3": 0.06561522757749116,
            "MgO": 0.11638849242068056,
            "CaO": 0.18448417695480515,
        },
        "composition_method_class": "calculated",
        "composition_notice": (
            "calculated from printed oxide wt% composition; "
            "relation=wt_pct_to_mole_fraction; "
            "inputs=x_i = (w_i / M_i) / Σ_j (w_j / M_j) | "
            "original_unit=wt_pct; locator=Locator(page=33, published_page=254, "
            "pdf_page_index=32, page_verification=None, table_caption_page=None, "
            "table_continued=None, table='1', figure=None, paragraph=None, "
            "section=None, equation=None, line_range=None, note='Table 1 "
            "composition for AD+qz; wt % oxide. Eu2O3 is retained separately "
            "as printed.', source_path=None, record=None)"
        ),
    }


def _internal_engine_point_for_real_extract(
    extract_name: str, observation_fragment: str
):
    path = REPO_ROOT / "data" / "literature" / "extracts" / extract_name
    migrator = migrate_one_extract(REPO_ROOT, path)
    migrator.finalize()
    observation = next(
        row
        for row in migrator.result.observations.values()
        if observation_fragment in row.observation_id
    )
    experiment = migrator.result.experiments[observation.experiment_id]
    bench = (
        migrator.result.benches.get(experiment.bench_id)
        if experiment.bench_id
        else None
    )
    if bench is None:
        bench = _bench()
    inputs = collect_consumer_inputs(experiment, bench, observation)
    return next(
        request
        for request in engine_point_requests(inputs)
        if request.readiness.engine == "internal-analytical"
    )


@pytest.mark.parametrize(
    (
        "extract_name,observation_fragment,expected_composition,"
        "expected_method,expected_notice"
    ),
    [
        pytest.param(
            "kems-042-plante-1979.yaml",
            "plante1979_table2_s1126_r011_quoted",
            {"K2O": 0.33331181591376485, "SiO2": 0.6666881840862351},
            None,
            None,
            id="plante-composition-remains-selected",
        ),
        pytest.param(
            "burnham-2015-europium-redox.yaml",
            "burnham_2015_eu_glasses_morb_1400_fm3p1::T=1673.15:h=9c0023663d9e",
            {
                "SiO2": 0.5437123616112215,
                "Al2O3": 0.07464658136836831,
                "FeO": 0.08461239030570825,
                "MgO": 0.12032361639854668,
                "CaO": 0.17670505031615533,
            },
            "calculated",
            (
                "calculated from printed oxide wt% composition; "
                "relation=wt_pct_to_mole_fraction; "
                "inputs=x_i = (w_i / M_i) / Σ_j (w_j / M_j) | "
                "original_unit=wt_pct; locator=Locator(page=33, "
                "published_page=254, pdf_page_index=32, "
                "page_verification=None, table_caption_page=None, "
                "table_continued=None, table='1', figure=None, "
                "paragraph=None, section=None, equation=None, "
                "line_range=None, note='Table 1 composition for MORB; "
                "wt % oxide. Eu2O3 is retained separately as printed.', "
                "source_path=None, record=None)"
            ),
            id="burnham-calculated-provenance-restored",
        ),
        pytest.param(
            "ts1985.yaml",
            "ts1985_na2o_table2_X0p40_T1300C",
            {"Na2O": 0.4, "SiO2": 0.6},
            None,
            None,
            id="ts1985-accepted-print-restored",
        ),
        pytest.param(
            "sossi-2020-magma-ocean-redox.yaml",
            "sossi_2020_per_f_o2_6_xanes",
            {
                "SiO2": 0.4068489528220175,
                "Al2O3": 0.022117146419593673,
                "FeO": 0.06248542978669028,
                "MgO": 0.48915300024874675,
                "CaO": 0.019313792063263995,
                "Na2O": 0.0,
                "K2O": 0.0,
                "SO2": 8.167865968775996e-05,
            },
            "calculated",
            (
                "calculated from printed oxide wt% composition; "
                "relation=wt_pct_to_mole_fraction; "
                "inputs=x_i = (w_i / M_i) / Σ_j (w_j / M_j) | "
                "original_unit=wt_pct | FeOT (total iron) treated as FeO; "
                "printed key FeOT; locator=Locator(page=14, "
                "published_page=None, pdf_page_index=None, "
                "page_verification=None, table_caption_page=None, "
                "table_continued=None, table='S4', figure=None, "
                "paragraph=None, section=None, equation=None, "
                "line_range=None, note=None, source_path=None, record=None)"
            ),
            id="sossi-sulfur-bearing-print-restored",
        ),
        pytest.param(
            "aithala-2026-magmatic-iron-redox-to-2100c.yaml",
            "aithala_2026_1800_30_xanes",
            # fam13 binds this reviewed SI-8 / Table S-2 row to its PDF source.
            # Printed FeO* is 16.04 wt%; the resulting FeO mole fraction stays
            # 0.13850021506701168 before and after. The notice locator changes
            # from source_path=None to the hashed supplementary PDF path.
            {
                "Al2O3": 0.06887361206879163,
                "CaO": 0.08717220545569997,
                "FeO": 0.13850021506701168,
                "K2O": 0.00019098707132811764,
                "MgO": 0.19301273927716192,
                "Na2O": 0.019818028418173754,
                "P2O5": 0.0005681557637797296,
                "SiO2": 0.4877472929677143,
                "TiO2": 0.004116763910338897,
            },
            "calculated",
            (
                "calculated from printed oxide wt% composition; "
                "relation=wt_pct_to_mole_fraction; "
                "inputs=x_i = (w_i / M_i) / Σ_j (w_j / M_j) | "
                "original_unit=wt_pct | FeOT (total iron) treated as FeO; "
                "printed key FeOT; locator=Locator(page=14, "
                "published_page='SI-8', pdf_page_index=None, "
                "page_verification=None, table_caption_page=None, "
                "table_continued=None, table='S-2', figure=None, "
                "paragraph=None, section=None, equation=None, "
                "line_range=None, note='WDS EPMA composition for 1800-30; "
                "all oxide columns in wt.% as printed.; "
                "source_sha256=ab859d250ab0d4f0b1def8c7b894f22604bb132d644d112769c8e1c27ef750fa', "
                "source_path='raw/aithala-2026-magmatic-iron-redox-to-2100c/"
                "aithala-2026-magmatic-iron-redox-to-2100c-si.pdf', "
                "record=None)"
            ),
            id="aithala-green-notice-has-one-feot-clause",
        ),
        pytest.param(
            "smythe-brenan-2015-cerium-redox.yaml",
            "row=ds09-c3-37",
            {
                "SiO2": 0.7829848990705266,
                "TiO2": 0.0030057828571927255,
                "Al2O3": 0.09126840011594776,
                "MgO": 0.010160498722650815,
                "CaO": 0.020271051941312426,
                "Na2O": 0.06345254501714619,
                "K2O": 0.026684223119929712,
                "Ce2O3": 0.002172599155293784,
            },
            None,
            None,
            id="smythe-volatile-sibling-preserved",
        ),
        pytest.param(
            "kems-015-hashimoto-1983.yaml",
            "T=2073.15:row=c5-(1)",
            {
                "SiO2": 0.40709580956160435,
                "Al2O3": 0.02700382669858546,
                "FeO": 0.030054813370486367,
                "MgO": 0.49255019146982815,
                "CaO": 0.04329535889949569,
            },
            None,
            None,
            id="hashimoto-wt-percent-keys-canonicalized",
        ),
    ],
)
def test_m1_regression_rows_keep_green_internal_engine_point_composition(
    extract_name: str,
    observation_fragment: str,
    expected_composition: dict[str, float],
    expected_method: str | None,
    expected_notice: str | None,
) -> None:
    request = _internal_engine_point_for_real_extract(
        extract_name, observation_fragment
    )

    assert request.readiness.status.value == "ready"
    assert request.payload is not None
    assert request.payload["composition_mol"] == expected_composition
    assert request.payload.get("composition_method_class") == expected_method
    assert request.payload.get("composition_notice") == expected_notice


def test_m1_kang_404_uses_analyzed_melt_at_1873_k() -> None:
    from simulator.battery.identity import celsius_to_kelvin

    request = _internal_engine_point_for_real_extract(
        "kang-2007-sio2-activity-cas-low-silica.yaml",
        "kang_2007_t3_sample_404_sio2_activity",
    )

    # Table 3, p. 808, analyzed melt mass percentages.
    expected = wt_pct_to_mole_fraction({
        "CaO": Decimal(43), "Al2O3": Decimal(42),
        "SiO2": Decimal(6), "MgO": Decimal(9),
    })
    assert request.readiness.status.value == "ready"
    assert request.payload is not None
    assert celsius_to_kelvin(request.payload["temperature_C"]) == Decimal(1873)
    assert request.payload["composition_mol"] == {
        oxide: float(amount) for oxide, amount in expected.components
    }


def test_aithala_named_printed_map_keeps_green_waypoint_precedence() -> None:
    request = _internal_engine_point_for_real_extract(
        "aithala-2026-magmatic-iron-redox-to-2100c.yaml",
        "aithala_2026_2100_30_wdsepma_composition",
    )

    assert request.readiness.status.value == "ready"
    assert request.payload is not None
    assert request.payload["composition_mol"] == {
        "SiO2": 0.5030149189926973,
        "TiO2": 0.004232904404515707,
        "Al2O3": 0.07083370833170857,
        "FeO": 0.12841698080949054,
        "MgO": 0.19764649559059078,
        "CaO": 0.08900277026118869,
        "Na2O": 0.006743724941578754,
        "K2O": 5.2202540287216184e-05,
        "P2O5": 5.629412794243211e-05,
    }
    assert request.payload["composition_notice"] == (
        "calculated from printed FeOT; relation=total_iron_as_FeO; "
        "inputs=FeOT; total iron reported as FeO; Fe3+/Fe2+ not printed"
    )


def test_thomas_wood_chlorine_sibling_counts_toward_dropped_limit(
    tmp_path: Path,
) -> None:
    from simulator.battery.waypoints import GapReason, normalized_composition

    result = _migrate_real_extract(
        tmp_path,
        "thomas-wood-2021-chlorine-silicate-melts.yaml",
        write=False,
    )
    observation = next(
        row
        for row in result.observations.values()
        if "row=agi/cl-027:" in row.observation_id
    )
    composition = observation.point_conditions["composition"]
    assert not composition.state.is_value
    assert "Cl=1.6 wt%" in composition.state.reason
    assert "partial analysis contains unsupported component(s) above 0.5 wt%" in (
        composition.state.reason
    )

    experiment = result.experiments[observation.experiment_id]
    waypoint = normalized_composition(experiment, _bench(), observation)
    assert waypoint.selected is None
    assert waypoint.absence is not None
    assert waypoint.absence.reason is GapReason.UNSUPPORTED_PRINT_FORM


@pytest.mark.parametrize(
    ("case", "wt", "closure_context", "declared", "closure_refusal"),
    (
        # (a) Green rejected this oxide map because it had no positive mass.
        pytest.param(
            "zero-total",
            {"SiO2": "0", "MgO": "0"},
            None,
            None,
            False,
            id="green-no-positive-oxide-mass",
        ),
        # (a) Green read and rejected the negative oxide cell.
        pytest.param(
            "negative-oxide",
            {"SiO2": "101", "MgO": "-1"},
            None,
            None,
            False,
            id="green-negative-amount",
        ),
        # (a) Green read and rejected the non-finite oxide cell.
        pytest.param(
            "non-finite-oxide",
            {"SiO2": Decimal("NaN"), "MgO": "50"},
            None,
            None,
            False,
            id="green-non-finite-amount",
        ),
        # (a) Green rejected the ambiguous FeOT and FeO entries.
        pytest.param(
            "ambiguous-feot",
            {"SiO2": "50", "FeO": "20", "FeOT": "30"},
            None,
            None,
            False,
            id="green-ambiguous-feot",
        ),
        # (a) Green rejected an unknown formula token above the drop limit.
        pytest.param(
            "unknown-token",
            {"SiO2": "60", "MgO": "39", "XxO": "1.0"},
            None,
            None,
            False,
            id="green-unknown-token",
        ),
        # (a) Green read and refused in-map XxO; the nested duplicate cannot replace that source.
        pytest.param(
            "in-map-and-nested-unknown-token",
            {"SiO2": "50", "MgO": "49", "XxO": "1.0"},
            {"point_conditions": {"printed_composition": {"XxO": "1.0"}}},
            None,
            False,
            id="green-unknown-token-source-wins-over-nested-copy",
        ),
        # (b) Green never read nested XxO; only m1 sees its unsupported mass.
        pytest.param(
            "nested-unknown-token",
            {"SiO2": "50", "MgO": "50"},
            {"point_conditions": {"printed_composition": {"XxO": "1.0"}}},
            None,
            True,
            id="m1-nested-unknown-token",
        ),
        # (a) Green read and rejected the numeric unsupported label in its map.
        pytest.param(
            "unknown-label",
            {"SiO2": "50", "MgO": "49", "unknown-component": "1.0"},
            None,
            None,
            False,
            id="green-unknown-label-over-trace-limit",
        ),
        # (b) Green never read a nested unsupported label; m1 flags its excess.
        pytest.param(
            "nested-unknown-label",
            {"SiO2": "50", "MgO": "50"},
            {
                "point_conditions": {
                    "printed_composition": {"unknown-component": "1.0"}
                }
            },
            None,
            True,
            id="m1-nested-unknown-label-over-trace-limit",
        ),
        # The combined dropped mass stays within the inclusive 0.5 wt% limit.
        pytest.param(
            "formula-unknown-and-chloride-traces",
            {"SiO2": "50", "MgO": "49.5", "XxO": "0.3", "Cl": "0.2"},
            None,
            None,
            None,
            id="combined-dropped-traces-project-with-notice",
        ),
        # (a) Green read XxO inside the map; nested Cl pushes dropped mass above 0.5.
        pytest.param(
            "unknown-token-and-nested-chloride-trace",
            {"SiO2": "50", "MgO": "49.7", "XxO": "0.3"},
            {"point_conditions": {"printed_composition": {"Cl": "0.4"}}},
            None,
            False,
            id="green-unknown-token-plus-nested-chloride-over-limit",
        ),
        # (a) Green read and rejected the malformed oxide cell.
        pytest.param(
            "malformed-oxide-cell",
            {"SiO2": "50", "MgO": "unreadable"},
            None,
            None,
            False,
            id="green-malformed-oxide-cell",
        ),
        # (a) Green read S inside the converted map because S is a component key.
        pytest.param(
            "malformed-map-sulfur",
            {"SiO2": "50", "MgO": "50", "S": "unreadable"},
            None,
            None,
            False,
            id="green-malformed-sulfur-in-oxide-map",
        ),
        # (a) Green rejected the explicitly blank Al2O3 cell.
        pytest.param(
            "missing-major",
            {"SiO2": "50", "MgO": "50", "Al2O3": None},
            None,
            None,
            False,
            id="green-blank-major-cell",
        ),
        # (b) Green accepted the oxide map; m1 found only 94.9 wt% kept mass.
        pytest.param(
            "partial-94.9",
            {"SiO2": "50", "MgO": "44.9"},
            None,
            None,
            True,
            id="m1-kept-total-below-95",
        ),
        # (b) Green accepted the oxide map; m1 found 105.1 wt% kept mass.
        pytest.param(
            "over-limit-105.1",
            {"SiO2": "60", "MgO": "45.1"},
            None,
            None,
            True,
            id="m1-kept-total-above-105",
        ),
        # (b) Green ignores sibling Cl; m1 rejects recognized mass above the limit.
        pytest.param(
            "chloride-trace",
            {"SiO2": "50", "MgO": "49"},
            {
                "composition_wt_pct": {"SiO2": "50", "MgO": "49"},
                "Cl_wt_pct": "1.0",
            },
            {"SiO2": "50", "MgO": "49"},
            True,
            id="m1-recognized-non-oxide-over-limit",
        ),
        # (b) Green supports these oxides; m1 finds no engine-supported oxide mass.
        pytest.param(
            "green-supported-engine-unsupported-oxides",
            {"B2O3": "50", "Li2O": "50"},
            None,
            None,
            True,
            id="green-supported-oxides-fail-m1-kept-total",
        ),
        # (b) Green did not read this sibling volatile; m1 rejects its negative amount.
        pytest.param(
            "sibling-volatile-negative",
            {"SiO2": "50", "MgO": "50"},
            {"H2O_wt_pct": "-1"},
            None,
            True,
            id="m1-negative-sibling-volatile",
        ),
        # (b) Green did not read this unreadable sibling volatile.
        pytest.param(
            "sibling-volatile-malformed",
            {"SiO2": "50", "MgO": "50"},
            {"H2O_wt_pct": "unreadable"},
            None,
            True,
            id="m1-malformed-sibling-volatile",
        ),
        # (b) Green did not read sibling S outside the converted map; m1 rejects it.
        pytest.param(
            "sibling-sulfur-malformed",
            {"SiO2": "50", "MgO": "50"},
            {"S": "unreadable"},
            None,
            True,
            id="m1-malformed-sibling-sulfur",
        ),
        # (b) Green did not read the nested printed volatile.
        pytest.param(
            "nested-printed-volatile-malformed",
            {"SiO2": "50", "MgO": "50"},
            {"point_conditions": {"printed_composition": {"H2O": "unreadable"}}},
            None,
            True,
            id="m1-malformed-nested-printed-volatile",
        ),
        # (b) Green did not read this closure-only sulfur value.
        pytest.param(
            "closure-only-negative",
            {"SiO2": "50", "MgO": "50"},
            {"_migrate_closure_only_components": {"S": "-1"}},
            None,
            True,
            id="m1-negative-closure-only-component",
        ),
        # (b) Green ignores both aliases; m1 reports malformed nested H2O.
        pytest.param(
            "duplicate-volatile-alias-malformed",
            {"SiO2": "100"},
            {
                "composition_wt_pct": {"SiO2": "100"},
                "H2O_wt_pct": "0",
                "point_conditions": {"printed_composition": {"H2O": "unreadable"}},
            },
            {"SiO2": "100"},
            True,
            id="malformed-duplicate-volatile-alias",
        ),
        # Accepted with disclosure: unknown XxO is within the 0.5 wt% drop limit.
        pytest.param(
            "formula-unknown-trace",
            {"SiO2": "49.85", "MgO": "49.85"},
            {"composition_wt_pct": {"SiO2": "49.85", "MgO": "49.85", "XxO": "0.3"}},
            {"SiO2": "49.85", "MgO": "49.85", "XxO": "0.3"},
            None,
            id="m1-unknown-formula-trace-disclosed",
        ),
        # Accepted with disclosure: unknown label is within the 0.5 wt% drop limit.
        pytest.param(
            "unknown-component-trace",
            {
                "SiO2": "49.85",
                "MgO": "49.85",
                "unknown-component": "0.3",
            },
            None,
            None,
            None,
            id="m1-unknown-label-trace-disclosed",
        ),
        # Wrapper metadata is ignored while the numeric oxide map is accepted.
        pytest.param(
            "metadata-basis",
            {"SiO2": "50", "MgO": "50", "basis": "oxide"},
            None,
            None,
            None,
            id="metadata-basis-string-is-ignored",
        ),
        # (a) Green's negative oxide refusal wins over the volatile diagnostic.
        pytest.param(
            "oxide-negative-and-volatile-negative",
            {"SiO2": "101", "MgO": "-1"},
            {"H2O_wt_pct": "-1"},
            None,
            False,
            id="green-oxide-negative-wins-over-m1-volatile-negative",
        ),
    ),
)
def test_mass_closure_refusal_check_order(
    case: str,
    wt: dict[str, object],
    closure_context: object,
    declared: dict[str, object] | None,
    closure_refusal: bool | None,
) -> None:
    converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
        wt,
        closure_context=closure_context,
        declared_component_map=declared,
    )

    if closure_refusal is None:
        assert converted is not None, case
        assert refusal is None, case
        if case in {
            "formula-unknown-trace",
            "unknown-component-trace",
            "formula-unknown-and-chloride-traces",
        }:
            notice = _projection_notice_from_printed_map(
                wt,
                closure_context=closure_context,
                quantity=Quantity.ACTIVITY,
                origin="test",
                declared_component_map=declared,
            )
            assert notice is not None, case
            expected_dropped = {
                "formula-unknown-trace": ("XxO",),
                "unknown-component-trace": ("unknown-component",),
                "formula-unknown-and-chloride-traces": ("XxO", "Cl"),
            }[case]
            assert notice.dropped == expected_dropped, case
        return

    assert converted is None, case
    assert refusal is not None, case
    assert refusal.closure_refusal is closure_refusal, (case, refusal)
    if case == "sibling-volatile-negative":
        assert "negative or non-finite amount" in refusal.reason
    if case == "sibling-volatile-malformed":
        assert "malformed printed volatile component amount" in refusal.reason
    if case == "malformed-map-sulfur":
        assert "malformed printed component amount for 'S'" in refusal.reason
    if case == "sibling-sulfur-malformed":
        assert "malformed printed component amount for 'S'" in refusal.reason
    if case == "nested-printed-volatile-malformed":
        assert "malformed printed volatile component amount" in refusal.reason
    if case == "closure-only-negative":
        assert "negative or non-finite amount" in refusal.reason
    if case == "duplicate-volatile-alias-malformed":
        assert "malformed printed volatile component amount" in refusal.reason
    if case == "oxide-negative-and-volatile-negative":
        assert "printed component has negative or non-finite amount" in refusal.reason
    if case in {"unknown-token", "formula-unknown-and-chloride-traces"}:
        assert "partial analysis contains unsupported component(s) above" in (
            refusal.reason
        )
    if case in {"nested-unknown-token", "unknown-token-and-nested-chloride-trace"}:
        assert "partial analysis contains unsupported component(s) above" in (
            refusal.reason
        )
    if case == "green-supported-engine-unsupported-oxides":
        assert "no engine-supported oxide mass" in refusal.reason


def test_malformed_closure_only_component_is_flagged() -> None:
    converted, refusal = migrate_module._wt_percent_conversion_or_refusal(
        {"SiO2": "50", "MgO": "50"},
        closure_context={"_migrate_closure_only_components": {"S": "unreadable"}},
    )

    assert converted is None
    assert refusal is not None and refusal.closure_refusal
    assert "malformed printed closure component amount" in refusal.reason


@pytest.mark.parametrize(
    ("payload", "declared_map"),
    (
        pytest.param(None, False, id="non-mapping-input"),
        pytest.param(
            {"SiO2": "50", "MgO": "50"},
            False,
            id="unmarked-flat-map",
        ),
    ),
)
def test_green_parser_refuses_unmapped_inputs(
    payload: object,
    declared_map: bool,
) -> None:
    # Green 0418c0fd9 returned no map for both parser-level refusal shapes.
    assert _oxide_map_from_mapping(payload, declared_map=declared_map) is None


def test_markova_table2_migrates_both_quantities_and_printed_charge(tmp_path: Path) -> None:
    result = _migrate_real_extract(
        tmp_path,
        "kems-026-markova-1984.yaml",
        use_repository_index_row=True,
    )
    prefix = "kems-026-markova-1984::markova_1984_table2_residual_melt_"
    rows = {
        observation_id: to_plain(observation)
        for observation_id, observation in result.observations.items()
        if observation_id.startswith(prefix)
    }
    # Printed M drives every oxide at the same step. A misprinted
    # oxide affects only its own reference, even on the same row.
    flagged = {
        (obs.experiment_id.rsplit("::", 1)[-1], str(obs.identity.temperature_K.value),
         obs.identity.species.formula)
        for obs in result.observations.values()
        for notice in obs.notices
        if notice.kind is NoticeKind.SOURCE_DISAGREEMENT
        and notice.reason.startswith("source_internally_inconsistent: printed_value_inconsistent")
    }
    assert flagged == {
        ("VI", "2156.15", "CaO"), ("VI", "2480.15", "Al2O3"),
        ("V", "2392.15", "CaO"),
    } | {
        ("V", temperature, species)
        for temperature in ("1749.15", "1992.15")
        for species in ("unknown", "SiO2", "Al2O3", "FeO", "MgO", "CaO")
    }
    mass_loss_rows = {
        observation_id: row
        for observation_id, row in rows.items()
        if _quantity(row) == "mass_loss_fraction"
    }
    assert len(mass_loss_rows) == 24
    assert {
        row["identity"]["species"]["formula"] for row in mass_loss_rows.values()
    } == {"unknown"}
    assert sum(
        row["admission"]["status"] == "admitted"
        for row in mass_loss_rows.values()
    ) == 22
    zero_rows = [
        row
        for row in mass_loss_rows.values()
        if Decimal(row["value"]["point"]) == Decimal("0")
    ]
    assert len(zero_rows) == 2
    for row in zero_rows:
        assert row["admission"]["status"] == "pending"
        temperature = row["identity"]["temperature_K"]
        assert temperature["tag"] == "unknown"
        assert temperature["reason"] == "no single temperature_K mapped from source"
        assert "value" not in temperature
        temperature_condition = row["point_conditions"]["temperature_K"]
        assert temperature_condition["state"]["tag"] == "unknown"
        assert temperature_condition["state"]["reason"] == (
            "T=0 denotes the initial charge and is not a run temperature."
        )
        assert temperature_condition["locator"]["published_page"] == 510
        assert temperature_condition["locator"]["pdf_page_index"] == 1
        assert temperature_condition["locator"]["table"] == "2"
    assert {
        Decimal(row["value"]["point"])
        for row in mass_loss_rows.values()
    } == {
        Decimal(value)
        for value in (
            "0",
            "0.0146", "0.0416", "0.0974", "0.218", "0.3835", "0.6521",
            "0.8605", "0.8925", "0.9181", "0.9551", "0.9884", "0.0117",
            "0.0489", "0.1441", "0.3717", "0.5353", "0.6601", "0.6935",
            "0.7133", "0.7619", "0.8368", "0.9799",
        )
    }

    residue = {
        observation_id: row
        for observation_id, row in rows.items()
        if _quantity(row) == "residue_component_composition"
    }
    assert len(residue) == 110
    in_band_residue = {
        observation_id: row
        for observation_id, row in residue.items()
        if Decimal("1950")
        <= Decimal(row["identity"]["temperature_K"]["value"])
        <= Decimal("2473.15")
    }
    assert len(in_band_residue) == 65
    for observation_id, row in in_band_residue.items():
        assert row["value"]["kind"] == "point", observation_id
        assert row["identity"]["species"]["phase"]["value"] == "l", observation_id
        assert row["evidence"]["class"]["value"] == "measured_direct", observation_id
        temperature = row["point_conditions"]["temperature_K"]
        assert temperature["state"]["tag"] == "value", observation_id
        assert temperature["locator"]["table"] == "2", observation_id

    printed_cells = {
        ("VI", "1749.15", "MgO"): Decimal("36.92"),
        ("VI", "1999.15", "SiO2"): Decimal("41.77"),
        ("VI", "1999.15", "CaO"): Decimal("8.89"),
        ("VI", "2156.15", "SiO2"): Decimal("18.6"),
        ("VI", "2311.15", "MgO"): Decimal("0.0"),
        ("V", "1992.15", "MgO"): Decimal("8.11"),
        ("V", "2473.15", "CaO"): Decimal("18.57"),
    }
    for (panel, temperature, oxide), expected in printed_cells.items():
        matching = [
            row
            for observation_id, row in residue.items()
            if row["experiment_id"].endswith(f"::{panel}")
            and row["identity"]["species"]["formula"] == oxide
            and row["identity"]["temperature_K"]["value"] == temperature
        ]
        assert len(matching) == 1
        assert Decimal(matching[0]["value"]["point"]) == expected

    charges = {
        "VI": {
            "SiO2": Decimal("44.02"), "Al2O3": Decimal("4.56"),
            "FeO": Decimal("8.04"), "MgO": Decimal("36.44"),
            "CaO": Decimal("6.95"),
        },
        "V": {
            "SiO2": Decimal("52.32"), "Al2O3": Decimal("19.13"),
            "FeO": Decimal("9.37"), "MgO": Decimal("6.25"),
            "CaO": Decimal("12.93"),
        },
    }
    extract = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/kems-026-markova-1984.yaml").read_text(
            encoding="utf-8"
        )
    )
    source_values = {
        observation["values"]["composition_id"]: observation["values"]
        for observation in extract["species"]["SiO2"]["observations"]
        if observation["values"].get("quantity") == "residue_composition_vs_time"
    }
    for panel, charge in charges.items():
        assert sum(charge.values(), Decimal("0")) == {
            "VI": Decimal("100.01"),
            "V": Decimal("100.00"),
        }[panel]
        assert migrate_module._percent_composition_closure_error(
            charge, "mass"
        ) is None
        series = source_values[panel]["series"]
        panel_rows = [
            row
            for row in mass_loss_rows.values()
            if row["experiment_id"].endswith(f"::{panel}")
        ]
        assert len(panel_rows) == len(series)
        for row, source_point in zip(panel_rows, series):
            expected = (
                charge
                if source_point.get("T_C_is_initial_composition")
                else {
                    oxide: as_decimal(source_point[f"{oxide}_wt_pct"])
                    for oxide in charge
                }
            )
            assert _printed_wt_map(row) == expected

    for panel in charges:
        for row in residue.values():
            if not row["experiment_id"].endswith(f"::{panel}"):
                continue
            temperature_c = (
                Decimal(row["identity"]["temperature_K"]["value"])
                - Decimal("273.15")
            )
            source_point = next(
                point
                for point in source_values[panel]["series"]
                if "T_C" in point
                and as_decimal(point["T_C"]) == temperature_c
            )
            expected = {
                oxide: as_decimal(source_point[f"{oxide}_wt_pct"])
                for oxide in charges[panel]
            }
            assert _printed_wt_map(row) == expected
            composition = _state_value(row["point_conditions"]["composition"])
            assert composition["amount_basis"] == "mole_fraction"
            actual_moles = {
                oxide: as_decimal(amount)
                for oxide, amount in composition["components"]
            }
            assert actual_moles == dict(wt_pct_to_mole_fraction(expected).components)

    for panel, charge in charges.items():
        panel_rows = [
            row
            for row in mass_loss_rows.values()
            if row["experiment_id"].endswith(f"::{panel}")
        ]
        experiment_ids = {row["experiment_id"] for row in panel_rows}
        assert len(experiment_ids) == 1
        sample = result.experiments[next(iter(experiment_ids))].sample
        assert sample.printed_composition is not None
        assert {
            oxide: as_decimal(value)
            for oxide, value in sample.printed_composition.state.value.items()
        } == charge
        expected_identity = dict(wt_pct_to_mole_fraction(charge).components)
        panel_residue = [
            row
            for row in residue.values()
            if row["experiment_id"].endswith(f"::{panel}")
        ]
        assert len(panel_residue) == 55
        for row in panel_residue:
            assert _identity_composition_components(row) == expected_identity


@pytest.mark.parametrize(
    "mode",
    ("tie", "missing-point", "missing-coordinates", "mismatched-coordinates"),
)
def test_markova_residue_uses_its_point_map_without_parent_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from simulator.battery import migrate as migration

    original = migration.Migrator._emit_exploded_point

    def emit(self, **kwargs):
        item = kwargs["item"]["item"]
        if (
            isinstance(item, dict)
            and item.get("T_C") == 1476
            and "MgO_wt_pct" in item
            and as_decimal(str(item.get("MgO_wt_pct"))) == Decimal("36.92")
        ):
            kwargs = dict(kwargs)
            parent_values = dict(kwargs["parent_values"])
            series = list(parent_values["series"])
            if mode == "tie":
                match = next(
                    point
                    for point in series
                    if point.get("T_C") == item.get("T_C")
                    and point.get("mass_loss_pct") == item.get("mass_loss_pct")
                )
                series.append({**match, "SiO2_wt_pct": Decimal("99")})
                parent_values["series"] = series
                kwargs["parent_values"] = parent_values
            elif mode == "missing-point":
                parent_values["series"] = []
                kwargs["parent_values"] = parent_values
            elif mode == "missing-coordinates":
                item = dict(item)
                item.pop("T_C", None)
                item.pop("mass_loss_pct", None)
                kwargs["item"] = {**kwargs["item"], "item": item}
            elif mode == "mismatched-coordinates":
                item = dict(item)
                item["mass_loss_pct"] = Decimal(str(item["mass_loss_pct"])) + Decimal(
                    "1e-12"
                )
                kwargs["item"] = {**kwargs["item"], "item": item}
        return original(self, **kwargs)

    monkeypatch.setattr(migration.Migrator, "_emit_exploded_point", emit)
    result = _migrate_real_extract(
        tmp_path,
        "kems-026-markova-1984.yaml",
        use_repository_index_row=True,
    )
    matches = []
    for observation in result.observations.values():
        row = to_plain(observation)
        if (
            _quantity(row) == "residue_component_composition"
            and row["identity"]["species"]["formula"] == "MgO"
            and Decimal(row["value"]["point"]) == Decimal("36.92")
        ):
            matches.append(row)
    assert len(matches) == 1
    assert _printed_wt_map(matches[0]) == {
        "SiO2": Decimal("44.4"),
        "Al2O3": Decimal("4.62"),
        "FeO": Decimal("7.01"),
        "MgO": Decimal("36.92"),
        "CaO": Decimal("7.05"),
    }


def test_holzheid_v69_activity_does_not_gain_printed_composition(
    tmp_path: Path,
) -> None:
    result = _migrate_real_extract(
        tmp_path,
        "holzheid-1997-feo-nio-coo-activity-metal-saturated.yaml",
        use_repository_index_row=True,
    )
    stem = "holzheid-1997-feo-nio-coo-activity-metal-saturated"
    parent_id = "holzheid_1997_table3a_ad_co_variable_mgo_1_1"
    source = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts" / f"{stem}.yaml").read_text(
            encoding="utf-8"
        )
    )
    source_row = next(
        point
        for observation in source["species"]["CoO"]["observations"]
        if observation["observation_id"] == parent_id
        for point in observation["values"]["series"]
        if point["run"] == "V 69"
    )
    assert as_decimal(str(source_row["CoO_wt_pct"])) == as_decimal("2.03")
    assert as_decimal(str(source_row["MgO_wt_pct"])) == as_decimal("6.97")

    prefix = f"{stem}::{parent_id}::"
    matches = [
        observation
        for observation_id, observation in result.observations.items()
        if observation_id.startswith(prefix)
    ]
    assert len(matches) == 1
    assert "printed_composition" not in (matches[0].point_conditions or {})


def test_bulk_property_rows_do_not_use_sample_code_as_formula() -> None:
    """MLS-* / MS[0-9] are sample labels, not chemical formulas."""

    bad: list[str] = []
    for obs in _iter_store_observations():
        if _quantity(obs) not in _BULK_QUANTITIES:
            continue
        formula = _formula(obs)
        if formula and _SAMPLE_CODE_FORMULA.match(formula):
            bad.append(f"{obs.get('observation_id')} formula={formula}")
    assert not bad, bad[:20]


def test_mls_1a_case_duplicate_is_one_identity() -> None:
    """MLS-1a and MLS-1A are one material; bulk rows share one species formula."""

    formulas: set[str] = set()
    found: list[str] = []
    for obs in _iter_store_observations():
        oid = str(obs.get("observation_id") or "")
        if not any(oid.startswith(prefix) for prefix in _MLS_BULK_ID_PREFIXES):
            continue
        if _quantity(obs) not in _BULK_QUANTITIES:
            continue
        found.append(oid)
        formulas.add(_formula(obs))
    assert len(found) == len(_MLS_BULK_ID_PREFIXES), found
    assert all(
        any(oid.startswith(prefix) for oid in found)
        for prefix in _MLS_BULK_ID_PREFIXES
    ), found
    assert len(formulas) == 1, formulas
    formula = next(iter(formulas))
    assert formula, "MLS bulk rows have empty species.formula"
    assert not _SAMPLE_CODE_FORMULA.match(formula), formula


_PLANTE_CHARGE_WT = {"K2O": "43.94", "SiO2": "56.06"}
# The regen replaced bare ordinal experiment ids with descriptive slugs.
_PLANTE_EXPERIMENT_ID = "10.6028/nbs.sp.561v1::experiment::k2o-sio2-effusion-series"


def _plante_evolving_extract() -> dict:
    """Two Table 2 rows of one K2Si2O5 charge; residual wt% changes, charge does not."""

    charge = {"K2O": 43.94, "SiO2": 56.06}
    sample = {
        "form": "crystalline K2Si2O5",
        "printed_composition": charge,
        "locator": {
            "published_page": 276,
            "table": "2",
            "note": "Series 1104 first row; K2Si2O5 charge as loaded",
        },
    }
    equipment = {
        "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
        "cell_material": {
            "value": "platinum Knudsen cell",
            "locator": {"published_page": 267, "figure": "2"},
        },
        "sample": sample,
    }

    def row(oid: str, t_k: float, k2o: float, sio2: float) -> dict:
        return {
            "observation_id": oid,
            "type": "activity_coefficient",
            "locator": {
                "table": "2",
                "published_page": 276,
                "note": f"{oid} residual melt",
            },
            "phase": "K2O-SiO2_binary_silicate_melt",
            "regime": "kems_effusion",
            "units": "dimensionless",
            "values": {
                "quantity": "activity_vapor_reference_eq7",
                "method_class": "measured_direct",
                "activity": 1.0e-16,
                "composition_wt_pct": {"K2O": k2o, "SiO2": sio2},
                "T_K_as_published": t_k,
                "series": 1104,
            },
            "equipment": equipment,
        }

    return {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {
            "citation": "Fixture, A. (2026), Test Journal 1:1, DOI 10.1234/FIXTURE",
            "doi": "10.1234/FIXTURE",
        },
        "extraction": {"method": "unit_test", "date": "2026-09-19", "worker": "pytest"},
        "review_status": "draft",
        "fidelity_samples": [],
        "species": {
            "K2O": {
                "observations": [
                    row("plante_s1104_start", 1302.0, 43.94, 56.06),
                    row("plante_s1104_later", 1396.0, 40.36, 59.64),
                ]
            }
        },
    }


def test_migrate_plante_shaped_charge_survives_residual_evolution(tmp_path: Path) -> None:
    """Evolving composition_wt_pct is the residual; Sample keeps the loaded charge.

    Fail-proof: vocabulary maps composition_wt_pct → Sample.printed_composition,
    so two residuals conflict and the merge wipes Sample to {}.
    """

    root = _write_min_tree(tmp_path, _plante_evolving_extract())
    result = migrate(root, write=False)
    start = result.observations["fixture-source::plante_s1104_start"]
    later = result.observations["fixture-source::plante_s1104_later"]
    assert start.experiment_id == later.experiment_id
    experiment = result.experiments[start.experiment_id]
    printed = experiment.sample.printed_composition
    assert printed is not None and printed.state.is_value, (
        "Sample.printed_composition was wiped by residual composition_wt_pct"
    )
    wt = printed.state.value
    assert as_decimal(wt["K2O"]) == as_decimal("43.94")
    assert as_decimal(wt["SiO2"]) == as_decimal("56.06")
    assert experiment.sample.form is not None and experiment.sample.form.state.is_value
    assert experiment.sample.form.state.value == "crystalline K2Si2O5"
    assert experiment.sample.mass_kg is None
    initial = experiment.sample.initial_composition
    assert initial is not None and initial.state.is_value
    assert initial.state.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert initial.inference is not None
    assert initial.inference.relation == "wt_pct_to_mole_fraction"
    start_x = dict(start.identity.composition.value.components)
    later_x = dict(later.identity.composition.value.components)
    assert start_x != later_x


def test_registry_charge_repeated_by_row_keeps_derived_initial_composition(
    tmp_path: Path,
) -> None:
    raw = _plante_evolving_extract()
    charge = dict(_PLANTE_CHARGE_WT)
    raw["experiments"] = [
        {
            "experiment_id": "k2o-sio2-effusion-series",
            "method": "knudsen_effusion",
            "sample": {
                "composition_role": INITIAL_CHARGE_ONLY_PROXY_FLAG,
                "initial_composition": {
                    "state": {
                        "tag": "value",
                        "value": {
                            "basis": "printed_oxides",
                            "amount_basis": "mass_percent",
                            "components": [[key, value] for key, value in charge.items()],
                        },
                    },
                    "locator": {"table": "2", "published_page": 276},
                }
            },
        }
    ]
    for observation in raw["species"]["K2O"]["observations"]:
        observation["experiment"] = "k2o-sio2-effusion-series"

    result = migrate(_write_min_tree(tmp_path, raw), write=False)

    experiment_id = result.observations[
        "fixture-source::plante_s1104_start"
    ].experiment_id
    experiment = result.experiments[experiment_id]
    initial = experiment.sample.initial_composition
    assert initial is not None and initial.state.is_value
    assert initial.state.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert initial.inference is not None
    assert initial.inference.relation == "wt_pct_to_mole_fraction"
    expected = wt_pct_to_mole_fraction(
        {key: as_decimal(value) for key, value in _PLANTE_CHARGE_WT.items()}
    )
    assert dict(initial.state.value.components) == dict(expected.components)


def test_plante_1979_migrator_keeps_typed_k2si2o5_initial(
    tmp_path: Path,
) -> None:
    """Table 2's K2Si2O5 charge stays a typed initial after migration.

    The committed work snapshot can keep a stale initial after the migrator
    stops deriving one. This runs the migrator on the extract.
    """

    result = _migrate_real_extract(tmp_path, "kems-042-plante-1979.yaml")
    experiment = result.experiments[_PLANTE_EXPERIMENT_ID]
    printed = experiment.sample.printed_composition
    assert printed is not None and printed.state.is_value
    assert as_decimal(printed.state.value["K2O"]) == as_decimal(_PLANTE_CHARGE_WT["K2O"])
    assert as_decimal(printed.state.value["SiO2"]) == as_decimal(_PLANTE_CHARGE_WT["SiO2"])
    assert printed.locator is not None
    assert str(printed.locator.table) == "2"
    assert printed.locator.published_page == 276
    initial = experiment.sample.initial_composition
    assert initial is not None and initial.state.is_value
    assert initial.state.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert initial.state.value.proxy_flag is None
    assert initial.inference is not None
    assert initial.inference.relation == "wt_pct_to_mole_fraction"
    expected = wt_pct_to_mole_fraction(
        {key: as_decimal(value) for key, value in _PLANTE_CHARGE_WT.items()}
    )
    assert dict(initial.state.value.components) == dict(expected.components)
    rows = [
        observation
        for observation in result.observations.values()
        if observation.experiment_id == _PLANTE_EXPERIMENT_ID
    ]
    assert len(rows) == 383
    start = next(
        observation
        for observation in rows
        if observation.observation_id.endswith(
            "plante1979_table2_k2o_s1104_000_1302K"
        )
    )
    later = next(
        observation
        for observation in rows
        if observation.observation_id.endswith(
            "plante1979_table2_k2o_s1104_027_1396K"
        )
    )
    assert start.identity.composition is not None and start.identity.composition.is_value
    assert later.identity.composition is not None and later.identity.composition.is_value
    assert dict(start.identity.composition.value.components) != dict(
        later.identity.composition.value.components
    )


# Printed starting charges typed on the extract. Mole fractions come from
# the owner converter, not from a pasted inventory.
_RESTORED_STARTING_WT = {
    "10.1016/j.gca.2007.09.005::experiment::type-b-cai-like-lab-melt": {
        "MgO": "11.48",
        "SiO2": "46",
        "Al2O3": "19.39",
        "CaO": "23.12",
    },
    "10.6028/nbs.ir.81-2279::experiment::hastie-1981-measured-soda-lime-glass": {
        "Na2O": "17",
        "CaO": "12",
        "SiO2": "71",
    },
    "9b5da9588d7a8a5c096c8f6ded983435c30a2876fdd6b5d84c73bada9f2f8973::experiment::cai-aerodynamic-levitation-series": {
        "MgO": "12",
        "SiO2": "46",
        "Al2O3": "19",
        "CaO": "23",
    },
}



_RESTORED_STARTING_EXTRACTS = {
    "10.1016/j.gca.2007.09.005::experiment::type-b-cai-like-lab-melt": (
        "kems-010-richter-2007.yaml"
    ),
    "10.6028/nbs.ir.81-2279::experiment::hastie-1981-measured-soda-lime-glass": (
        "kems-020-hastie-1981-nbsir.yaml"
    ),
    "9b5da9588d7a8a5c096c8f6ded983435c30a2876fdd6b5d84c73bada9f2f8973::experiment::cai-aerodynamic-levitation-series": (
        "llnl-2021-cai-aerodynamic-levitation.yaml"
    ),
}

# Green 4153a7c4b SiO2 mole fraction for the Table 1 analytical SNW glass,
# printed order SiO2 then Fe2O3. Alphabetical conversion ends in 8557.
_PLANTE_HASTIE_GREEN_SIO2 = Decimal("0.5938921582998945505736528565")
_PLANTE_HASTIE_ROWS = (
    "plante_hastie_1983_table1_snw_glass_composition",
    "plante_hastie_1983_detection_limits_quoted",
)
_SHORNIKOV_PRESSURE_ROWS = (
    "shornikov_2025_k_pressure_range_1450_1500k",
    "shornikov_2025_na_pressure_range_1450_1500k",
)
_SHORNIKOV_EXPERIMENT = "saratov-chondrule-kems-series"


def _observation(result, local_id: str):
    return next(
        observation
        for observation in result.observations.values()
        if observation.observation_id.endswith("::" + local_id)
    )


def _extract_values(name: str, local_id: str) -> dict:
    document = yaml.safe_load(
        (REPO_ROOT / "data" / "literature" / "extracts" / name).read_text(
            encoding="utf-8"
        )
    )
    for species in document["species"].values():
        for observation in species.get("observations") or ():
            if observation.get("observation_id") == local_id:
                return observation["values"]
    raise AssertionError(local_id)


def test_restored_starting_charges_match_printed_weights(tmp_path: Path) -> None:
    """Richter, Hastie, and LLNL keep the printed starting charge."""

    found = {}
    for experiment_id, name in _RESTORED_STARTING_EXTRACTS.items():
        result = _migrate_real_extract(tmp_path / name, name)
        found[experiment_id] = result.experiments[experiment_id]
    for experiment_id, weights in _RESTORED_STARTING_WT.items():
        initial = found[experiment_id].sample.initial_composition
        assert initial is not None and initial.state.is_value
        assert initial.state.value.amount_basis is AmountBasis.MOLE_FRACTION
        assert initial.state.value.proxy_flag is None
        assert initial.inference is not None
        assert initial.inference.relation == "wt_pct_to_mole_fraction"
        expected = wt_pct_to_mole_fraction(
            {oxide: as_decimal(weight) for oxide, weight in weights.items()}
        )
        assert dict(initial.state.value.components) == dict(expected.components)


def test_plante_hastie_analytical_rows_keep_printed_order(tmp_path: Path) -> None:
    """Table 1 analytical glass keeps printed order and green's SiO2 digit.

    The sorted printed fingerprint reorders the oxides and changes SiO2's
    last digit. These two rows are the measured composition and the
    detection-limit quote of that same map. They are not initial_charge_only.
    """

    values = _extract_values(
        "kems-027-plante-hastie-1983.yaml", _PLANTE_HASTIE_ROWS[0]
    )
    printed = values["composition_wt_pct"]
    expected = wt_pct_to_mole_fraction(
        {oxide: as_decimal(weight) for oxide, weight in printed.items()}
    )
    assert dict(expected.components)["SiO2"] == _PLANTE_HASTIE_GREEN_SIO2
    result = _migrate_real_extract(tmp_path, "kems-027-plante-hastie-1983.yaml")
    for local_id in _PLANTE_HASTIE_ROWS:
        observation = _observation(result, local_id)
        point = observation.point_conditions or {}
        assert list(point)[:2] == ["composition", "printed_composition"]
        composition = point["composition"]
        assert composition.state.is_value
        assert composition.state.value.proxy_flag is None
        assert [name for name, _amount in composition.state.value.components] == list(
            printed
        )
        assert dict(composition.state.value.components) == dict(expected.components)
        identity = observation.identity.composition
        assert identity is not None and identity.is_value
        assert dict(identity.value.components) == dict(expected.components)


def test_shornikov_pressure_rows_use_initial_charge_as_flagged_proxy(
    tmp_path: Path,
) -> None:
    """The p.115 start charge is a flagged proxy for p.116 pressure rows."""

    values = _extract_values(
        "shornikov-2025-saratov-alkali-evaporation.yaml",
        _SHORNIKOV_PRESSURE_ROWS[0],
    )
    role = values["composition_role"]
    assert role["value"] == INITIAL_CHARGE_ONLY_PROXY_FLAG
    assert role["locator"]["published_page"] == 115
    assert role["quote"] == (
        "The Saratov chondrite chondrules belong to type IIB "
        "(according to the classification accepted in meteoritics) "
        "and are an oxide material (wt %): SiO2 (54.44), TiO2 (0.13), "
        "Al2O3 (3.20), FeO (13.17), MgO (24.98), CaO (2.24), "
        "Na2O (1.44) and K2O (0.40)."
    )
    assert "residual melt" in role["locator"]["note"]
    printed = values["oxides_wt_pct"]
    result = _migrate_real_extract(
        tmp_path, "shornikov-2025-saratov-alkali-evaporation.yaml"
    )
    for local_id in _SHORNIKOV_PRESSURE_ROWS:
        observation = _observation(result, local_id)
        identity = observation.identity.composition
        point = (observation.point_conditions or {})["composition"]
        assert identity is not None and identity.is_value
        assert identity.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
        assert point.state.is_value
        assert point.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
        assert point.locator == observation.locator
        role_notices = [
            notice
            for notice in observation.notices
            if INITIAL_CHARGE_ONLY_PROXY_NOTICE in notice.reason
        ]
        assert len(role_notices) == 1
        assert role_notices[0].kind is NoticeKind.SOURCE_DISAGREEMENT
    experiment = next(
        item
        for item in result.experiments.values()
        if item.experiment_id.endswith(_SHORNIKOV_EXPERIMENT)
    )
    initial = experiment.sample.initial_composition
    assert initial is not None and initial.state.is_value
    assert initial.state.value.proxy_flag is None
    assert dict(initial.state.value.components) == dict(
        wt_pct_to_mole_fraction(
            {oxide: as_decimal(weight) for oxide, weight in printed.items()}
        ).components
    )


def test_plante_1979_one_k2si2o5_charge_not_eight_series_experiments() -> None:
    """Table 2 is one K2Si2O5 charge; series are analysis groups, not reloads.

    Paper p.271: crystalline K2Si2O5 starting material. p.270: composition
    from the known starting composition plus integrated ion current.
    Table 3 ranges chain 43.9–6.8 wt% K2O with no reload jump. p.272:
    'The data were broken up into eight series for analysis.'
    Fail-proof: the store currently files 383 observations on one
    experiment whose Sample is {}.
    """

    work_path = REPO_ROOT / "data" / "literature" / "works" / "10.6028_nbs.sp.561v1.yaml"
    store = _OBS_ROOTS[0] / "kems-042-plante-1979.yaml"
    assert work_path.is_file() and store.is_file()
    work_doc = yaml.safe_load(work_path.read_text(encoding="utf-8"))
    plante_experiments = [
        row
        for row in (work_doc.get("experiments") or [])
        if isinstance(row, dict)
        and str(row.get("experiment_id") or "").startswith("10.6028/nbs.sp.561v1::")
    ]
    assert [row.get("experiment_id") for row in plante_experiments] == [
        _PLANTE_EXPERIMENT_ID
    ], [row.get("experiment_id") for row in plante_experiments]
    experiment = plante_experiments[0]
    sample = experiment.get("sample") or {}
    printed = sample.get("printed_composition") or {}
    printed_state = printed.get("state") if isinstance(printed, dict) else None
    assert isinstance(printed_state, dict) and printed_state.get("tag") == "value", (
        f"sample keys: {sorted(sample)}"
    )
    wt = printed_state.get("value") or {}
    assert as_decimal(wt["K2O"]) == as_decimal(_PLANTE_CHARGE_WT["K2O"])
    assert as_decimal(wt["SiO2"]) == as_decimal(_PLANTE_CHARGE_WT["SiO2"])
    locator = printed.get("locator") or {}
    assert str(locator.get("table")) == "2"
    assert locator.get("published_page") == 276
    initial = sample.get("initial_composition") or {}
    initial_state = initial.get("state") if isinstance(initial, dict) else None
    assert isinstance(initial_state, dict) and initial_state.get("tag") == "value"
    initial_value = initial_state.get("value") or {}
    assert initial_value.get("amount_basis") == "mole_fraction"
    inference = initial.get("inference") or {}
    assert inference.get("relation") == "wt_pct_to_mole_fraction"
    converted = wt_pct_to_mole_fraction(
        {k: as_decimal(v) for k, v in _PLANTE_CHARGE_WT.items()}
    )
    got = {
        str(item[0]): as_decimal(item[1])
        for item in (initial_value.get("components") or ())
    }
    expected = dict(converted.components)
    for oxide, amount in expected.items():
        assert abs(got[oxide] - amount) < as_decimal("1e-12"), oxide
    assert sample.get("mass_kg") is None, (
        "paper does not state a loaded mass; absence must not become a measured zero"
    )
    form = sample.get("form") or {}
    form_state = form.get("state") if isinstance(form, dict) else None
    assert isinstance(form_state, dict) and form_state.get("value") == "crystalline K2Si2O5"
    obs_doc = yaml.safe_load(store.read_text(encoding="utf-8"))
    rows = [
        obs
        for obs in (obs_doc.get("observations") or [])
        if isinstance(obs, dict)
    ]
    assert len(rows) == 383
    assert {obs.get("experiment_id") for obs in rows} == {_PLANTE_EXPERIMENT_ID}
    first = next(
        obs
        for obs in rows
        if str(obs.get("observation_id") or "").endswith(
            "plante1979_table2_k2o_s1104_000_1302K"
        )
    )
    later = next(
        obs
        for obs in rows
        if str(obs.get("observation_id") or "").endswith(
            "plante1979_table2_k2o_s1104_027_1396K"
        )
    )
    assert _identity_composition_components(first)
    assert _identity_composition_components(later)
    assert _identity_composition_components(first) != _identity_composition_components(
        later
    )
@pytest.mark.parametrize(
    "components",
    [
        {"SiO2": "60", "MgO": "40"},
        [["SiO2", "60"], ["MgO", "40"]],
    ],
    ids=["mapping", "pairs"],
)
def test_mass_percent_parser_behavior_is_pinned(components) -> None:
    payload = {
        "amount_basis": "mass_percent",
        "components": components,
    }
    assert migrate_module._mass_percent_components(payload) == {
        "SiO2": Decimal("60"),
        "MgO": Decimal("40"),
    }
    assert migrate_module._mass_percent_components(
        {**payload, "components": [["SiO2", "60"], ["SiO2", "40"]]}
    ) is None
    assert migrate_module._mass_percent_components(
        {**payload, "components": [["Unsupported oxide", "60"]]}
    ) is None


def test_nonclosing_mass_percent_conversion_is_refused() -> None:
    payload = {
        "amount_basis": "mass_percent",
        "components": [["SiO2", "45"], ["MgO", "45"]],
    }
    with pytest.raises(
        ValueError,
        match="mass-percent composition is a partial analysis: kept sum=90 wt%",
    ):
        migrate_module._composition_from_plain(
            payload,
            declared_component_map=migrate_module._declared_printed_composition_map(
                payload
            ),
        )


def test_miki_explicit_mole_composition_is_not_lost_for_unknown_quantity() -> None:
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(
        REPO_ROOT
        / "data/literature/extracts/miki-1999-si-alloy-thermodynamics.yaml"
    )
    migrator.finalize()
    observation = next(
        item
        for item in migrator.result.observations.values()
        if item.observation_id.endswith(
            "::miki_1999_t1_sample_1_si_rich_composition"
        )
    )

    composition = observation.identity.composition
    assert observation.identity.quantity.is_unknown
    assert composition is not None and composition.is_value
    assert composition.value.amount_basis is AmountBasis.MOLE_FRACTION
    assert dict(composition.value.components) == {
        "Al": Decimal("0.00199"),
        "Pb": Decimal("0.0231"),
        "Si": Decimal("0.975"),
    }


def test_thomas_wood_row_composition_refusal_stays_on_point_condition() -> None:
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(
        REPO_ROOT
        / "data/literature/extracts/thomas-wood-2021-chlorine-silicate-melts.yaml"
    )
    migrator.finalize()
    observation = next(
        item
        for item in migrator.result.observations.values()
        if item.observation_id.startswith(
            "thomas-wood-2021-chlorine-silicate-melts::"
            "thomas_wood_2021_table2_experimental_rows::T=1673.15:row=agi/cl-007:"
        )
    )

    # Green does not use this row map for identity. The m1 closure refusal
    # stays with the point condition instead of replacing an absent identity.
    assert observation.identity.composition is None
    composition = observation.point_conditions["composition"]
    assert composition.state.is_unknown
    assert "missing major oxides: FeO" in composition.state.reason


def test_nasa_bulk_oxide_row_keeps_its_closure_refusal() -> None:
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(
        REPO_ROOT / "data/literature/extracts/nasa-tm-2024-simulant-guide.yaml"
    )
    migrator.finalize()
    observation = next(
        item
        for item in migrator.result.observations.values()
        if item.observation_id.endswith(
            "::nasa_tm_2024_table7_bulk_chemistry::rows:h=278c5b9d52be"
        )
    )

    # Green placed the accepted row map in point_conditions, not identity;
    # m1 keeps the closure refusal at that same target.
    assert observation.identity.composition is None
    composition = observation.point_conditions["composition"]
    assert composition.state.is_unknown
    assert "kept sum=92.7 wt% is below 95 wt%" in composition.state.reason


def test_richter_starting_bulk_map_is_identity_for_evaporation_rows() -> None:
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(
        REPO_ROOT / "data/literature/extracts/kems-010-richter-2007.yaml"
    )
    migrator.finalize()
    observation = next(
        item
        for item in migrator.result.observations.values()
        if item.observation_id.endswith("::richter_2007_mg_rate_series_geometry")
    )

    composition = observation.identity.composition
    assert composition is not None and composition.is_value
    assert composition.value == wt_pct_to_mole_fraction(
        {
            "MgO": Decimal("11.48"),
            "SiO2": Decimal("46.0"),
            "Al2O3": Decimal("19.39"),
            "CaO": Decimal("23.12"),
        }
    )


def test_hashimoto_starting_average_columns_do_not_fill_identity_composition() -> None:
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(
        REPO_ROOT / "data/literature/extracts/kems-015-hashimoto-1983.yaml"
    )
    migrator.finalize()
    observation = next(
        item
        for item in migrator.result.observations.values()
        if item.observation_id.endswith(
            "::hashimoto_1983_table1_starting_composition"
        )
    )

    # Green leaves identity composition absent. The accepted starting_Ave_ map
    # is source data, and this identity profile does not require composition.
    assert observation.identity.composition is None


def test_lu_starting_trace_ppm_values_do_not_count_as_mass_percent_components() -> None:
    migrator = Migrator(root=REPO_ROOT, index={}, aliases={})
    migrator._migrate_extract(
        REPO_ROOT / "data/literature/extracts/lu-2024-mgsio3-levitation.yaml"
    )
    migrator.finalize()
    rows = [
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.startswith(
            "lu-2024-mgsio3-levitation::lu_2024_table1_residue_composition::"
            "T=2623:row=m01:"
        )
    ]

    assert rows
    expected = wt_pct_to_mole_fraction(
        {
            "SiO2": Decimal("63.26"),
            "MgO": Decimal("35.19"),
            "CaO": Decimal("1.27"),
        }
    )
    for observation in rows:
        starting = observation.point_conditions["starting_composition"]
        assert starting.state.value["Nb_ppm"] == "84"
        assert starting.state.value["Ta_ppm"] == "204"
        assert observation.identity.composition is not None
        assert observation.identity.composition.is_value
        assert observation.identity.composition.value == expected


# Restored from green ce375cb5b: these pins still hold under the b-704 closure rule.
def test_flemetakis_starting_glass_becomes_initial_charge_proxy(tmp_path) -> None:
    source = "ta-flemetakis-2024.yaml"
    source_path = REPO_ROOT / "data/literature/extracts" / source
    document = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    source_row = next(
        row
        for species in document["species"].values()
        for row in species["observations"]
        if row["observation_id"] == "flemetakis_2024_starting_glass_composition"
    )
    assert source_row["values"]["composition_role"] == {
        "value": INITIAL_CHARGE_ONLY_PROXY_FLAG,
        "locator": source_row["locator"],
        "quote": source_row["quote"],
    }

    result = _migrate_real_extract(tmp_path, source)
    observation = next(
        row
        for row in result.observations.values()
        if row.observation_id.endswith(
            "flemetakis_2024_starting_glass_composition"
        )
    )
    point_composition = (observation.point_conditions or {}).get("composition")
    assert isinstance(point_composition, Located)
    assert point_composition.state.is_value
    assert isinstance(point_composition.state.value, Composition)
    assert point_composition.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG

    initial = result.experiments[observation.experiment_id].sample.initial_composition
    assert initial is not None and initial.state.is_value
    assert initial.locator is not None
    assert initial.locator.section == "2.1 Starting material"
    assert isinstance(initial.state.value, Composition)
    assert initial.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
    assert not migrate_module._initial_compositions_conflict(
        initial, point_composition
    )


def test_hastie_typed_initial_charge_reaches_experiment_sample() -> None:
    path = REPO_ROOT / "data/literature/extracts/kems-020-hastie-1981-nbsir.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    observation = next(
        item
        for item in document["species"]["K2O"]["observations"]
        if item["observation_id"] == "hastie_1981_fig11_k1_slag_k2o_gamma_digitized"
    )
    assert observation["values"]["composition_role"]["value"] == "initial_charge_only"
    selected = sample_from_equipment(
        None,
        values=observation["values"],
        locator=migrate_module.locator_from_mapping(observation["locator"]),
    )
    assert selected.initial_composition is not None

    migrator = migrate_one_extract(REPO_ROOT, path)
    migrator.finalize()
    experiment = migrator.result.experiments[
        "10.6028/nbs.ir.81-2279::experiment::hastie-1981-k1-kms"
    ]

    actual = experiment.sample.initial_composition
    assert actual is not None and actual.state.is_value
    assert dict(actual.state.value.components) == dict(
        selected.initial_composition.state.value.components
    )


def test_ambiguous_mass_percent_initial_preserves_print_and_withholds_canonical() -> None:
    raw = {
        "initial_composition": {
            "locator": {"table": "2", "page": 14},
            "state": {
                "tag": "value",
                "value": {
                    "basis": "printed_oxides",
                    "amount_basis": "mass_percent",
                    "components": [["SiO2", "60"], ["Cl", "40"]],
                },
            },
        }
    }

    sample = _sample_from_plain(raw)

    assert sample.printed_composition is not None
    assert sample.printed_composition.state.value == raw["initial_composition"]["state"]["value"]
    assert sample.initial_composition is not None
    assert sample.initial_composition.state.is_unknown


def test_iwahashi_table1_compositions_use_the_printed_mass_percent_basis(
    monkeypatch,
) -> None:
    extract_path = (
        REPO_ROOT
        / "data/literature/extracts/iwahashi-2021-cr-oxide-solid-activities.yaml"
    )
    document = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    conditions = [
        row["point_conditions"]["composition"]
        for species in document["species"].values()
        for row in species.get("context", [])
        if str(row.get("observation_id", "")).startswith(
            "iwahashi_2021_cr_oxide_solid_activities_table1_row_"
        )
    ]
    assert len(conditions) == 3

    def assert_mass_percent_converted() -> None:
        for condition in conditions:
            printed = condition["state"]["value"]
            assert printed["amount_basis"] == AmountBasis.MASS_PERCENT.value
            source_map = migrate_module._printed_composition_source_map(condition)
            assert source_map is not None
            expected = wt_pct_to_mole_fraction(source_map)
            actual = migrate_module._composition_located_from_plain(condition)
            assert actual.state.is_value
            assert isinstance(actual.state.value, Composition)
            assert actual.state.value.amount_basis is expected.amount_basis
            assert dict(actual.state.value.components) == dict(expected.components)

    assert_mass_percent_converted()

    original = migrate_module._composition_from_plain

    def legacy_unknown_basis(payload, **kwargs):
        if (
            isinstance(payload, dict)
            and payload.get("amount_basis") == AmountBasis.MASS_PERCENT.value
        ):
            payload = {**payload, "amount_basis": "wt_percent"}
        return original(payload, **kwargs)

    with monkeypatch.context() as mutation:
        mutation.setattr(
            migrate_module, "_composition_from_plain", legacy_unknown_basis
        )
        with pytest.raises(AssertionError):
            assert_mass_percent_converted()


def test_mol_inventory_component_mapping_matches_pairs_and_rejects_legacy_unpack(
    monkeypatch,
) -> None:
    components = {"NaBO2": "28.6", "B2O3": "57.1", "BaB2O4": "14.3"}
    payload = {
        "basis": "printed mole-percent composition, retained as relative molar inventory",
        "amount_basis": AmountBasis.MOL_INVENTORY.value,
        "components": components,
    }
    pairs_payload = {
        **payload,
        "components": list(components.items()),
    }

    def assert_mapping_matches_pairs() -> None:
        mapped = migrate_module._composition_from_plain(payload)
        paired = migrate_module._composition_from_plain(pairs_payload)
        assert mapped == paired
        assert mapped.amount_basis is AmountBasis.MOL_INVENTORY

    assert_mapping_matches_pairs()

    original = migrate_module._composition_from_plain

    def legacy_pair_only(raw_payload, **kwargs):
        raw_components = raw_payload.get("components")
        if isinstance(raw_components, dict):
            raw_payload = {**raw_payload, "components": tuple(raw_components)}
        return original(raw_payload, **kwargs)

    with monkeypatch.context() as mutation:
        mutation.setattr(migrate_module, "_composition_from_plain", legacy_pair_only)
        with pytest.raises(ValueError):
            assert_mapping_matches_pairs()


def test_lopatin_initial_compositions_are_flagged_for_all_186_points(
    tmp_path, monkeypatch
) -> None:
    source = "lopatin-2023-na-barium-borate-kems.yaml"

    def assert_proxy_points(result) -> None:
        compositions = [
            observation.point_conditions["composition"]
            for observation in result.observations.values()
            if observation.source_id == "lopatin-2023-na-barium-borate-kems"
            and observation.point_conditions is not None
            and "composition" in observation.point_conditions
        ]
        assert len(compositions) == 186
        assert all(composition.state.is_value for composition in compositions)
        assert all(
            composition.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
            for composition in compositions
        )

    result = _migrate_real_extract(tmp_path / "current", source)
    assert_proxy_points(result)

    original = migrate_module._initial_charge_only_composition_proxy

    def legacy_ignored_role(*args, **kwargs):
        kwargs["role"] = None
        return original(*args, **kwargs)

    with monkeypatch.context() as mutation:
        mutation.setattr(
            migrate_module,
            "_initial_charge_only_composition_proxy",
            legacy_ignored_role,
        )
        result = _migrate_real_extract(tmp_path / "legacy-role", source)
        with pytest.raises(AssertionError):
            assert_proxy_points(result)
