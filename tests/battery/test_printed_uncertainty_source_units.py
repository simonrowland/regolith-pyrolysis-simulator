from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
import re
from types import SimpleNamespace

import pytest

from simulator.battery.enums import MetricOperation, Quantity, UncertaintyKind
from simulator.battery import score as score_module
from simulator.battery.score import (
    QUANTITY_UNITS,
    _convert_uncertainty_width,
    _metric_uncertainty_width,
)
from simulator.battery.identity import Identity
from simulator.battery.records import Derivation, Located, State, Uncertainty


def _stored_row(source_id: str, id_part: str):
    return next(
        observation
        for observation in _stored_rows(source_id)
        if id_part in observation.observation_id
    )


def _stored_rows(source_id: str):
    from simulator.battery.migrate import REPO_ROOT, load_migrated_store

    _works, _experiments, observations = load_migrated_store(
        REPO_ROOT,
        sources=(source_id,),
    )
    return tuple(observations.values())


def _extract_rows(source_id: str):
    from simulator.battery.migrate import Migrator, REPO_ROOT

    extract = REPO_ROOT / "data" / "literature" / "extracts" / f"{source_id}.yaml"
    migrator = Migrator(root=REPO_ROOT)
    migrator._migrate_extract(extract)
    migrator.finalize()
    return tuple(
        observation
        for observation in migrator.result.observations.values()
        if observation.source_id == source_id
    )


def test_nonconversion_derivations_never_supply_stored_width_units() -> None:
    # Keep this invariant on real rows with different non-conversion output
    # labels; scanning the entire migrated store made this guard exceed its
    # 300-second receipt budget.
    sample_source_ids = (
        "yu-2003-k-na-evaporation-chondrule-melts",
        "day-2020-trinitite-volatility",
        "smythe-2013-cerium-thesis",
        "shilov-2026-sro-la2o3-kems",
        "berry-oneill-2004-chromium-xanes",
    )
    observations = tuple(
        observation
        for source_id in sample_source_ids
        for observation in _stored_rows(source_id)
    )
    checked = 0
    for observation in observations:
        uncertainty = observation.uncertainty
        derivation = observation.derivation
        quantity_state = observation.identity.quantity
        if (
            uncertainty is None
            or uncertainty.kind is not UncertaintyKind.PRINTED
            or derivation is None
            or not derivation.output_unit
            or not quantity_state.is_value
        ):
            continue
        quantity = quantity_state.value
        conversion, claims_conversion = score_module._point_conversion_metadata(
            derivation,
            expected_unit=(
                QUANTITY_UNITS[quantity]
                if quantity in score_module._CONVERTED_PRINTED_UNIT_QUANTITIES
                else None
            ),
        )
        if conversion is not None or claims_conversion:
            continue
        exact_fields = [
            name.removeprefix("original_")
            for name, _value in derivation.parameters
            if name.startswith("original_")
        ]
        subtype = observation.identity.subtype
        if subtype is not None and subtype.is_value and subtype.value:
            exact_fields.append(str(subtype.value))
        exact_fields.append(quantity.value)
        source_value, _shape, mapped_unit = score_module._printed_uncertainty_source(
            uncertainty,
            quantity=quantity,
            exact_fields=exact_fields,
        )
        if source_value is None:
            continue
        raw_text = score_module._uncertainty_original(uncertainty)
        unit_with_derivation = score_module._uncertainty_unit(
            quantity,
            uncertainty,
            observation,
            mapped_unit,
            source_value,
            raw_text,
        )
        unit_without_derivation = score_module._uncertainty_unit(
            quantity,
            uncertainty,
            replace(observation, derivation=None),
            mapped_unit,
            source_value,
            raw_text,
        )
        assert unit_with_derivation == unit_without_derivation, (
            observation.source_id,
            observation.observation_id,
        )
        checked += 1
    assert checked > 0


def _band(observation, quantity: Quantity = Quantity.P_PARTIAL):
    assert observation.value.point is not None
    return score_module._printed_uncertainty_band(
        quantity,
        observation.uncertainty,
        observation.value.point,
        source_observation=observation,
    )


def _band_measure(observation):
    band = _band(observation).band
    assert band is not None
    return band.value, band.unit, band.band_basis


def test_unconverted_point_uses_stored_dimensionless_unit_for_absolute_width(
    monkeypatch,
) -> None:
    oneill = _stored_row(
        "oneill-2002-feo-activity-coefficients-cmas",
        "oneill_2002_table7_feo::T=1673.15:row=ad-eutectic",
    )
    mysen = _stored_row(
        "mysen-1985-cmas-redox",
        "mysen_1985_table1_mossbauer_fe3_sumfe::points:h=5ba22cedfc27",
    )
    berry = _stored_row(
        "berry-2018-morb-iron-redox",
        "berry_2018_natural_glass_jdf_d2_fe3_sumfe::points:row=jdf-d2",
    )
    for observation, quantity in (
        (oneill, Quantity.ACTIVITY_COEFFICIENT),
        (mysen, Quantity.VALENCE_RATIO),
        (berry, Quantity.VALENCE_RATIO),
    ):
        result = _band(observation, quantity)
        assert result.refusal is None
        assert result.band is not None
        assert result.band.unit == QUANTITY_UNITS[quantity] == "dimensionless"
        assert observation.uncertainty is not None
        explicit = replace(
            observation,
            uncertainty=replace(
                observation.uncertainty,
                basis=QUANTITY_UNITS[quantity],
            ),
        )
        assert result.band == _band(explicit, quantity).band

    with monkeypatch.context() as patch:
        patch.setattr(score_module, "_uncertainty_unit", lambda *_args: None)
        mutated = _band(mysen, Quantity.VALENCE_RATIO)
        assert mutated.band is None
        assert mutated.refusal is not None
        assert mutated.refusal["reason"] == "printed_uncertainty_source_unit_missing"


@pytest.mark.parametrize(
    ("quantity", "located_unit", "expected_unit"),
    (
        (
            Quantity.VALENCE_RATIO,
            "fraction of total Fe (Fe3+/SumFe)",
            "dimensionless",
        ),
        (Quantity.ACTIVITY, "dimensionless activity as printed", "dimensionless"),
        (Quantity.ISOTOPE_DELTA, "per mil relative to IRMM-014", "per_mil"),
    ),
)
def test_unconverted_located_point_unit_maps_to_its_quantity_dimension(
    quantity, located_unit, expected_unit
) -> None:
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        value=Decimal("0.04"),
        basis="absolute",
        verbatim={"sigma": "0.04"},
    )
    observation = SimpleNamespace(
        locator=SimpleNamespace(note=f"printed_units={located_unit}"),
        derivation=None,
    )

    unit = score_module._uncertainty_unit(
        quantity,
        uncertainty,
        observation,
        None,
        Decimal("0.04"),
        "0.04",
    )

    assert unit == expected_unit
    converted, converted_unit = _convert_uncertainty_width(
        quantity, Decimal("0.04"), unit, source_observation=observation
    )
    assert converted == Decimal("0.04")
    assert converted_unit == expected_unit


@pytest.mark.parametrize(
    ("quantity", "note", "subtype", "expected_source_unit", "expected_band_unit"),
    (
        (
            Quantity.VALENCE_RATIO,
            "printed_units=average_oxidation_state as printed",
            None,
            "dimensionless",
            "dimensionless",
        ),
        (
            Quantity.ACTIVITY,
            "printed_units=dimensionless activity",
            None,
            "dimensionless",
            "dimensionless",
        ),
        (
            Quantity.TRANSITION_TEMPERATURE,
            "column_header=CaO $T_m, K$",
            None,
            "K",
            "K",
        ),
        (
            Quantity.ISOTOPE_DELTA,
            "printed_units=diameter mm; time s; temperature C; Zn ppm; delta66Zn per mil",
            None,
            "per_mil",
            "per_mil",
        ),
        (
            Quantity.ENTHALPY_OF_FUSION,
            "printed_units=kJ/mol",
            None,
            "kJ/mol",
            "kJ_per_declared_mol_basis",
        ),
        (
            Quantity.ENTROPY_OF_FUSION,
            "printed_units=J/mol K",
            None,
            "J/mol K",
            "J_per_declared_mol_basis_per_K",
        ),
        (
            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            "printed_units=wt%",
            "wt% oxide",
            "wt%",
            "mass_percent",
        ),
        (
            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            "printed_units=ppm",
            "ppm element",
            "ppm",
            "ppm",
        ),
        (
            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            "printed_units=mole fraction",
            "mole_fraction",
            "mole fraction",
            "mole_fraction",
        ),
    ),
)
def test_located_same_dimension_units_resolve_without_point_conversion(
    quantity,
    note,
    subtype,
    expected_source_unit,
    expected_band_unit,
) -> None:
    identity = (
        None
        if subtype is None
        else Identity(
            quantity=quantity,
            species=None,
            subtype=State.of(subtype),
        )
    )
    observation = SimpleNamespace(
        locator=SimpleNamespace(note=note),
        derivation=None,
        identity=identity,
    )
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        value=Decimal("0.04"),
        basis="absolute",
        verbatim={"sigma": "0.04"},
    )

    source_unit = score_module._uncertainty_unit(
        quantity,
        uncertainty,
        observation,
        None,
        Decimal("0.04"),
        "0.04",
    )

    assert source_unit == expected_source_unit
    converted, converted_unit = _convert_uncertainty_width(
        quantity,
        Decimal("0.04"),
        source_unit,
        source_observation=observation,
    )
    assert converted == Decimal("0.04")
    assert converted_unit == expected_band_unit


def test_incompatible_located_unit_does_not_supply_width_unit() -> None:
    observation = SimpleNamespace(
        locator=SimpleNamespace(note="printed_units=diameter mm"),
        derivation=None,
    )
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        value=Decimal("0.04"),
        basis="absolute",
        verbatim={"sigma": "0.04"},
    )

    assert score_module._uncertainty_unit(
        Quantity.ISOTOPE_DELTA,
        uncertainty,
        observation,
        None,
        Decimal("0.04"),
        "0.04",
    ) is None


def test_relative_percent_basis_stays_relative_for_dimensionless_widths() -> None:
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        value=Decimal("3"),
        basis="relative_percent",
        verbatim={"sigma": "3"},
    )
    unit = score_module._uncertainty_unit(
        Quantity.ACTIVITY,
        uncertainty,
        None,
        None,
        Decimal("3"),
        "3",
    )

    assert unit == "%"
    width, width_unit = _convert_uncertainty_width(
        Quantity.ACTIVITY, Decimal("3"), unit
    )
    assert (width, width_unit) == (Decimal("0.03"), "fraction")
    assert _metric_uncertainty_width(
        MetricOperation.RELATIVE,
        Quantity.ACTIVITY,
        Decimal("2"),
        width,
        width_unit,
    ) == Decimal("0.03")


def test_point_conversion_trail_supplies_width_without_a_locator() -> None:
    observation = _stored_row(
        "shornikov-2005-potassium-germanate",
        "ge_2005_t1_geo_01",
    )
    assert observation.derivation is not None
    assert observation.derivation.output_unit == "Pa"
    without_locator = replace(observation, locator=None)
    explicit_atm = replace(
        without_locator,
        uncertainty=replace(without_locator.uncertainty, basis="atm"),
    )

    result = _band(without_locator)

    assert result.refusal is None
    assert result.band is not None
    assert result.band == _band(explicit_atm).band


def test_mutation_using_output_unit_instead_of_conversion_trail_is_caught(monkeypatch) -> None:
    observation = replace(
        _stored_row(
            "shornikov-1994-mullite-kems",
            "shornikov_1994_sio_partial_pressure_1933k",
        ),
        locator=None,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.0000015"},
        ),
    )
    assert observation.derivation is not None
    conversion, claims_conversion = score_module._point_conversion_metadata(
        observation.derivation
    )
    assert conversion == score_module._CONVERSION_META["atm_to_Pa"]
    assert claims_conversion
    assert observation.derivation.output_unit == "Pa"
    assert conversion[3] == "atm"
    expected = _band(observation).band
    assert expected is not None

    with monkeypatch.context() as patch:
        patch.setattr(
            score_module,
            "_uncertainty_unit",
            lambda _quantity, _uncertainty, row, *_args: row.derivation.output_unit,
        )
        with pytest.raises(AssertionError):
            result = _band(observation)
            assert result.band == expected


@pytest.mark.parametrize(
    (
        "source_id",
        "id_part",
        "quantity",
        "output_unit",
        "expected_band",
        "expected_band_unit",
        "expected_refusal",
    ),
    (
        # The printed isotope-delta labels are "per mil" and "permil"; the
        # unitless absolute widths inherit the point's stored per_mil scale.
        (
            "yu-2003-k-na-evaporation-chondrule-melts",
            "yu_2003_table2_isotope_delta_41k::T=1723.15:h=03a8336d6241",
            Quantity.ISOTOPE_DELTA,
            "per mil",
            None,
            None,
            None,
        ),
        (
            "day-2020-trinitite-volatility",
            "day_2020_table_s1_cu_aq_isotope_delta::T=1593:h=514a8f9b6e1e",
            Quantity.ISOTOPE_DELTA,
            "permil",
            None,
            None,
            None,
        ),
        (
            "zaitsev-2000-sodium-silicate-thermodynamics",
            "zaitsev_2000_table6_reference_34_partial_molar_enthalpy::T=1473:row=0.45:h=21bb18fe2871",
            Quantity.PARTIAL_MOLAR_ENTHALPY,
            "kJ/mol",
            # Zaitsev 2000 Table 6 (published p. 537) prints the width.
            # The paper gives 95% confidence intervals for Table 1 only
            # (p. 532). This sigma's coverage is not stated, so d-460 keeps
            # the printed width and flags it. The 95% multiply does not apply.
            Decimal("5.8"),
            "kJ_per_declared_mol_basis",
            None,
        ),
        (
            "smythe-2013-cerium-thesis",
            "smythe_2013_table23_xanes_fraction::T=1373.15:row=ds08-c1-20:h=6fd58f9e7771",
            Quantity.VALENCE_RATIO,
            "as_published",
            None,
            None,
            None,
        ),
        (
            "shilov-2026-sro-la2o3-kems",
            "shilov_2026_table2_sro_sample1::T=1740:row=1:h=fbfb82d55b09",
            Quantity.ACTIVITY,
            "dimensionless activity as printed",
            None,
            None,
            None,
        ),
        (
            "berry-oneill-2004-chromium-xanes",
            "berry_2004_table3_ad_en_r01::T=1673.15:h=e8911c511b79",
            Quantity.VALENCE_RATIO,
            # The row label says "Cr2+/SumCr fraction as printed"; the ratio
            # and its absolute width both use the stored dimensionless scale.
            "Cr2+/SumCr fraction as printed",
            None,
            None,
            None,
        ),
        (
            "kems-007-costa-2015",
            "costa_2015_fe_time_equilibrium_ir_1851::T=1851:h=11937c8301b1",
            Quantity.ION_INTENSITY,
            "ion counts as plotted",
            None,
            None,
            "printed_uncertainty_source_unit_missing",
        ),
    ),
)
def test_reviewed_stored_output_units_do_not_supply_width_units(
    source_id,
    id_part,
    quantity,
    output_unit,
    expected_band,
    expected_band_unit,
    expected_refusal,
) -> None:
    observation = _stored_row(source_id, id_part)
    assert observation.derivation is not None
    assert observation.derivation.output_unit == output_unit

    result = _band(observation, quantity)
    if expected_refusal is not None:
        assert result.band is None
        assert result.refusal is not None
        assert result.refusal["reason"] == expected_refusal
        return

    if expected_band is None:
        assert result.refusal is None
        assert result.band is not None
        expected_unit = QUANTITY_UNITS[quantity]
        assert result.band.unit == expected_unit
        assert observation.uncertainty is not None
        verbatim = observation.uncertainty.verbatim
        explicit_verbatim = (
            dict(verbatim)
            if isinstance(verbatim, Mapping)
            else {"value": str(verbatim)}
        )
        explicit_verbatim["unit"] = expected_unit
        explicit = replace(
            observation,
            uncertainty=replace(
                observation.uncertainty,
                verbatim=explicit_verbatim,
            ),
        )
        assert result.band == _band(explicit, quantity).band
        return

    assert result.refusal is None
    assert result.band is not None
    assert result.band.value == expected_band
    assert result.band.unit == expected_band_unit
    if "zaitsev_2000_table6_reference_34" in id_part:
        assert result.band.rule.startswith("printed_unstated:")
        assert result.notice is not None
        assert result.notice.reason == "confidence_level_not_stated"


def test_composition_nonconversion_output_units_are_not_width_evidence() -> None:
    # A non-conversion derivation's output label does not describe the width.
    cases = (
        (Quantity.RESIDUE_COMPONENT_COMPOSITION, "wt%"),
        (Quantity.RESIDUE_COMPONENT_COMPOSITION, "ppm"),
        (Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "wt.% as printed"),
        (Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "wt% as printed"),
    )
    for quantity, output_unit in cases:
        observation = SimpleNamespace(
            locator=None,
            derivation=SimpleNamespace(output_unit=output_unit),
        )
        source_unit = score_module._uncertainty_unit(
            quantity,
            Uncertainty(kind=UncertaintyKind.PRINTED, verbatim={}),
            observation,
            None,
            Decimal("0.17"),
            "0.17",
        )
        assert source_unit is None


def test_parent_pointer_sigma_uses_the_composition_points_stored_unit() -> None:
    rows = _stored_rows("su-zhang-2023-lunar-orange-glass-na-k-cu-degassing")
    sigma_rows = tuple(
        observation
        for observation in rows
        if observation.uncertainty is not None
        and isinstance(observation.uncertainty.verbatim, Mapping)
        and observation.uncertainty.verbatim.get("parent")
        and observation.uncertainty.verbatim.get("sigma") is not None
    )
    assert sigma_rows

    subtypes = set()
    for observation in sigma_rows:
        assert observation.identity.subtype is not None
        assert observation.identity.subtype.is_value
        stored_unit = str(observation.identity.subtype.value)
        subtypes.add(stored_unit)
        result = _band(observation, Quantity.RESIDUE_COMPONENT_COMPOSITION)
        assert result.refusal is None
        assert result.band is not None
        explicit = replace(
            observation,
            uncertainty=replace(
                observation.uncertainty,
                verbatim={
                    **observation.uncertainty.verbatim,
                    "unit": stored_unit,
                },
            ),
        )
        assert result.band == _band(
            explicit, Quantity.RESIDUE_COMPONENT_COMPOSITION
        ).band
    # Table S2 row GB-G1 prints Al2O3 5.79 ± 0.05 wt%, whose point subtype is
    # oxide_wt_percent. Table S4's Cu profile instead uses element_ppm_by_mass.
    assert {"oxide_wt_percent", "element_ppm_by_mass"} <= subtypes


def test_conversion_parameter_is_part_of_the_point_conversion_trail() -> None:
    from simulator.battery.migrate import (
        _merge_source_conversion_derivation,
        conversion_derivation,
    )

    conversion = conversion_derivation("J_to_kJ_exact", None, None)
    assert conversion is not None
    derivation = _merge_source_conversion_derivation(
        Derivation(
            relation="author-reduced thermochemical point",
            inputs=("pdf:source",),
            parameters=(),
            output_unit="kJ_per_declared_mol_basis",
        ),
        conversion,
        "pdf:source",
    )
    assert derivation is not None

    actual, claims_conversion = score_module._point_conversion_metadata(
        derivation
    )

    assert actual == score_module._CONVERSION_META["J_to_kJ_exact"]
    assert claims_conversion


def test_narrative_converted_text_is_not_a_point_conversion_trail() -> None:
    derivation = Derivation(
        relation=(
            "Authors converted the Table S5 isotope signal to a concentration profile"
        ),
        inputs=("pdf:source",),
        parameters=(),
        output_unit="ppm",
    )

    assert score_module._point_conversion_metadata(derivation) == (None, False)


def test_unconverted_mapping_unit_keeps_green_insertion_order() -> None:
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        value=Decimal("0.1"),
        basis="absolute",
        verbatim={"basis_unit": "fraction", "unit": "wt%"},
    )

    source_value, shape, mapped_unit = score_module._printed_uncertainty_source(
        uncertainty, quantity=Quantity.VALENCE_RATIO
    )

    assert (source_value, shape, mapped_unit) == (
        Decimal("0.1"),
        "scalar",
        "fraction",
    )


@pytest.mark.parametrize(
    ("source_id", "id_part", "quantity", "expected_band", "expected_unit"),
    (
        (
            "hemingway-haas-robinson-1982-usgs-b1544",
            "usgs-b1544-corundum:delta_fH:from_the_elements:T=1800:col=formation_enthalpy:name=corundum",
            Quantity.DELTA_FH,
            Decimal("1.000"),
            "kJ_per_declared_mol_basis",
        ),
        (
            "shtenberg-2020-alkaline-oxide-thermodynamic-regression",
            "shtenberg20_table1_K2B4O7_reference_cp::T=298.15:row=k2b4o7",
            Quantity.CP,
            Decimal("3.3319387737180918"),
            "J_per_declared_mol_basis_per_K",
        ),
        (
            "shults-1994-mullite-evaporation",
            "shults_1994_t2_moo2_partial_pressure_2033k",
            Quantity.P_PARTIAL,
            Decimal("0.04536783501493999125912723287"),
            "dimensionless",
        ),
        (
            "robie-hemingway-fisher-1978-usgs-b1452",
            "robie-hemingway-fisher-1978-usgs-b1452-0003:S:shared:T=298.15:col=entropy_s298:name=$ca^{**}$-aqueous-ion-std.-state,-m-=-1",
            Quantity.S,
            Decimal("2.00"),
            "J_per_declared_mol_basis_per_K",
        ),
    ),
)
def test_green_scored_converted_width_rows_keep_their_band(
    source_id, id_part, quantity, expected_band, expected_unit
) -> None:
    observation = _stored_row(source_id, id_part)

    result = _band(observation, quantity)

    assert result.refusal is None
    assert result.band is not None
    assert result.band.value == expected_band
    assert result.band.unit == expected_unit


def test_shults_converted_pressure_widths_migrate_and_score_with_pa_units() -> None:
    observations = _extract_rows("shults-1994-mullite-evaporation")
    converted_width_rows = []
    for observation in observations:
        uncertainty = observation.uncertainty
        derivation = observation.derivation
        quantity_state = observation.identity.quantity
        if (
            uncertainty is None
            or uncertainty.kind is not UncertaintyKind.PRINTED
            or derivation is None
            or not quantity_state.is_value
            or quantity_state.value is not Quantity.P_PARTIAL
        ):
            continue
        conversion, _claims_conversion = score_module._point_conversion_metadata(
            derivation,
            expected_unit=QUANTITY_UNITS[Quantity.P_PARTIAL],
        )
        if conversion is not None:
            converted_width_rows.append(observation)

    assert len(converted_width_rows) == 37
    for observation in converted_width_rows:
        result = _band(observation, Quantity.P_PARTIAL)
        assert result.refusal is None, observation.observation_id
        assert result.band is not None, observation.observation_id
        assert result.band.unit == "dimensionless"


def test_converted_uncertainty_basis_units_do_not_conflict_with_point_input() -> None:
    from simulator.battery.migrate import (
        EXTRACTS_V2_DIR,
        Migrator,
        REPO_ROOT,
        iter_observation_store_paths,
        load_yaml,
        observation_from_plain,
    )

    basis_claim = re.compile(
        r"\bconverted\b|\buncertaint(?:y|ies)\b.*?\bin\s+[^\s,;.)]+",
        re.IGNORECASE,
    )
    basis_unit = re.compile(
        r"\buncertainty\b.*?\bin\s+([^\s,;.)]+)",
        re.IGNORECASE,
    )
    offenders = []

    def may_contain_basis_claim(path) -> bool:
        text = path.read_text(encoding="utf-8").casefold()
        return "converted" in text or (
            "uncertainty" in text and re.search(r"\bin\b", text) is not None
        )

    def inspect_observation(observation, raw_uncertainty) -> None:
        uncertainty = observation.uncertainty
        quantity_state = observation.identity.quantity
        if (
            uncertainty is None
            or uncertainty.kind is not UncertaintyKind.PRINTED
            or observation.derivation is None
            or not quantity_state.is_value
            or quantity_state.value
            not in score_module._CONVERTED_PRINTED_UNIT_QUANTITIES
        ):
            return
        quantity = quantity_state.value
        conversion, _claims_conversion = score_module._point_conversion_metadata(
            observation.derivation,
            expected_unit=QUANTITY_UNITS[quantity],
        )
        if conversion is None:
            return

        raw_mappings = []
        for raw in (raw_uncertainty, uncertainty.verbatim):
            if isinstance(raw, Mapping):
                raw_mappings.append(raw)
                nested = raw.get("verbatim")
                if isinstance(nested, Mapping):
                    raw_mappings.append(nested)
        basis_texts = []
        if isinstance(uncertainty.basis, str):
            basis_texts.append(uncertainty.basis)
        for raw in raw_mappings:
            basis = next(
                (
                    value
                    for key, value in raw.items()
                    if str(key).casefold() == "basis"
                    and isinstance(value, str)
                ),
                None,
            )
            if basis is not None:
                basis_texts.append(basis)
        if not any(basis_claim.search(text) for text in basis_texts):
            return

        has_explicit_unit = any(
            str(key).casefold() in {"unit", "units", "basis_unit"}
            and isinstance(value, str)
            and value.strip()
            for raw in raw_mappings
            for key, value in raw.items()
        )
        if has_explicit_unit:
            return
        basis = next((text for text in basis_texts if basis_claim.search(text)), "")
        unit_match = basis_unit.search(basis)
        if unit_match is None:
            return
        width_unit = score_module._explicit_uncertainty_unit(unit_match.group(1))
        if width_unit is None:
            return
        point_input_unit = conversion[3]
        width_as_canonical, width_canonical_unit = (
            score_module._convert_uncertainty_width(
                quantity,
                Decimal(1),
                width_unit,
                source_observation=observation,
            )
        )
        input_as_canonical, input_canonical_unit = (
            score_module._convert_uncertainty_width(
                quantity,
                Decimal(1),
                point_input_unit,
                source_observation=observation,
            )
        )
        same_unit = (
            width_as_canonical is not None
            and input_as_canonical is not None
            and width_canonical_unit == input_canonical_unit
            and width_as_canonical == input_as_canonical
        )
        if same_unit:
            return
        offenders.append(
            f"{observation.source_id or '<unknown>'}::{observation.observation_id} "
            f"U={width_unit!r} V={point_input_unit!r} basis={basis!r}"
        )

    migrator = Migrator(root=REPO_ROOT)
    legacy_extracts = REPO_ROOT / "data" / "literature" / "extracts"
    for extract_path in sorted(legacy_extracts.glob("*.yaml")):
        if may_contain_basis_claim(extract_path):
            migrator._migrate_extract(extract_path)
    migrator.finalize()
    for observation in migrator.result.observations.values():
        inspect_observation(observation, observation.uncertainty.verbatim)

    for extract_path in iter_observation_store_paths(EXTRACTS_V2_DIR):
        if not may_contain_basis_claim(extract_path):
            continue
        document = load_yaml(extract_path)
        if not isinstance(document, Mapping):
            continue
        for raw_observation in document.get("observations") or ():
            if not isinstance(raw_observation, Mapping):
                continue
            observation = observation_from_plain(raw_observation)
            inspect_observation(observation, raw_observation.get("uncertainty"))

    assert offenders == [], "converted uncertainty units are missing:\n" + "\n".join(
        offenders
    )


@pytest.mark.parametrize(
    ("id_part", "quantity", "verbatim", "expected_band", "expected_unit"),
    (
        (
            "reference-p011-05:S",
            Quantity.S,
            "5.0",
            Decimal("5"),
            "J_per_declared_mol_basis_per_K",
        ),
        (
            "reference-p023-02:delta_fG",
            Quantity.DELTA_FG,
            "0.2",
            Decimal("0.2"),
            "kJ_per_declared_mol_basis",
        ),
    ),
)
def test_robie_reference_table_column_units_pin_printed_widths(
    id_part, quantity, verbatim, expected_band, expected_unit
) -> None:
    observation = _stored_row(
        "robie-hemingway-1995-usgs-b2131", id_part
    )
    assert observation.uncertainty is not None
    assert observation.uncertainty.verbatim == verbatim

    result = _band(observation, quantity)

    assert result.refusal is None
    assert result.band is not None
    assert result.band.value == expected_band
    assert result.band.unit == expected_unit


@pytest.mark.parametrize(
    ("extract_name", "typed_count", "legacy_band_count"),
    (
        (
            "shornikov-2000-titania-melts.yaml",
            130,
            108,
        ),
        (
            "yakovlev-2017-cai-acidity.yaml",
            85,
            76,
        ),
        (
            "shornikov-2019-perovskite-evaporation-thermodynamics.yaml",
            209,
            55,
        ),
    ),
)
def test_digitized_partial_pressure_widths_do_not_score_as_printed_bands(
    tmp_path,
    monkeypatch,
    extract_name: str,
    typed_count: int,
    legacy_band_count: int,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract

    migrated = _migrate_real_extract(
        tmp_path,
        extract_name,
        use_repository_index_row=True,
    )
    observations = [
        observation
        for observation in migrated.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.P_PARTIAL
        and observation.uncertainty is not None
        and observation.uncertainty.kind is UncertaintyKind.DERIVED
        and observation.uncertainty.derivation is not None
        and observation.uncertainty.derivation.relation
        == "graph_digitization_allowance"
    ]
    assert len(observations) == typed_count

    legacy_bands = 0
    for observation in observations:
        result = _band(observation)
        assert result.band is None
        assert result.refusal is None

        # Recreate the pre-fix interpretation at the scorer entry: the values
        # were treated as source-printed widths in the point's Pa output unit.
        printed = Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim=observation.uncertainty.verbatim,
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                score_module,
                "_uncertainty_unit",
                lambda _quantity, _uncertainty, source_observation, *_args: (
                    source_observation.derivation.output_unit
                ),
            )
            legacy = _band(replace(observation, uncertainty=printed))
        if legacy.refusal is None and legacy.band is not None:
            legacy_bands += 1
    assert legacy_bands == legacy_band_count


def test_mutation_scoring_graph_allowance_as_printed_is_caught(
    tmp_path, monkeypatch
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract

    migrated = _migrate_real_extract(
        tmp_path,
        "shornikov-2019-perovskite-evaporation-thermodynamics.yaml",
        use_repository_index_row=True,
    )
    observation = next(
        row
        for row in migrated.observations.values()
        if "fig2a_TiO2_t2181_6" in row.observation_id
    )
    assert observation.uncertainty is not None
    scorer = score_module._printed_uncertainty_band

    def score_derived_as_printed(quantity, uncertainty, reference, **kwargs):
        if (
            uncertainty is not None
            and uncertainty.kind is UncertaintyKind.DERIVED
            and uncertainty.derivation is not None
            and uncertainty.derivation.relation == "graph_digitization_allowance"
        ):
            uncertainty = Uncertainty(
                kind=UncertaintyKind.PRINTED,
                verbatim=uncertainty.verbatim,
            )
        return scorer(quantity, uncertainty, reference, **kwargs)

    result = _band(observation)
    assert result.band is None
    with monkeypatch.context() as patch:
        patch.setattr(
            score_module, "_printed_uncertainty_band", score_derived_as_printed
        )
        with pytest.raises(AssertionError):
            assert _band(observation).band is None


def test_shornikov_2005_table_printed_pressure_widths_have_pinned_bands(
    tmp_path, monkeypatch
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract

    migrated = _migrate_real_extract(
        tmp_path,
        "shornikov-2005-potassium-germanate.yaml",
        use_repository_index_row=True,
    )
    expected = {
        "ge_2005_t1_geo_01": Decimal("0.02522263185077339405614332175"),
        "ge_2005_t1_geo_02": Decimal("0.02811563442901924606134919667"),
        "ge_2005_t1_geo_03": Decimal("0.005655845016087727884641704465"),
        "ge_2005_t1_geo_04": Decimal("0.05996856252321020866761671105"),
        "ge_2005_t1_geo_05": Decimal("0.01857240681379543348012003581"),
        "ge_2005_t1_geo_06": Decimal("0.04992188699936622991787151723"),
        "ge_2005_t1_o2_07": Decimal("0.03364871095422555742258375714"),
        "ge_2005_t1_o2_08": Decimal("0.001126673285889403205786454928"),
        "ge_2005_t1_o2_09": Decimal("0.08003758704748477479561630131"),
        "ge_2005_t1_o2_10": Decimal("0.03474774473274955441512876923"),
    }
    observations = {
        observation.observation_id.rsplit("::", 1)[-1]: observation
        for observation in migrated.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.P_PARTIAL
        and observation.observation_id.rsplit("::", 1)[-1] in expected
    }
    assert set(observations) == set(expected)

    for observation_id, observation in observations.items():
        assert observation.derivation is not None
        assert observation.locator is not None
        # Unit provenance is the conversion trail (asserted below) and the
        # column header. The locator note must not gain a printed_units tag.
        assert "printed_units=" not in (observation.locator.note or "")
        conversion, claims_conversion = score_module._point_conversion_metadata(
            observation.derivation
        )
        assert claims_conversion
        assert conversion == score_module._CONVERSION_META["atm_to_Pa"]
        result = _band(observation)
        assert result.refusal is None
        assert result.band.value == expected[observation_id]
        assert result.band.unit == "dimensionless"

    # A return to the phase-provenance output unit treats the width as Pa and
    # must fail the literal geo_01 pin.
    geo_01 = observations["ge_2005_t1_geo_01"]
    with monkeypatch.context() as patch:
        patch.setattr(
            score_module,
            "_uncertainty_unit",
            lambda _quantity, _uncertainty, row, *_args: row.derivation.output_unit,
        )
        with pytest.raises(AssertionError):
            assert _band(geo_01).band.value == expected["ge_2005_t1_geo_01"]


def test_shornikov_2005_column_header_locates_pressure_width_unit() -> None:
    observation = replace(
        _stored_row(
            "shornikov-2005-potassium-germanate",
            "ge_2005_t1_geo_01",
        ),
        derivation=None,
    )
    explicit_atm = replace(
        observation,
        uncertainty=replace(observation.uncertainty, basis="atm"),
    )

    result = _band(observation)

    assert result.refusal is None
    assert result.band.value == Decimal("0.02522263185077339405614332175")
    assert result.band == _band(explicit_atm).band


_SHORNIKOVA_2019_FUSION_WIDTH_BANDS = {
    "p004_t02_r10_c03": Decimal("22.20639194483881182"),
    "p004_t02_r10_c04": Decimal("9.99581632115427540"),
    "p004_t02_r13_c04": Decimal("1.58757082747744374"),
    "p004_t02_r05_c03": Decimal("9.79981992270027000"),
    "p004_t02_r05_c04": Decimal("3.37113805340889288"),
    "p004_t02_r19_c03": Decimal("32.73139854181890180"),
    "p004_t02_r19_c04": Decimal("15.36611763879402336"),
    "p004_t02_r22_c03": Decimal("15.67971187632043200"),
    "p004_t02_r22_c04": Decimal("7.17346818341659764"),
}


def test_shornikova_2019_fusion_widths_use_their_column_units() -> None:
    observations = _extract_rows("shornikova-2019-perovskite-thermodynamics")
    # Table 2's absolute 1σ widths convert on their printed basis first:
    # 11.33 kJ/mol -> 11.33 kJ per declared mol basis, then ×
    # NORMAL_95_TICKET_MULTIPLIER = 22.20639194483881182 kJ. The other
    # literals apply the same width-unit conversion and confidence rule.
    for id_part, expected in _SHORNIKOVA_2019_FUSION_WIDTH_BANDS.items():
        observation = next(
            row for row in observations if id_part in row.observation_id
        )
        quantity_state = observation.identity.quantity
        assert quantity_state.is_value
        quantity = quantity_state.value
        result = _band(observation, quantity)

        assert result.refusal is None, (id_part, result.refusal)
        assert result.band is not None
        assert result.band.value == expected
        assert result.band.unit == QUANTITY_UNITS[quantity]


def test_mutation_dropping_fusion_column_width_unit_is_caught(monkeypatch) -> None:
    observation = next(
        row
        for row in _extract_rows("shornikova-2019-perovskite-thermodynamics")
        if "p004_t02_r10_c03" in row.observation_id
    )
    quantity = observation.identity.quantity.value
    expected = _SHORNIKOVA_2019_FUSION_WIDTH_BANDS["p004_t02_r10_c03"]

    with monkeypatch.context() as patch:
        patch.setattr(score_module, "_uncertainty_unit", lambda *_args: None)
        mutated = _band(observation, quantity)
        assert mutated.refusal is not None
        assert mutated.refusal["reason"] == "printed_uncertainty_source_unit_missing"
        with pytest.raises(AssertionError):
            assert mutated.band is not None
            assert mutated.band.value == expected


def test_shornikov_2026_fusion_widths_map_all_kj_per_mol_rows() -> None:
    observations = _extract_rows("shornikov-2026-wollastonite-kems")
    fusion_rows = tuple(
        row
        for row in observations
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.ENTHALPY_OF_FUSION
    )

    assert len(fusion_rows) == 11
    for observation in fusion_rows:
        assert observation.uncertainty is not None
        source_value, _shape, mapped_unit = (
            score_module._printed_uncertainty_source(
                observation.uncertainty,
                quantity=Quantity.ENTHALPY_OF_FUSION,
                exact_fields=(Quantity.ENTHALPY_OF_FUSION.value,),
            )
        )
        assert source_value is not None
        assert mapped_unit == "kJ/mol"
        result = _band(observation, Quantity.ENTHALPY_OF_FUSION)
        assert result.refusal is None, observation.observation_id
        assert result.band is not None
        assert result.band.unit == QUANTITY_UNITS[Quantity.ENTHALPY_OF_FUSION]


def test_conversion_trail_supplies_width_when_locator_only_names_output_unit() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    assert source.derivation is not None
    assert source.locator is not None
    canonical_only = replace(
        source,
        derivation=replace(source.derivation, relation="atm_to_Pa"),
        locator=replace(
            source.locator,
            note="column_header=p(SiO), Pa; printed_units=Pa",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.0000015"},
        ),
    )

    result = _band(canonical_only)
    explicit = replace(
        canonical_only,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.0000015", "unit": "atm"},
        ),
    )

    assert result.refusal is None
    assert result.band is not None
    assert result.band == _band(explicit).band


def test_canonical_output_unit_does_not_recover_unknown_printed_width() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    assert source.derivation is not None
    assert source.locator is not None
    unknown_conversion = replace(
        source,
        derivation=replace(
            source.derivation, relation="unknown_pressure_to_Pa"
        ),
        locator=replace(
            source.locator,
            note="column_header=p(SiO), Pa; printed_units=Pa",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.0000015"},
        ),
    )

    result = _band(unknown_conversion)

    assert result.band is None
    assert result.refusal is not None
    assert result.refusal["reason"] == "printed_uncertainty_source_unit_missing"


def test_printed_log_pressure_width_stays_in_the_dex_metric() -> None:
    observation = _stored_row(
        "shornikov-2000-titania-melts",
        "shornikov_2000_f1_Ca_01",
    )
    assert observation.value.point is not None
    result = score_module._printed_uncertainty_band(
        Quantity.P_PARTIAL,
        Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={
                "value": "0.04",
                "unit": "log10 atm",
                "confidence_level": "one_sigma",
            },
        ),
        observation.value.point,
        source_observation=observation,
    )

    assert result.refusal is None
    assert result.band is not None
    assert result.band.value / score_module.NORMAL_95_TICKET_MULTIPLIER == Decimal(
        "0.04"
    )
    assert result.band.unit == "dimensionless"


def test_aithala_caption_annotation_keeps_green_redox_band() -> None:
    observation = _stored_row(
        "aithala-2026-magmatic-iron-redox-to-2100c",
        "aithala_2026_vf274_xanes",
    )

    result = _band(observation, Quantity.FE3_FE2_RATIO)

    assert result.refusal is None
    assert result.band is not None
    assert result.band.value == Decimal("0.04417408789729002565269363158")
    assert result.band.unit == "dimensionless"


def test_mutation_using_caption_annotation_as_unit_is_caught(monkeypatch) -> None:
    observation = _stored_row(
        "aithala-2026-magmatic-iron-redox-to-2100c",
        "aithala_2026_vf274_xanes",
    )
    expected = _band(observation, Quantity.FE3_FE2_RATIO).band
    assert expected is not None

    with monkeypatch.context() as patch:
        patch.setattr(
            score_module,
            "_uncertainty_unit",
            lambda *_args: "as printed; confidence level not specified in Table S-1",
        )
        with pytest.raises(AssertionError):
            result = _band(observation, Quantity.FE3_FE2_RATIO)
            assert result.band == expected


@pytest.mark.parametrize(
    ("source_id", "id_part", "quantity"),
    (
        # Extract units=J/mol; migrated output_unit=as_published leaves the
        # J-to-kJ scale trail absent for the kJ_per_declared_mol_basis value.
        (
            "yan-wang-deng-wu-dong-2020-cao-sio2-vox-gibbs-energy",
            "yan_2020_table2_sample_2_4_delta_fg_cav2o4",
            Quantity.DELTA_FG,
        ),
        # Extract units=cal/deg-mole; migrated output_unit=as_published leaves
        # the calorie type and scale trail absent for the canonical entropy.
        (
            "king-1954-cafe2o4-ca2fe2o5-low-t-cp",
            "king1954_ca2fe2o5_table2_s29816",
            Quantity.S,
        ),
        # Extract units=cal/mol; migrated output_unit=as_published leaves the
        # calorie type and scale trail absent for the canonical enthalpy.
        (
            "koehler-barany-kelley-1961-ri5711-ferrite-aluminate-formation",
            "ri5711_table7_cafe2o4_elements",
            Quantity.DELTA_FH,
        ),
    ),
)
def test_as_published_converted_rows_do_not_gain_a_canonical_band(
    source_id, id_part, quantity
) -> None:
    observation = _stored_row(source_id, id_part)
    assert observation.derivation is not None
    assert score_module._point_conversion_metadata(
        observation.derivation,
        expected_unit=QUANTITY_UNITS[quantity],
    ) == (None, True)

    result = _band(observation, quantity)

    assert result.band is None
    assert result.refusal is not None
    assert result.refusal["reason"] == "printed_uncertainty_source_unit_missing"


def test_sigma_field_states_one_sigma_unless_k_says_two() -> None:
    # d-460: the sigma key is the extractor's width slot, not printed coverage.
    # k=2 is a stated coverage. Prose such as "1 sigma" still states one_sigma.
    bare_sigma = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim={"sigma": "0.1"},
    )
    two_sigma = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim={"sigma": "0.1", "k": 2},
    )
    textual = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim={"sigma": "0.1", "note": "1 sigma"},
    )

    assert score_module._stated_printed_confidence_level(bare_sigma) is None
    assert score_module._stated_printed_confidence_level(two_sigma) == "two_sigma"
    assert score_module._stated_printed_confidence_level(textual) == "one_sigma"


def test_inherited_parent_pressure_width_respects_point_conversion() -> None:
    observation = _stored_row(
        "kems-053-stolyarova-1991",
        "stolyarova_1991_sio_partial_pressure_1933k_ion_comparison::T=1933.00:h=aaee7e9ec16c",
    )
    assert observation.derivation is not None
    assert observation.derivation.relation == "atm_to_Pa"
    assert observation.derivation.output_unit == "Pa"
    assert isinstance(observation.uncertainty.verbatim, dict)
    assert "parent" in observation.uncertainty.verbatim
    assert observation.value.point == Decimal("0.08106")
    assert observation.uncertainty.verbatim["sigma"] == "0.000001"
    assert observation.locator is not None
    assert observation.locator.page == 2
    assert observation.locator.table == "Ib"

    result = _band(observation)

    assert result.band is None
    assert result.refusal is not None
    assert result.refusal["reason"] == "printed_uncertainty_outside_metric_domain"


_LOCATED_POINT_CONVERSION_RELATIONS = (
    "author-reduced partial pressure",
    "atm_to_Pa; species.phase=gas derived from quantity=partial_pressure (partial pressure is a gas-phase quantity)",
)

_CAL15_WIDTH_CASES = (
    (
        "king-1954-cafe2o4-ca2fe2o5-low-t-cp",
        "king1954_ca2fe2o5_table1_cp::T=145.94",
        Quantity.CP,
        "calorie_15C_to_J_exact",
        Decimal("0.41855"),
    ),
    (
        "bennington-brown-1982-synthetic-acmite-ri8621",
        "bennington_1982_table3_reaction_10_literature_delta_fH",
        Quantity.DELTA_FH,
        "calorie_15C_to_kJ_exact",
        Decimal("0.00041855"),
    ),
)


def _typed_pa_width_with_conflicting_verbatim_basis(source):
    verbatim = dict(source.uncertainty.verbatim)
    verbatim["basis"] = "atm"
    typed_pa = replace(
        source,
        uncertainty=replace(
            source.uncertainty,
            verbatim=verbatim,
            value=Decimal("0.1519875"),
            basis="Pa",
        ),
    )
    explicit_pa = replace(
        typed_pa,
        uncertainty=replace(
            typed_pa.uncertainty,
            verbatim={**verbatim, "sigma": "0.1519875", "basis": "Pa"},
        ),
    )
    return typed_pa, explicit_pa


def _legacy_unit_fallback(
    quantity, uncertainty, observation, mapped_unit, source_value, raw_text=""
):
    if mapped_unit:
        return mapped_unit
    if observation is not None and observation.derivation is not None:
        return observation.derivation.output_unit
    return QUANTITY_UNITS[quantity]


def test_mathieu_nested_basis_and_shornikov_point_derivation_keep_printed_atm() -> None:
    mathieu = _stored_row(
        "mathieu-2009-sodium-solubility-thesis",
        "mathieu_2009_t1_acms13_cms8_na2o_analysed",
    )
    shornikov = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )

    for observation in (mathieu, shornikov):
        explicit = replace(
            observation,
            uncertainty=replace(observation.uncertainty, basis="atm"),
        )
        actual_band = _band(observation)
        assert actual_band.refusal is None
        assert actual_band.band == _band(explicit).band


def test_mathieu_and_shornikov_widths_keep_their_printed_pressure_bands() -> None:
    cases = (
        (
            "mathieu-2009-sodium-solubility-thesis",
            "mathieu_2009_t1_acms13_cms8_na2o_analysed",
            0.0163083422,
        ),
        (
            "shornikov-1994-mullite-kems",
            "shornikov_1994_sio_partial_pressure_1933k",
            # The printed ± is one sigma; the 95% band applies the normal
            # ticket multiplier once: 0.0162676127 × 1.95996398454.
            0.03188393503477424,
        ),
    )
    for source_id, id_part, expected_dex in cases:
        result = _band(_stored_row(source_id, id_part))
        assert result.refusal is None
        assert result.band is not None
        assert float(result.band.value) == pytest.approx(expected_dex, abs=5e-11)


def test_typed_width_uses_its_typed_unit_over_conflicting_verbatim_basis() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    typed_pa, explicit_pa = _typed_pa_width_with_conflicting_verbatim_basis(source)

    source_value, shape, mapped_unit = score_module._printed_uncertainty_source(
        typed_pa.uncertainty, quantity=Quantity.P_PARTIAL
    )
    assert (source_value, shape, mapped_unit) == (Decimal("0.1519875"), "scalar", "Pa")
    assert _band(typed_pa).refusal is None
    assert _band_measure(typed_pa) == _band_measure(explicit_pa)


@pytest.mark.parametrize(
    "basis",
    (
        "2 sigma",
        "1 sigma",
        "Pa (2 sigma)",
        "sigma",
        "standard deviation",
        "CI",
        "95% CI",
        "range",
    ),
)
def test_confidence_basis_does_not_override_unit_in_the_width_string(basis: str) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    width = replace(
        source,
        uncertainty=replace(
            source.uncertainty,
            value=Decimal("0.1519875"),
            basis=basis,
            verbatim={"sigma": "0.1519875 Pa", "confidence_level": "two_sigma"},
        ),
    )
    explicit_pa = replace(width, uncertainty=replace(width.uncertainty, basis="Pa"))
    assert _band(width).refusal is None
    assert _band(width).band == _band(explicit_pa).band


@pytest.mark.parametrize("basis", ("2 sigma", "Pa (2 sigma)"))
def test_mutation_treating_confidence_basis_as_unit_is_caught(monkeypatch, basis: str) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    width = replace(
        source,
        uncertainty=replace(
            source.uncertainty,
            value=Decimal("0.1519875"),
            basis=basis,
            verbatim={"sigma": "0.1519875 Pa", "confidence_level": "two_sigma"},
        ),
    )
    expected = _band(width).band
    assert expected is not None
    with monkeypatch.context() as patch:
        patch.setattr(score_module, "_uncertainty_unit", lambda _q, row, *_args: row.basis)
        with pytest.raises(AssertionError):
            assert _band(width).band == expected


def test_mutation_pairing_typed_width_with_verbatim_unit_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    typed_pa, explicit_pa = _typed_pa_width_with_conflicting_verbatim_basis(source)
    expected = _band_measure(explicit_pa)
    parse_source = score_module._printed_uncertainty_source

    def split_typed_amount_from_its_basis(
        uncertainty, *, quantity, exact_fields=()
    ):
        value, shape, _unit = parse_source(
            uncertainty, quantity=quantity, exact_fields=exact_fields
        )
        return value, shape, None if uncertainty.value is not None else _unit

    with monkeypatch.context() as patch:
        patch.setattr(
            score_module,
            "_printed_uncertainty_source",
            split_typed_amount_from_its_basis,
        )
        with pytest.raises(AssertionError):
            assert _band_measure(typed_pa) == expected


def _shornikov_with_atm_conversion_in_derivation(
    source, relation: str
):
    from simulator.battery.migrate import (
        _merge_source_conversion_derivation,
        conversion_derivation,
    )

    original_value = Decimal("0.0000408")
    conversion = conversion_derivation(
        "atm_to_Pa", original_value, source.locator
    )
    assert conversion is not None
    derivation = _merge_source_conversion_derivation(
        Derivation(
            relation=relation,
            inputs=("author relation retained by the extractor",),
            parameters=(),
            output_unit="Pa",
        ),
        conversion,
        "pdf:shornikov-1994-mullite-kems",
    )
    return replace(
        source,
        derivation=derivation,
    )


@pytest.mark.parametrize(
    "relation",
    _LOCATED_POINT_CONVERSION_RELATIONS,
)
def test_located_point_conversion_supplies_printed_width_unit(relation: str) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    point = _shornikov_with_atm_conversion_in_derivation(source, relation)
    explicit_atm = replace(
        source,
        uncertainty=replace(source.uncertainty, basis="atm"),
    )

    result = _band(point)
    assert result.refusal is None
    assert result.band == _band(explicit_atm).band


def test_real_behrens_point_conversion_keeps_its_registered_source_unit() -> None:
    source = _stored_row(
        "kems-184-behrens-1979",
        "behrens_1979_table2_si2c_reference_10",
    )
    assert source.derivation is not None
    conversion, claims_conversion = score_module._point_conversion_metadata(
        source.derivation
    )
    assert conversion == score_module._CONVERSION_META["atm_to_Pa"]
    assert claims_conversion


def test_point_conversion_metadata_handles_derivation_without_parameters() -> None:
    derivation = SimpleNamespace(relation="atm_to_Pa", output_unit="Pa")

    conversion, claims_conversion = score_module._point_conversion_metadata(
        derivation
    )

    assert conversion == score_module._CONVERSION_META["atm_to_Pa"]
    assert claims_conversion


def test_mutation_ignoring_located_point_conversion_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    expected = _band(
        replace(source, uncertainty=replace(source.uncertainty, basis="atm"))
    ).band
    for relation in _LOCATED_POINT_CONVERSION_RELATIONS:
        point = _shornikov_with_atm_conversion_in_derivation(source, relation)
        with monkeypatch.context() as patch:
            patch.setattr(
                score_module,
                "_point_conversion_metadata",
                lambda _derivation, **_kwargs: (None, True),
            )
            with pytest.raises(AssertionError):
                assert _band(point).band == expected


def _shornikov_with_auxiliary_conversion(source):
    from simulator.battery.migrate import conversion_derivation

    conversion = conversion_derivation("atm_to_Pa", Decimal("1"), source.locator)
    assert conversion is not None
    return replace(
        source,
        derivation=Derivation(
            relation="calibrated partial pressure in SI",
            inputs=("author value is reported in Pa",),
            parameters=((
                "calibration_reference_pressure",
                Located(
                    State.of(Decimal("101325")),
                    locator=source.locator,
                    inference=conversion,
                ),
            ),),
            output_unit="Pa",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.1519875"},
        ),
    )


def test_unconverted_point_uses_stored_unit_not_auxiliary_conversion() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    point = _shornikov_with_auxiliary_conversion(source)
    result = _band(point)
    # The point relation says the author reported Pa; its unrelated calibration
    # reference conversion must not replace that identity width scale.
    explicit_pa = replace(
        point,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.1519875", "unit": "Pa"},
        ),
    )
    assert result.refusal is None
    assert result.band is not None
    assert result.band == _band(explicit_pa).band


def test_mutation_using_auxiliary_conversion_for_width_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    point = _shornikov_with_auxiliary_conversion(source)
    expected = _band(point).band
    assert expected is not None
    wrong_conversion = score_module._CONVERSION_META["atm_to_Pa"]
    with monkeypatch.context() as patch:
        patch.setattr(
            score_module,
            "_point_conversion_metadata",
            lambda _derivation, **_kwargs: (wrong_conversion, True),
        )
        with pytest.raises(AssertionError):
            result = _band(point)
            assert result.band == expected


@pytest.mark.parametrize(
    ("source_id", "id_part", "quantity", "relation", "expected_width"),
    _CAL15_WIDTH_CASES,
)
def test_registered_cal15_conversion_supplies_unitless_width(
    source_id: str,
    id_part: str,
    quantity: Quantity,
    relation: str,
    expected_width: Decimal,
) -> None:
    from simulator.battery.migrate import conversion_derivation

    source = _stored_row(source_id, id_part)
    assert source.value.point is not None
    derivation = conversion_derivation(
        relation, Decimal("0.1"), source.locator
    )
    assert derivation is not None
    unitless_width = replace(
        source,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"uncertainty": "0.1"},
        ),
        derivation=derivation,
    )

    result = _band(unitless_width, quantity)
    assert result.refusal is None
    assert result.band is not None
    assert result.band.value == expected_width
    assert result.band.unit == QUANTITY_UNITS[quantity]


@pytest.mark.parametrize(
    ("source_id", "id_part", "quantity", "relation", "expected_width"),
    _CAL15_WIDTH_CASES,
)
def test_mutation_rejecting_registered_cal15_labels_is_caught(
    monkeypatch,
    source_id: str,
    id_part: str,
    quantity: Quantity,
    relation: str,
    expected_width: Decimal,
) -> None:
    from simulator.battery.migrate import conversion_derivation

    source = _stored_row(source_id, id_part)
    derivation = conversion_derivation(
        relation, Decimal("0.1"), source.locator
    )
    assert derivation is not None
    unitless_width = replace(
        source,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"uncertainty": "0.1"},
        ),
        derivation=derivation,
    )
    convert = score_module._convert_uncertainty_width

    def reject_registered_cal15(quantity, width, source_unit, *, source_observation=None):
        if source_unit.casefold() in {"cal15/mol/c", "cal15/mol"}:
            return None, QUANTITY_UNITS[quantity]
        return convert(
            quantity,
            width,
            source_unit,
            source_observation=source_observation,
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            score_module, "_convert_uncertainty_width", reject_registered_cal15
        )
        with pytest.raises(AssertionError):
            result = _band(unitless_width, quantity)
            assert result.band is not None
            assert result.band.value == expected_width


def test_band_dex_is_invariant_for_supported_pressure_and_energy_units() -> None:
    pressure_units = (
        "Pa", "pascal", "pascals", "kPa", "GPa", "MPa", "kbar",
        "kilobar", "bar", "atm", "atmosphere", "atmospheres", "torr",
        "mmHg", "mbar", "millibar",
    )
    delta_g_units = (
        "kcal/mol", "kcal/mole", "kcalgfw^-1", "kcalgfw-1",
        "cal15mole−1", "cal15mol−1", "calit/mol", "calit/mole",
        "calitmol^-1", "cal/mol", "cal/mole", "calgfw^-1", "calgfw-1",
        "j/mol", "j/mole", "kj/mol", "kj/mole", "kjpermol", "kjmol^-1",
        "kj/molcasio3", "kjmol−1casio3",
    )
    heat_capacity_units = (
        "cal15mole−1°C−1", "cal15mole−1C−1", "cal15mole−1K−1",
        "cal15mol−1°C−1", "cal15mol−1C−1", "cal15mol−1K−1",
        "cal/mol/K", "cal/molk", "cal/deg-mole", "cal/degmole",
        "calmol^-1k^-1", "caldeg^-1gfw^-1", "caldeg-1gfw-1",
        "j/mol/k", "j/molk", "j/deg-mole", "j/degmole", "jk^-1mol^-1",
        "jmol^-1k^-1", "kJmol−1K−1CaSiO3",
    )

    cases = (
        (Quantity.P_PARTIAL, pressure_units),
        (Quantity.DELTA_FG, delta_g_units),
        (Quantity.CP, heat_capacity_units),
    )
    reference = Decimal("4.07")
    width = Decimal("0.15")
    # Decimal's 28-digit context rounds 101325 / 760; permit only the final
    # converted DEX digits to vary. This remains 14 orders tighter than the
    # 1e-12 relative error expected from even a small unit-factor mistake.
    relative_tolerance = Decimal("1e-26")
    for quantity, units in cases:
        bands = []
        for unit in units:
            converted_reference, canonical_unit = _convert_uncertainty_width(
                quantity, reference, unit
            )
            converted_width, width_unit = _convert_uncertainty_width(
                quantity, width, unit
            )
            assert converted_reference is not None
            assert converted_width is not None
            assert canonical_unit == width_unit
            band = _metric_uncertainty_width(
                MetricOperation.DEX,
                quantity,
                converted_reference,
                converted_width,
                canonical_unit,
            )
            assert band is not None
            bands.append(band)
        assert all(
            abs(band - bands[0]) <= abs(bands[0]) * relative_tolerance
            for band in bands
        )


def test_unconverted_canonical_u4_point_uses_the_stored_width_unit() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    # This fixture carries no separate width unit or conversion trail. Its
    # absolute width therefore uses the same stored canonical unit as its point.
    u4 = replace(
        source,
        derivation=None,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.0000015"},
        ),
    )
    explicit = replace(
        u4,
        uncertainty=replace(u4.uncertainty, basis="Pa"),
    )
    result = _band(u4)
    assert result.refusal is None
    assert result.band is not None
    assert result.band == _band(explicit).band


def test_unitless_absolute_width_mutation_loses_real_shtenberg_bands(
    monkeypatch,
) -> None:
    # The direct-extract census includes the Table 4 K2B2Ge3O10 reference
    # alongside the Table 2 rows; check the stored rows found without pinning
    # their count to the separately regenerated extract cohort.
    rows = tuple(
        observation
        for observation in _stored_rows(
            "shtenberg-2020-alkaline-oxide-thermodynamic-regression"
        )
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.DELTA_FH
        and "shtenberg20_table" in observation.observation_id
    )
    assert rows
    kbo2 = None
    for observation in rows:
        assert observation.uncertainty is not None
        source_value, _shape, mapped_unit = score_module._printed_uncertainty_source(
            observation.uncertainty,
            quantity=Quantity.DELTA_FH,
            exact_fields=(Quantity.DELTA_FH.value,),
        )
        assert source_value is not None
        assert mapped_unit == "absolute"
        assert score_module._located_uncertainty_units(observation) == ()
        result = _band(observation, Quantity.DELTA_FH)
        assert result.refusal is None
        assert result.band is not None
        explicit = replace(
            observation,
            uncertainty=replace(
                observation.uncertainty,
                verbatim={
                    **observation.uncertainty.verbatim,
                    "unit": "kJ/mol",
                },
            ),
        )
        assert result.band == _band(explicit, Quantity.DELTA_FH).band
        if "_KBO2_" in observation.observation_id:
            kbo2 = result

    assert kbo2 is not None and kbo2.band is not None
    # Table 2 prints KBO2 ±8.0 kJ/mol; as an unstated-confidence ± this is
    # 8.0 × 1.95996398454 = 15.679711876320432 kJ per declared mol basis.
    assert kbo2.band.value == Decimal("15.679711876320432")
    assert kbo2.band.unit == "kJ_per_declared_mol_basis"

    original_resolver = score_module._uncertainty_unit

    def old_unit_rule(quantity, uncertainty, row, mapped, value, raw_text):
        if (
            mapped is None
            or mapped.casefold() in {"absolute", "as_published"}
        ) and not score_module._located_uncertainty_units(row):
            return None
        return original_resolver(
            quantity, uncertainty, row, mapped, value, raw_text
        )

    with monkeypatch.context() as patch:
        patch.setattr(score_module, "_uncertainty_unit", old_unit_rule)
        for observation in rows:
            mutated = _band(observation, Quantity.DELTA_FH)
            assert mutated.band is None
            assert mutated.refusal is not None
            assert mutated.refusal["reason"] == (
                "printed_uncertainty_source_unit_missing"
            )


def test_relative_width_remains_relative() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    relative = replace(
        source,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="0.15 relative",
            value=Decimal("0.15"),
            basis="relative",
        ),
    )
    fraction = replace(
        relative,
        uncertainty=replace(relative.uncertainty, basis="fraction"),
    )
    assert _band(relative).band == _band(fraction).band


@pytest.mark.parametrize("basis", ("%", "dex"))
def test_percent_and_dex_widths_override_converted_point_units(basis: str) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    width = replace(
        source,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            value=Decimal("0.15"),
            basis=basis,
            verbatim="0.15 " + basis,
        ),
    )
    unconverted = replace(width, derivation=None)
    assert _band(width).band == _band(unconverted).band


def test_unknown_converted_point_unit_refuses_the_band_with_a_typed_reason() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    unknown = replace(
        source,
        derivation=replace(source.derivation, relation="unmapped_to_Pa"),
    )
    result = _band(unknown)
    assert result.band is None
    assert result.refusal is not None
    assert result.refusal["reason"] == "printed_uncertainty_source_unit_missing"
    assert result.refusal["missing_field"] == (
        "uncertainty unit or observation.derivation.relation"
    )


def test_mutation_dropping_nested_basis_read_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "mathieu-2009-sodium-solubility-thesis",
        "mathieu_2009_t1_acms13_cms8_na2o_analysed",
    )
    without_conversion = replace(source, derivation=None)
    explicit = replace(
        without_conversion,
        uncertainty=replace(without_conversion.uncertainty, basis="atm"),
    )
    expected = _band(explicit).band
    def drop_verbatim_basis(mapping, *, include_basis=False):
        return next(
            (
                value
                for key, value in mapping.items()
                if str(key).casefold() in {"unit", "units", "basis_unit"}
                and isinstance(value, str)
            ),
            None,
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            score_module, "_mapping_uncertainty_unit", drop_verbatim_basis
        )
        with pytest.raises(AssertionError):
            assert _band(without_conversion).band == expected


def test_mutation_restoring_canonical_fallback_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    unknown = replace(
        source,
        derivation=replace(source.derivation, relation="unmapped_to_Pa"),
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            "simulator.battery.score._uncertainty_unit", _legacy_unit_fallback
        )
        with pytest.raises(AssertionError):
            assert _band(unknown).refusal is not None


def test_mutation_converting_the_width_twice_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    expected = _band(source).band
    convert_once = _convert_uncertainty_width

    def convert_twice(quantity, width, source_unit, *, source_observation=None):
        first, converted_unit = convert_once(
            quantity,
            width,
            source_unit,
            source_observation=source_observation,
        )
        if first is None:
            return None, converted_unit
        second, second_unit = convert_once(
            quantity,
            first,
            source_unit,
            source_observation=source_observation,
        )
        return second, second_unit

    with monkeypatch.context() as patch:
        patch.setattr(
            "simulator.battery.score._convert_uncertainty_width", convert_twice
        )
        with pytest.raises(AssertionError):
            assert _band(source).band == expected
