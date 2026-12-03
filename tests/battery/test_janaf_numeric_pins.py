from decimal import Decimal

import pytest

import simulator.reference_data.janaf as janaf_reference
from simulator.battery.generators.janaf import (
    _interpolate_formation_gibbs,
    _janaf_gas_formation_gibbs_J_per_mol,
    janaf_fusion_enthalpy,
    janaf_fusion_entropy,
    janaf_fusion_energy,
    janaf_tabulated_gas_thermo,
    janaf_condensed_element_gas_delta_fG_kJ_per_mol,
)


def test_mgo_janaf_fusion_gibbs_interpolation_numeric_pin() -> None:
    # These synthetic points isolate linear interpolation; they are not
    # printed JANAF values or evidence for the scorer's source tables.
    solid = ((Decimal("1800"), Decimal("-345.918")), (Decimal("1900"), Decimal("-342.212")))
    liquid = ((Decimal("1800"), Decimal("-317.447")), (Decimal("1900"), Decimal("-313.750")))
    assert _interpolate_formation_gibbs(solid, Decimal("1873")) == Decimal("-343.21262")
    assert _interpolate_formation_gibbs(liquid, Decimal("1873")) == Decimal("-314.74819")


def test_janaf_interpolation_refuses_declared_missing_grid_node() -> None:
    points = ((Decimal("300"), Decimal("-1")), (Decimal("400"), Decimal("-2")))

    with pytest.raises(ValueError, match="missing grid node 350 K"):
        _interpolate_formation_gibbs(
            points,
            Decimal("375"),
            (Decimal("350"),),
        )


def test_janaf_endpoint_continuation_requires_explicit_opt_in() -> None:
    points = ((Decimal("300"), Decimal("-1")), (Decimal("400"), Decimal("-2")))
    with pytest.raises(ValueError, match="outside the JANAF table range"):
        _interpolate_formation_gibbs(points, Decimal("450"))
    # Endpoint chord: -2 - (50/100) = -2.5 kJ/mol. The same chord
    # below the first point gives -1 + (50/100) = -0.5 kJ/mol.
    assert _interpolate_formation_gibbs(
        points, Decimal("450"), extrapolate=True,
    ) == Decimal("-2.5")
    assert _interpolate_formation_gibbs(
        points, Decimal("250"), extrapolate=True,
    ) == Decimal("-0.5")


def test_janaf_endpoint_continuation_does_not_bridge_missing_node() -> None:
    points = ((Decimal("300"), Decimal("-1")), (Decimal("500"), Decimal("-3")))
    for temperature in (Decimal("250"), Decimal("550")):
        with pytest.raises(ValueError, match="missing grid node 400 K"):
            _interpolate_formation_gibbs(
                points, temperature, (Decimal("400"),), extrapolate=True,
            )


def test_mgo_janaf_fusion_enthalpy_uses_printed_3000_k_values() -> None:
    # Mg-008/Mg-009 print −709.524/−632.496 kJ/mol at 3000 K.
    enthalpy, *_ = janaf_fusion_enthalpy("MgO", Decimal("3000"))
    assert enthalpy == Decimal("77028")


def test_mgo_janaf_fusion_entropy_uses_printed_3000_k_values() -> None:
    # Mg-008/Mg-009 print S=142.489/167.293 J/(mol K) at 3000 K.
    entropy, _crossing = janaf_fusion_entropy("MgO", Decimal("3000"))
    assert entropy == Decimal("24.804")


def test_janaf_gas_formation_gibbs_reads_direct_couple_species() -> None:
    temperature = Decimal("1682.15")
    assert _janaf_gas_formation_gibbs_J_per_mol("CO2", temperature) == Decimal(
        "-396340.251500"
    )
    assert _janaf_gas_formation_gibbs_J_per_mol("CO", temperature) == Decimal(
        "-259266.75000"
    )
    assert _janaf_gas_formation_gibbs_J_per_mol("O2", temperature) == Decimal("0.00")


def test_battery_interpolation_callers_keep_current_values_and_provenance() -> None:
    temperature = Decimal("1850")
    fusion = janaf_fusion_energy("MgO", temperature)
    assert (
        fusion.delta_g_fus_kJ_per_mol,
        fusion.melting_temperature_K,
        fusion.accepted_melting_temperature_K,
        fusion.source_sha256,
    ) == (
        Decimal("28.9635"),
        Decimal("3104.968203497615262321144674"),
        Decimal("3105"),
        (
            "2efaf6db392a6ee21a2720b84bad3cd2e9b4cbbdd2afce0a1145fbecdae796d8",
            "f31771f1a45e7749f20bcdc70557a32e85dcb9d79a8b53f7c59c6a3cda482a41",
        ),
    )
    assert janaf_fusion_enthalpy("MgO", temperature)[0] == Decimal("68631.5000")
    assert janaf_fusion_entropy("MgO", temperature)[0] == Decimal("21.442")

    gas_temperature = Decimal("1682.15")
    gas = janaf_tabulated_gas_thermo("CO", gas_temperature)
    assert (gas.heat_capacity, gas.entropy, gas.enthalpy_increment) == (
        Decimal("35.668945"),
        Decimal("252.479797"),
        Decimal("45.30954"),
    )
    assert _janaf_gas_formation_gibbs_J_per_mol("CO", gas_temperature) == Decimal(
        "-259266.75000"
    )
    assert janaf_condensed_element_gas_delta_fG_kJ_per_mol(
        "O", gas_temperature
    ) == Decimal("142.750311")


def test_cao_mgo_janaf_fusion_anchors_and_uncertainty_endpoints() -> None:
    """Chase, NIST-JANAF Thermochemical Tables, 4th ed. (1998): Ca-027/Ca-028
    (folios 729/730) print 3200 +/- 50 K and
    Δ_fus H°=79.5 kJ/mol with no uncertainty; Mg-008/Mg-009 print
    3105 +/- 30 K and Δ_fus H°=77.822 +/- 16.7 kJ/mol (folios 1536/1537).
    """

    expected = (
        (
            "CaO",
            Decimal("3200"),
            Decimal("50"),
            (Decimal("3150"), Decimal("3250")),
            ("Ca-027", "Ca-028"),
            Decimal("3200"),
            Decimal("79.5"),
            None,
            None,
            None,
        ),
        (
            "MgO",
            Decimal("3105"),
            Decimal("30"),
            (Decimal("3075"), Decimal("3135")),
            ("Mg-008", "Mg-009"),
            Decimal("3104.968203497615262321144674"),
            Decimal("77.822"),
            Decimal("16.7"),
            Decimal("5.378421900161030595813204509"),
            (
                Decimal("7.163251207729468599033816425"),
                Decimal("5.943156199677938808373590982"),
                Decimal("0.5647342995169082125603864727"),
            ),
        ),
    )
    for (
        oxide,
        accepted_temperature,
        melting_half_width,
        accepted_band,
        table_pair,
        crossing,
        enthalpy,
        enthalpy_sigma,
        entropy_sigma,
        gibbs_sigmas,
    ) in expected:
        fusion = janaf_fusion_energy(oxide, Decimal("2000"))
        assert fusion.table_pair == table_pair
        assert fusion.crossing_K == crossing
        assert f"dfusH={enthalpy} kJ/mol" in fusion.uncertainty_diagnostic
        assert fusion.accepted_melting_temperature_K == accepted_temperature
        assert fusion.accepted_melting_temperature_uncertainty_K == melting_half_width
        assert fusion.accepted_band_K == accepted_band
        assert fusion.band_relation == "inside"
        assert fusion.liquid_status == "metastable"
        assert fusion.mismatch_interpretation == (
            "JANAF table crossing is within the printed accepted melting-point band"
        )
        assert fusion.delta_h_fus_uncertainty_kJ_per_mol == enthalpy_sigma
        assert fusion.delta_s_fus_uncertainty_J_per_mol_K == entropy_sigma
        if enthalpy_sigma is None:
            assert fusion.sigma_delta_g_fus_kJ_per_mol is None
            assert fusion.uncertainty_locator is None
            assert "dfusH=79.5 kJ/mol" in fusion.uncertainty_diagnostic
            assert "dfusH_band=unbanded" in fusion.uncertainty_diagnostic
        else:
            assert fusion.uncertainty_locator is not None
            assert fusion.uncertainty_locator[1:3] == (1537, "Mg-009")
            for temperature, sigma_delta_g in zip(
                (Decimal("1773.15"), Decimal("2000"), Decimal("3000")),
                gibbs_sigmas,
                strict=True,
            ):
                assert (
                    janaf_fusion_energy(oxide, temperature)
                    .sigma_delta_g_fus_kJ_per_mol
                    == sigma_delta_g
                )

    expected_source_hashes = {
        "CaO": (
            "b6a05e07aa1156d58ec9fa701a4c3e338dbbde38c0c6c16660a23c57aac7563d",
            "44546e962fd516f7e9cf035429593916440008b7f81c06b5915da86b1203d072",
        ),
        "MgO": (
            "2efaf6db392a6ee21a2720b84bad3cd2e9b4cbbdd2afce0a1145fbecdae796d8",
            "f31771f1a45e7749f20bcdc70557a32e85dcb9d79a8b53f7c59c6a3cda482a41",
        ),
    }
    expected_nominals = {
        "CaO": (
            Decimal("24.84375"),
            (
                Decimal("35.4483046875"),
                Decimal("29.8125"),
                Decimal("4.96875"),
            ),
        ),
        "MgO": (
            Decimal("25.06344605475040257648953301"),
            (
                Decimal("33.38075062801932367149758454"),
                Decimal("27.69510789049919484702093398"),
                Decimal("2.631661835748792270531400963"),
            ),
        ),
    }
    expected_ranges = {
        "CaO": (
            (
                Decimal("24.46153846153846153846153846"),
                Decimal("25.23809523809523809523809524"),
            ),
            (
                (Decimal("34.74907142857142857142857143"), Decimal("36.12602307692307692307692308")),
                (Decimal("29.02380952380952380952380953"), Decimal("30.57692307692307692307692308")),
                (Decimal("3.785714285714285714285714284"), Decimal("6.115384615384615384615384614")),
            ),
        ),
        "MgO": (
            (
                Decimal("19.49665071770334928229665072"),
                Decimal("30.73886178861788617886178862"),
            ),
            (
                (Decimal("25.87696770731707317073170731"), Decimal("41.06053770334928229665071771")),
                (Decimal("21.36785365853658536585365854"), Decimal("34.22088357256778309409888357")),
                (Decimal("1.490780487804878048780487802"), Decimal("4.070325358851674641148325363")),
            ),
        ),
    }
    for oxide in ("CaO", "MgO"):
        fusion = janaf_fusion_energy(oxide, Decimal("2000"))
        assert fusion.source_sha256 == expected_source_hashes[oxide]
        entropy, gibbs = expected_nominals[oxide]
        entropy_band, gibbs_bands = expected_ranges[oxide]
        temperatures = (Decimal("1773.15"), Decimal("2000"), Decimal("3000"))
        for temperature, gibbs_value, gibbs_band in zip(
            temperatures, gibbs, gibbs_bands, strict=True
        ):
            estimate = janaf_fusion_energy(oxide, temperature)
            diagnostic = estimate.uncertainty_diagnostic
            assert f"dS_fus=dfusH/T_fus={entropy} J/(mol K)" in diagnostic
            assert f"dG_fus(T={temperature})={gibbs_value} kJ/mol" in diagnostic
            assert (
                f"dS_fus_band=[{entropy_band[0]},{entropy_band[1]}] J/(mol K); "
                f"complete={'False' if oxide == 'CaO' else 'True'}"
            ) in diagnostic
            assert (
                f"dG_fus_band(T={temperature})=[{gibbs_band[0]},{gibbs_band[1]}] "
                f"kJ/mol; complete={'False' if oxide == 'CaO' else 'True'}"
            ) in diagnostic


def test_reference_formation_gibbs_reader_refuses_a_missing_grid_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_loader = janaf_reference.load_table_document
    source_document = original_loader(
        janaf_reference.TABLES_DIR / "C-093.yaml"
    )
    source_digest = source_document["extraction"]["source_sha256"]
    missing_node_table = {
        "extraction": {"source_sha256": source_digest},
        "table": {
            "table_id": "C-093",
            "units_as_published": {"formation_gibbs_energy": "kJ mol^-1"},
            "values": [
                {
                    "temperature": {"as_published": "100"},
                    "formation_gibbs_energy": {
                        "as_published": "-10",
                        "value": "-10",
                    },
                },
                {
                    "temperature": {"as_published": "200"},
                    "formation_gibbs_energy": {
                        "as_published": None,
                        "value": None,
                    },
                },
                {
                    "temperature": {"as_published": "300"},
                    "formation_gibbs_energy": {
                        "as_published": "-30",
                        "value": "-30",
                    },
                },
            ],
        },
    }
    monkeypatch.setattr(
        janaf_reference,
        "load_table_document",
        lambda path: (
            missing_node_table
            if path.name == "C-093.yaml"
            else original_loader(path)
        ),
    )
    janaf_reference._compiled_table_by_id.cache_clear()
    janaf_reference._formation_gibbs_rows_kj_per_mol.cache_clear()
    try:
        with pytest.raises(ValueError, match=r"missing grid node 200 K"):
            janaf_reference._formation_gibbs_energy_kj_per_mol_at("C-093", 150)
    finally:
        janaf_reference._formation_gibbs_rows_kj_per_mol.cache_clear()
