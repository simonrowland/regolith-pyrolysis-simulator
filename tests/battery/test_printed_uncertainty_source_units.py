from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from simulator.battery.enums import MetricOperation, Quantity, UncertaintyKind
from simulator.battery import score as score_module
from simulator.battery.score import (
    QUANTITY_UNITS,
    _convert_uncertainty_width,
    _metric_uncertainty_width,
)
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


def test_unconverted_point_units_keep_green_printed_width_interpretation(
    monkeypatch,
) -> None:
    # O'Neill & Eggins (2002), Table 7, AD eutectic: 1.367 (11), one sigma.
    # The asymmetric dex 1σ width is max(log10(1 + .011/1.367),
    # -log10(1 - .011/1.367)); multiplying by the 95% ticket gives this band.
    oneill = _stored_row(
        "oneill-2002-feo-activity-coefficients-cmas",
        "oneill_2002_table7_feo::T=1673.15:row=ad-eutectic",
    )
    oneill_band = _band(oneill, Quantity.ACTIVITY_COEFFICIENT)
    assert oneill_band.refusal is None
    assert oneill_band.band is not None
    assert oneill_band.band.value == Decimal(
        "0.006877170700136778177155847580"
    )

    assert oneill.derivation is not None
    prose_unit = replace(
        oneill,
        derivation=replace(
            oneill.derivation,
            output_unit=(
                "dimensionless activity coefficient; "
                "Table 4 composition values interpreted as wt.%"
            ),
        ),
    )
    refused = _band(prose_unit, Quantity.ACTIVITY_COEFFICIENT)
    assert refused.band is None
    assert refused.refusal is not None
    assert refused.refusal["reason"] == "printed_uncertainty_unit_unmapped"

    mysen = _stored_row(
        "mysen-1985-cmas-redox",
        "mysen_1985_table1_mossbauer_fe3_sumfe::points:h=5ba22cedfc27",
    )
    # Green resolves the point's ``fraction`` output unit as the width basis.
    # With no stated confidence level, f=.04 gives max(log10(1+f),
    # -log10(1-f)) = 0.01772876696043158663627762312. This is likely
    # physically wrong for an absolute sigma on Fe3+/SumFe; exact green parity
    # takes precedence in this car, and the controller has captured the issue.
    mysen_band = _band(mysen, Quantity.VALENCE_RATIO)
    assert mysen_band.refusal is None
    assert mysen_band.band is not None
    assert mysen_band.band.value == Decimal(
        "0.01772876696043158663627762312"
    )
    assert mysen_band.band.unit == "dimensionless"
    assert score_module._uncertainty_unit(
        Quantity.VALENCE_RATIO,
        mysen.uncertainty,
        mysen,
        None,
        Decimal("0.04"),
        score_module._uncertainty_original(mysen.uncertainty),
    ) == "fraction"

    berry = _stored_row(
        "berry-2018-morb-iron-redox",
        "berry_2018_natural_glass_jdf_d2_fe3_sumfe::points:row=jdf-d2",
    )
    # Green returns this prose point unit as the width unit, so the converter
    # refuses it. The printed absolute sigma is therefore not scored here.
    berry_band = _band(berry, Quantity.VALENCE_RATIO)
    assert berry_band.band is None
    assert berry_band.refusal is not None
    assert berry_band.refusal["reason"] == "printed_uncertainty_unit_unmapped"
    assert score_module._uncertainty_unit(
        Quantity.VALENCE_RATIO,
        berry.uncertainty,
        berry,
        None,
        Decimal("0.01"),
        score_module._uncertainty_original(berry.uncertainty),
    ) == "fraction of total Fe"

    # Mutating the resolver to the candidate's quantity-default unit changes
    # green's ``fraction`` width interpretation and must violate the pin.
    def _quantity_unit_fallback(quantity, *_args):
        return QUANTITY_UNITS[quantity]

    with monkeypatch.context() as patch:
        patch.setattr(score_module, "_uncertainty_unit", _quantity_unit_fallback)
        with pytest.raises(AssertionError):
            mutated = _band(mysen, Quantity.VALENCE_RATIO)
            assert mutated.band is not None
            assert mutated.band.value == mysen_band.band.value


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
        (
            "yu-2003-k-na-evaporation-chondrule-melts",
            "yu_2003_table2_isotope_delta_41k::T=1723.15:h=03a8336d6241",
            Quantity.ISOTOPE_DELTA,
            "per mil",
            None,
            None,
            "printed_uncertainty_unit_unmapped",
        ),
        (
            "day-2020-trinitite-volatility",
            "day_2020_table_s1_cu_aq_isotope_delta::T=1593:h=514a8f9b6e1e",
            Quantity.ISOTOPE_DELTA,
            "permil",
            None,
            None,
            "printed_uncertainty_unit_unmapped",
        ),
        (
            "zaitsev-2000-sodium-silicate-thermodynamics",
            "zaitsev_2000_table6_reference_34_partial_molar_enthalpy::T=1473:row=0.45:h=21bb18fe2871",
            Quantity.PARTIAL_MOLAR_ENTHALPY,
            "kJ/mol",
            None,
            None,
            "printed_uncertainty_unit_unmapped",
        ),
        (
            "smythe-2013-cerium-thesis",
            "smythe_2013_table23_xanes_fraction::T=1373.15:row=ds08-c1-20:h=6fd58f9e7771",
            Quantity.VALENCE_RATIO,
            "as_published",
            None,
            None,
            "printed_uncertainty_unit_unmapped",
        ),
        (
            "shilov-2026-sro-la2o3-kems",
            "shilov_2026_table2_sro_sample1::T=1740:row=1:h=fbfb82d55b09",
            Quantity.ACTIVITY,
            "dimensionless activity as printed",
            None,
            None,
            "printed_uncertainty_unit_unmapped",
        ),
        (
            "berry-oneill-2004-chromium-xanes",
            "berry_2004_table3_ad_en_r01::T=1673.15:h=e8911c511b79",
            Quantity.VALENCE_RATIO,
            "Cr2+/SumCr fraction as printed",
            None,
            None,
            "printed_uncertainty_unit_unmapped",
        ),
        (
            "kems-007-costa-2015",
            "costa_2015_fe_time_equilibrium_ir_1851::T=1851:h=11937c8301b1",
            Quantity.ION_INTENSITY,
            "ion counts as plotted",
            None,
            None,
            "printed_uncertainty_unit_unmapped",
        ),
    ),
)
def test_reviewed_stored_unit_spellings_pin_green_outcomes(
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

    assert result.refusal is None
    assert result.band is not None
    assert result.band.value == expected_band
    assert result.band.unit == expected_band_unit


def test_composition_point_units_keep_green_unit_resolution() -> None:
    # The non-converted quantities follow green's ordered unit resolution;
    # this minimal shape reaches the derivation.output_unit fallback.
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
        assert source_unit == output_unit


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


def test_shornikov_2005_table_printed_pressure_widths_still_score() -> None:
    observations = [
        observation
        for observation in _stored_rows("shornikov-2005-potassium-germanate")
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.P_PARTIAL
        and observation.uncertainty is not None
        and isinstance(observation.uncertainty.verbatim, Mapping)
        and "printed ± on the 1300 K pressure cell"
        in str(observation.uncertainty.verbatim.get("basis") or "").casefold()
    ]
    assert len(observations) == 10

    for observation in observations:
        result = _band(observation)
        assert result.refusal is None
        assert result.band is not None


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
        (
            "yan-wang-deng-wu-dong-2020-cao-sio2-vox-gibbs-energy",
            "yan_2020_table2_sample_2_4_delta_fg_cav2o4",
            Quantity.DELTA_FG,
        ),
        (
            "king-1954-cafe2o4-ca2fe2o5-low-t-cp",
            "king1954_ca2fe2o5_table2_s29816",
            Quantity.S,
        ),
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

    result = _band(observation, quantity)

    assert result.band is None
    assert result.refusal is not None
    assert result.refusal["reason"] == "printed_uncertainty_unit_unmapped"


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
            0.0162676127,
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
                lambda _derivation: (None, True),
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


def test_auxiliary_point_parameter_does_not_supply_width_unit() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    point = _shornikov_with_auxiliary_conversion(source)
    expected = _band(
        replace(point, uncertainty=replace(point.uncertainty, basis="Pa"))
    )
    result = _band(point)
    assert result.refusal is None
    assert result.band == expected.band


def test_mutation_using_auxiliary_conversion_for_width_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    point = _shornikov_with_auxiliary_conversion(source)
    expected = _band(
        replace(point, uncertainty=replace(point.uncertainty, basis="Pa"))
    ).band
    assert expected is not None
    wrong_conversion = score_module._CONVERSION_META["atm_to_Pa"]
    with monkeypatch.context() as patch:
        patch.setattr(
            score_module,
            "_point_conversion_metadata",
            lambda _derivation: (wrong_conversion, True),
        )
        with pytest.raises(AssertionError):
            assert _band(point).band == expected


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


def test_unconverted_canonical_u4_point_keeps_the_canonical_fallback() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    # This u4 fixture represents a width already expressed in the unchanged
    # canonical point unit; it deliberately carries no conversion derivation.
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
    assert _band(u4).refusal is None
    assert _band(u4).band == _band(explicit).band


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
