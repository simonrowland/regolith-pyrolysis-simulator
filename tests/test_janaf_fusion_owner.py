"""Numeric parity pins committed before moving the shared JANAF owner."""

from decimal import Decimal

import pytest

from simulator.battery.generators.janaf import janaf_fusion_energy


@pytest.mark.parametrize(
    ("oxide", "delta_g", "crossing", "solid", "liquid"),
    [
        ("CaO", "35.0056220", "3200.0", "Ca-027", "Ca-028"),
        ("Al2O3", "22.4611725", "2326.528497409326424870466321", "Al-096", "Al-100"),
        ("MgO", "30.6109325", "3104.968203497615262321144674", "Mg-008", "Mg-009"),
        ("SiO2", "0.905994", "1994.469026548672566371681416", "O-035", "O-038"),
    ],
)
def test_existing_fusion_owner_numeric_identity(oxide, delta_g, crossing, solid, liquid):
    # Refactor parity only: exact Decimal outputs captured at 8e9bd1c9f.
    fusion = janaf_fusion_energy(oxide, Decimal("1773.15"))
    assert str(fusion.delta_g_fus_kJ_per_mol) == delta_g
    assert str(fusion.melting_temperature_K) == crossing
    assert (fusion.crystal_table, fusion.liquid_table) == (solid, liquid)


def test_chromia_fusion_matches_printed_janaf_1800_k_rows():
    # Chase 1998, Cr-014/Cr-015, delta-f G column at 1800 K:
    # crystal -666.534, liquid -628.733 kJ/mol. Independent source anchor.
    assert janaf_fusion_energy("Cr2O3", Decimal("1800")).delta_g_fus_kJ_per_mol == Decimal("37.801")


def test_sio2_accepted_melting_anchor_matches_o038_page():
    """Chase 1998 JANAF O-038 prints the high-cristobalite fusion marker.

    The O-038 high-cristobalite -> liquid marker is 1996 +/- 5 K; the owner
    carries that printed point and half-width on JANAFFusionEnergy.
    """
    fusion = janaf_fusion_energy("SiO2", Decimal("1996"))

    # Re-derived from the O-038 high-cristobalite -> liquid marker: its printed
    # nominal temperature is 1996 K and its printed uncertainty is +/- 5 K.
    assert fusion.accepted_melting_temperature_K == Decimal("1996")
    assert fusion.accepted_melting_temperature_uncertainty_K == Decimal("5")


def test_sio2_quartz_pair_uses_its_accepted_melting_anchor():
    from simulator.reference_data.janaf import _janaf_fusion_energy_for_pair

    fusion = _janaf_fusion_energy_for_pair(
        "SiO2", "O-037", "O-038", Decimal("1500")
    )

    # JANAF O-038's 1696.000 "II <--> LIQUID" marker selects this pair's
    # metastable anchor. O-037 p. 37 (folio 1753) prints 1696 +/- 50 K and
    # Δ_fus H°=7.699 +/- 0.8 kJ/mol for high quartz -> liquid; O-038 repeats
    # the metastable 1696 +/- 50 K marker. The pair's dS uncertainty is
    # 0.8*1000/1696 = 0.471698113207547... J/(mol K). At 1500 K,
    # σ_dG=0.8*(1-1500/1696)=0.092452830188679... kJ/mol.
    assert fusion.accepted_melting_temperature_K == Decimal("1696")
    assert fusion.accepted_melting_temperature_uncertainty_K == Decimal("50")
    assert (
        fusion.sigma_delta_g_fus_kJ_per_mol
        == Decimal("0.09245283018867924528301886792")
    )
    assert fusion.uncertainty_locator == (
        37,
        1753,
        "O-037",
        "O-037 p. 37 (folio 1753) high-quartz fusion; printed Δ_fus H°=7.699 +/- 0.8 kJ/mol",
    )
    assert (
        "O-037 p. 37 (folio 1753) high-quartz fusion; printed Δ_fus H°=7.699 +/- 0.8 kJ/mol"
        in fusion.uncertainty_diagnostic
    )
    assert (
        "O-037 p. 37 (folio 1753) high-quartz fusion; printed Δ_fus H°=7.699 +/- 0.8 kJ/mol"
        in fusion.band_diagnostic
    )
    assert (
        fusion.delta_s_fus_uncertainty_J_per_mol_K
        == Decimal("0.4716981132075471698113207547")
    )
    assert "dS_fus_sigma=0.4716981132075471698113207547 J/(mol K)" in (
        fusion.uncertainty_diagnostic
    )

    at_accepted_anchor = _janaf_fusion_energy_for_pair(
        "SiO2", "O-037", "O-038", Decimal("1696")
    )
    # dS=dH/T_fus makes the propagated dG uncertainty zero at nominal T_fus.
    assert at_accepted_anchor.sigma_delta_g_fus_kJ_per_mol == Decimal("0")


@pytest.mark.parametrize(
    ("oxide", "solid_table", "liquid_table", "temperature", "source_table", "printed"),
    (
        ("SiO2", "O-037", "O-038", "1500", "O-037", "0.8"),
        ("MgO", "Mg-008", "Mg-009", "1873", "Mg-009", "16.7"),
    ),
)
def test_conversion_sigma_confidence_flag_records_janaf_default(
    oxide, solid_table, liquid_table, temperature, source_table, printed
):
    from simulator.reference_data.janaf import (
        _fusion_conversion_uncertainty_for_pairs,
        _janaf_fusion_energy_for_pair,
    )

    fusion = _janaf_fusion_energy_for_pair(
        oxide, solid_table, liquid_table, Decimal(temperature)
    )
    conversion = _fusion_conversion_uncertainty_for_pairs((fusion,))

    assert len(conversion.confidence_flags) == 1
    flag = conversion.confidence_flags[0]
    assert flag.reason == "conversion_sigma_confidence_unstated"
    assert flag.janaf_table_id == source_table
    assert flag.printed_uncertainty_kJ_per_mol == Decimal(printed)
    assert flag.reading == "1sigma_default"
    assert flag.verdict_stable_if_half_sigma is None


@pytest.mark.parametrize(
    ("oxide", "solid_table", "liquid_table", "temperature"),
    (
        ("CaO", "Ca-027", "Ca-028", "1873"),
        ("SiO2", "O-035", "O-038", "1500"),
    ),
)
def test_conversion_sigma_confidence_flag_requires_printed_fusion_width(
    oxide, solid_table, liquid_table, temperature
):
    from simulator.reference_data.janaf import (
        _fusion_conversion_uncertainty_for_pairs,
        _janaf_fusion_energy_for_pair,
    )

    fusion = _janaf_fusion_energy_for_pair(
        oxide, solid_table, liquid_table, Decimal(temperature)
    )
    conversion = _fusion_conversion_uncertainty_for_pairs((fusion,))

    assert conversion.confidence_flags == ()


@pytest.mark.parametrize("oxide", ["FeO", "Cr2O3", "TiO2", "Al2O3", "SiO2(II)"])
def test_fusion_correction_vanishes_at_its_table_crossing(oxide):
    fusion = janaf_fusion_energy(oxide, Decimal("1773.15"))
    at_crossing = janaf_fusion_energy(oxide, fusion.melting_temperature_K)
    assert abs(at_crossing.delta_g_fus_kJ_per_mol) < Decimal("1e-20")
