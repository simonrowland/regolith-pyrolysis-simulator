"""Source-owned declarations for narrowly scoped reader behaviour."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from simulator.battery.enums import NoticeKind, Phase, Quantity
from simulator.battery.records import Notice, StatedDefault, as_decimal
from simulator.reference_data.robie_hemingway_fisher_1978_usgs_b1452_loader import (
    SOURCE_ID as B1452_SOURCE_ID,
)
from simulator.reference_data.robie_waldbaum_1968_usgs_b1259_loader import (
    SOURCE_ID as B1259_SOURCE_ID,
)
from simulator.source_ids import (
    FEDKIN_SOURCE_ID,
    HASHIMOTO_SOURCE_ID,
    INOUE_SUITO_SULFUR_SOURCE_ID,
    INOUE_SUITO_VANADIUM_SOURCE_ID,
    RICHTER_CAI_SOURCE_ID,
    RYS_SOURCE_ID,
    SCHAEFER_FEGLEY_SOURCE_ID,
    SF04_WORKBOOK_SOURCE_ID,
    SOSSI_FEGLEY_SOURCE_ID,
    SOSSI_SOURCE_ID,
)
from simulator.physical_constants import ATM_PA_DECIMAL, BAR_PA_DECIMAL


@dataclass(frozen=True)
class SourceRule:
    value: bool | Decimal | Phase | str | Callable[..., Any]
    reason: str
    # Page anchor and the scored citation. Empty means the reader attaches
    # neither; a pressure override without them must not keep a hardcoded page.
    locator: tuple[tuple[str, str | int], ...] = ()
    notice: str | None = None


@dataclass(frozen=True)
class QuantityLabelMapping:
    """A source's own quantity label restated as a standard quantity."""

    updates: Mapping[str, Any] = field(default_factory=dict)
    apparent_gas: str | None = None
    stated_default: StatedDefault | None = None


BEYER_1980_SOURCE_ID = "beyer-brown-ferrante-1980-kalo2-thermodynamics"
DISTIN_SOURCE_ID = "distin-1971-ferrous-silicate-melts"
HASHIMOTO_RESIDUE_PREDICTOR = "hashimoto"
SOSSI_RESIDUE_PREDICTOR = "sossi"
LANGMUIR_RESIDUE_PREDICTOR = "langmuir"
NEUMAN_2026_SOURCE_ID = "neuman-2026-levitation-k-isotopes"
ZHANG_2021_SOURCE_ID = "zhang-2021-acsesc-si"
RICHTER_RESIDUE_PREDICTOR = "richter_cai"
MAVROGENES_SOURCE_ID = "mavrogenes-oneill-1999-sulfide-solubility-mafic-magmas"
POWELL_1971_SOURCE_ID = "powell-1971-alkali-sulfate-metasilicate-vapour"
KEMS_137_SOURCE_ID = "kems-137-bischof-2023"
B677_SOURCE_ID = "pankratz-1984-usbm-b677"
B592_SOURCE_ID = "kelley-king-1961-usbm-b592"
B2131_SOURCE_ID = "robie-hemingway-1995-usgs-b2131"
B689_SOURCE_ID = "pankratz-1987-usbm-b689"
B696_SOURCE_ID = "pankratz-1994-usbm-b696"
ELIEZER_HOWALD_1978_SOURCE_ID = (
    "eliezer-howald-1978-potassium-silicate-vapor-pressure"
)


def _b1259_element_reference_resolver(
    element: str, temperature_K: Decimal, product_formula: str | None
) -> tuple[bool, Any | None]:
    del product_formula
    from simulator.battery.generators.usgs_b1259 import _element_reference_species

    reference = _element_reference_species(element, temperature_K)
    return True, None if reference is None else reference[0]


def _b1452_element_reference_resolver(
    element: str, temperature_K: Decimal, product_formula: str | None
) -> tuple[bool, Any | None]:
    del temperature_K, product_formula
    from simulator.battery.generators.usgs_b1452 import _element_reference_species

    return True, _element_reference_species(element)


def _b677_formation_reactant_resolver(
    element: str, product_formula: str, temperature_K: Decimal
) -> Any | None:
    from simulator.battery.migrate import _b677_formation_reactant

    return _b677_formation_reactant(
        element, product_formula or element, temperature_K
    )


def _b677_element_reference_resolver(
    element: str, temperature_K: Decimal, product_formula: str | None
) -> tuple[bool, Any | None]:
    reactant = _b677_formation_reactant_resolver(
        element, product_formula or element, temperature_K
    )
    if reactant is None:
        return False, None
    if reactant.unresolved or reactant.species is None:
        return True, None
    return True, reactant.species


def _powell_1971_label_mapping(
    values: Mapping[str, Any], formula: str
) -> QuantityLabelMapping:
    gas = values.get("assumed_vapour_species")
    mass = values.get("assumed_vapour_molecular_weight_g_mol")
    if not (
        values.get("quantity") == "apparent_knudsen_pressure_assumed_mw"
        and (gas or mass)
        and "apparent_pressure_torr" in values
    ):
        return QuantityLabelMapping()
    # P′ is the author's single-gas equivalent of the measured flux.
    apparent_gas = gas or f"{formula}(g)"
    return QuantityLabelMapping(
        updates={
            "quantity": Quantity.P_PARTIAL.value,
            "gas_species": apparent_gas,
            "P": values["apparent_pressure_torr"],
        },
        apparent_gas=apparent_gas,
        stated_default=StatedDefault(
            axis="vapour_species",
            assumed_value=apparent_gas,
            original_reason="Apparent Knudsen P′ is not a measured partial pressure",
            basis=(
                f"Powell single-gas weight-loss reduction ({mass} g/mol)"
                if mass else "Powell assumed vapour species"
            ),
        ),
    )


def _beyer_1980_label_mapping(
    values: Mapping[str, Any], formula: str
) -> QuantityLabelMapping:
    del formula
    if values.get("quantity") == "entropy_increment_from_S0":
        return QuantityLabelMapping(
            updates={"quantity": Quantity.S.value},
            stated_default=StatedDefault(
                axis="entropy_reference",
                assumed_value="S(0) = 0 J/mol/K",
                original_reason="Table 3 prints S(T) − S(0)",
                basis="Third law for ordered crystalline KAlO2 (JANAF convention)",
            ),
        )
    if values.get("quantity") != "enthalpy_increment_from_H0":
        return QuantityLabelMapping()
    # Rebase the same Table 3 column before the usual J/mol conversion.
    points = values["points"]
    reference = Decimal("298.15")
    anchors = [p for p in points if as_decimal(p["T_K"]) == reference]
    if len(anchors) != 1:
        return QuantityLabelMapping()
    anchor = as_decimal(anchors[0]["value"])
    return QuantityLabelMapping(
        updates={
            "quantity": Quantity.H_MINUS_H298.value,
            "reference_temperature_K": str(reference),
            "points": [
                dict(p, value=str(as_decimal(p["value"]) - anchor)) for p in points
            ],
            "derivation": {
                **values["derivation"],
                "relation": (
                    f"{values['derivation']['relation']} Subtract Table 3 "
                    f"H({reference} K) − H(0) = {anchor} J/mol from H(T) − H(0)."
                ),
            },
        }
    )


GAS_RATIO_MISPRINT = Notice(
    kind=NoticeKind.PROBABLE_SOURCE_MISPRINT,
    affected_quantities=(Quantity.VALENCE_RATIO,),
    origin="banya-chiba-hikosaka-1980-feto-binary-solid-iron::bch80_t1_c_b_6_valence_ratio",
    reason=(
        "Suspected misprint, p. 1485 Table 1 heat C B-6. Retained H2O/H2 = 9.761. "
        "This gives log10(fO2/bar) 2.216 dex higher than 0.761 would give at "
        "the reported FeO activity of 0.869."
    ),
)


SOURCE_DECLARATIONS: dict[str, dict[str, SourceRule]] = {
    POWELL_1971_SOURCE_ID: {
        "quantity_label_mapping": SourceRule(
            _powell_1971_label_mapping,
            "Powell (1971) reduces weight loss to an apparent pressure of one assumed gas",
        ),
    },
    BEYER_1980_SOURCE_ID: {
        "quantity_label_mapping": SourceRule(
            _beyer_1980_label_mapping,
            "Beyer, Brown & Ferrante (1980) Table 3 prints increments from 0 K",
        ),
    },
    ELIEZER_HOWALD_1978_SOURCE_ID: {
        "liquid_silica_activity_reference_default": SourceRule(
            True,
            "Eliezer & Howald (1978), page 1023 activity rows and Table III's "
            "SiO2(l) thermodynamic data; the activity standard state is not "
            "separately stated, so d-460 uses a Raoultian pure-liquid default.",
        ),
    },
    SF04_WORKBOOK_SOURCE_ID: {
        "sf04_workbook": SourceRule(
            True,
            "The SF04 companion workbook contains model inputs, not independent observations",
        ),
    },
    DISTIN_SOURCE_ID: {
        "distin_fe_metal_saturation": SourceRule(
            True,
            "Distin's FeO activity rows require the reported Fe-metal-saturated condition",
        ),
    },
    HASHIMOTO_SOURCE_ID: {
        "residue_predictor": SourceRule(
            HASHIMOTO_RESIDUE_PREDICTOR, "Hashimoto residue inventory prediction"
        ),
        "residue_component_phase": SourceRule(
            Phase.L,
            "Hashimoto Table 3 identifies the recovered spherule as the run-end silicate melt",
        ),
    },
    RICHTER_CAI_SOURCE_ID: {
        "residue_predictor": SourceRule(
            RICHTER_RESIDUE_PREDICTOR,
            "Richter Table 1 residue oxides use the existing mass-loss trajectory",
        ),
    },
    SOSSI_SOURCE_ID: {
        "residue_predictor": SourceRule(
            SOSSI_RESIDUE_PREDICTOR, "Sossi residue inventory prediction"
        ),
        "residue_component_phase": SourceRule(
            Phase.GLASS,
            "Sossi Table 2 reports residue ppm in quenched glass",
        ),
    },
    NEUMAN_2026_SOURCE_ID: {
        "residue_predictor": SourceRule(
            LANGMUIR_RESIDUE_PREDICTOR,
            "Neuman 2026 prints levitation runs with temperature, duration, "
            "fused-bead starting composition, and per-bead starting mass; "
            "residue composition uses the free-evaporation integrator",
        ),
    },
    ZHANG_2021_SOURCE_ID: {
        "residue_predictor": SourceRule(
            LANGMUIR_RESIDUE_PREDICTOR,
            "Zhang 2021 prints vacuum free-evaporation runs with temperature, "
            "duration, initial-glass composition, per-run mass, and initial "
            "exposed area; residue composition uses the free-evaporation integrator",
        ),
    },
    RYS_SOURCE_ID: {
        "oxygen_measurement_status_required": SourceRule(
            True,
            "Ryś pO2 may be calculated from congruent effusion; only independently measured oxygen is eligible",
        ),
    },
    INOUE_SUITO_SULFUR_SOURCE_ID: {
        "static_co_partial_pressure_Pa": SourceRule(
            ATM_PA_DECIMAL,
            "Inoue & Suito (1982), PDF p. 5 / published p. 518, Eq. 14: "
            "the mixed potential is C-CO-dominant with P_CO=1 atm",
            locator=(
                ("page", 5),
                ("published_page", 518),
                ("paragraph", "mixed oxygen potential; C-CO-dominant statement"),
                ("equation", "14"),
            ),
            notice=(
                "fo2_mixed_c_co_si_sio2_potential_c_co_dominant "
                "(Inoue & Suito 1982 p. 518; PDF p. 5, right-column "
                "paragraph and Eq. 14)"
            ),
        ),
    },
    INOUE_SUITO_VANADIUM_SOURCE_ID: {
        "static_oxygen_partial_pressure_Pa": SourceRule(
            ATM_PA_DECIMAL * Decimal("10") ** Decimal("-8.5"),
            "Inoue & Suito (1982), PDF p. 6 / published p. 710, section IV.3: "
            "the present experiments print pO2=10^-8 to 10^-9 atm without "
            "sample-specific points; use their geometric midpoint 10^-8.5 atm "
            "as the flagged engine condition (input band +/-0.5 dex)",
            locator=(
                ("page", 6),
                ("published_page", 710),
                ("section", "IV.3 Vanadium Ions and Redox Equilibrium"),
            ),
        ),
    },
    MAVROGENES_SOURCE_ID: {
        "relative_oxygen_notice": SourceRule(
            "delta_iw_activity_corrected_gamma_model=Holzheid1997_FeO_gamma_1.7; "
            "source definition: log fO2 = -ΔG°(11)/22.3RT + "
            "2 log a_FeO^silicate - 2 log a_Fe^metal; a_FeO=1.7 X_FeO",
            "Mavrogenes & O'Neill (1999), Eq. 12 and Table 2 footnote",
        ),
    },
    KEMS_137_SOURCE_ID: {
        "relative_oxygen_notice": SourceRule(
            "delta_iw_reference=iron_wustite_buffer; source definition: "
            "log(fO2) range ΔIW+1.5 to ΔIW+2.5 "
            "(IW = iron-wüstite buffer)",
            "Bischof et al. (2023), abstract",
        ),
        "printed_oxygen_requires_calibration": SourceRule(
            True,
            "Bischof ΔIW has no cited buffer calibration; no fO2_Pa assigned",
        ),
    },
    FEDKIN_SOURCE_ID: {
        "calibration_kind": SourceRule(
            "literature correlation", "Calibration report classification for Fedkin (2006)"
        ),
        "calibration_kind_override": SourceRule(
            "derived measurement", "Calibration report override for Fedkin (2006)"
        ),
    },
    SCHAEFER_FEGLEY_SOURCE_ID: {
        "calibration_kind": SourceRule(
            "literature correlation", "Calibration report classification for Schaefer & Fegley (2004)"
        ),
    },
    SOSSI_FEGLEY_SOURCE_ID: {
        "calibration_kind": SourceRule(
            "literature correlation", "Calibration report classification for Sossi & Fegley (2018)"
        ),
    },
    B677_SOURCE_ID: {
        "element_reference_resolver": SourceRule(
            _b677_element_reference_resolver,
            "Pankratz (1984), USBM Bulletin 677 element-reference tables",
        ),
        "formation_reactant_resolver": SourceRule(
            _b677_formation_reactant_resolver,
            "Pankratz (1984), USBM Bulletin 677 formation reactants",
        ),
        "printed_basis_protocol": SourceRule(
            "b677",
            "Pankratz (1984), USBM Bulletin 677",
        ),
        "compilation_formation_pressure": SourceRule(ATM_PA_DECIMAL, "1 atm"),
        "compilation_formation_basis": SourceRule(
            True,
            "pankratz-1984-usbm-b677-p001-p040.md:175-179 prints Δ as formation from "
            "the elements in their standard stable states; the MgO(c) example is "
            "Mg(c)+0.5 O2(g)=MgO(c), one mole of MgO, not per mole of O2. :677 the "
            "standard state is the pure stable element or compound at 1 atm, and for "
            "gases an ideally behaving gas at 1 atm. :130 1 atm = 101325 pascals; "
            ":137 mol = gram formula weight. The element phase changes with temperature "
            "and the extracted table prints only the product. Where this bulletin prints "
            "an element table, that table supplies the reference phase at T; otherwise "
            "the phase is the Chase 1998 schedule at 1 atm.",
        ),
        "ideal_gas_enthalpy_zero": SourceRule(
            True,
            "B677 ideal-gas tables define H298 against that gas when the record heading and zero cell say ideal gas",
        ),
    },
    B592_SOURCE_ID: {
        "printed_basis_protocol": SourceRule(
            "b592",
            "Kelley & King (1961), USBM Bulletin 592",
        ),
    },
    B2131_SOURCE_ID: {
        "printed_basis_protocol": SourceRule(
            "b2131",
            "Robie & Hemingway (1995), USGS Bulletin 2131",
        ),
        "compilation_formation_pressure": SourceRule(BAR_PA_DECIMAL, "1 bar"),
        "compilation_formation_basis": SourceRule(
            True,
            "robie-hemingway-1995-usgs-b2131 pdftotext-layout.txt:167-169 prints mol "
            "as identical with the gram formula weight. :170-171 prints "
            "\"One bar = 1OS Pascals\" and the standard atmosphere equal to "
            "101325 Pascals. :187-188 the Gibbs energy of formation from the elements "
            "in their reference states is in J per mol, and Kr is the equilibrium "
            "constant of formation. :313-315 the reference states for ΔfG and log Kr "
            "are the elements in their standard states at 1 bar. "
            "pdftotext-layout.txt:340-341 prints the reference pressure adopted for "
            "these tables as 1 bar, that is 1OS Pascals. "
            "The table prints no element reference-state schedule, so the reference "
            "phase at T is the Chase 1998 schedule at the cited 1 bar.",
        ),
    },
    "janaf": {
        "compilation_family": SourceRule("janaf", "JANAF compilation"),
    },
    "janaf-4th": {
        "compilation_family": SourceRule("janaf", "JANAF compilation"),
    },
    B1259_SOURCE_ID: {
        "element_reference_resolver": SourceRule(
            _b1259_element_reference_resolver,
            "Robie & Waldbaum (1968), USGS Bulletin 1259 element-reference schedule",
        ),
        "element_reference_phase_protocol": SourceRule(
            "b1259", "USGS Bulletin 1259 element-reference phase records"
        ),
        "reference_enthalpy_zero_protocol": SourceRule(
            "b1259", "USGS Bulletin 1259 reference enthalpy zero records"
        ),
    },
    B1452_SOURCE_ID: {
        "element_reference_resolver": SourceRule(
            _b1452_element_reference_resolver,
            "Robie, Hemingway & Fisher (1978), USGS Bulletin 1452 element references",
        ),
        "reference_enthalpy_zero_protocol": SourceRule(
            "b1452", "USGS Bulletin 1452 reference enthalpy zero records"
        ),
    },
    "nist-janaf-4th": {
        "compilation_family": SourceRule("janaf", "JANAF compilation"),
        "nasa_cea_table_id": SourceRule(
            True,
            "NIST-JANAF observation locators name the NASA CEA comparison table",
        ),
        "janaf_phase_table_id": SourceRule(
            True,
            "NIST-JANAF observation locators bind the source phase table",
        ),
        "reaction_decimal_subscripts": SourceRule(
            True,
            "JANAF decimal subscripts are not dotted hydrate notation",
        ),
    },
    B689_SOURCE_ID: {
        "compilation_formation_pressure": SourceRule(ATM_PA_DECIMAL, "1 atm"),
        "compilation_formation_basis": SourceRule(
            True,
            "pankratz-1987-usbm-b689 page-0003 source_heading_raw prints "
            "[Formation: Ag(c) + S(c,1) = AgS(g)] with a combined element phase and "
            "no transition temperature. The bulletin standard pressure is 1 atm = "
            "101325 Pa. The element phase at T is the Chase 1998 schedule at that "
            "pressure.",
        ),
    },
    B696_SOURCE_ID: {
        "compilation_formation_pressure": SourceRule(ATM_PA_DECIMAL, "1 atm"),
        "compilation_formation_basis": SourceRule(
            True,
            "pankratz-1994-usbm-b696 monoxide tables follow the Bulletin 689 heading "
            "and print a combined element phase with no transition temperature. "
            "The standard pressure is 1 atm = 101325 Pa. The element phase at T is "
            "the Chase 1998 schedule at that pressure.",
        ),
    },
}


def compilation_formation_pressure(source_id: str) -> tuple[Decimal, str]:
    rule = SOURCE_DECLARATIONS.get(source_id, {}).get(
        "compilation_formation_pressure"
    )
    if rule is None:
        return ATM_PA_DECIMAL, "1 atm"
    if not isinstance(rule.value, Decimal):
        raise TypeError(f"{source_id}: compilation formation pressure is not Decimal")
    return rule.value, rule.reason


def compilation_formation_basis_reason(source_id: str) -> str:
    rule = SOURCE_DECLARATIONS.get(source_id, {}).get(
        "compilation_formation_basis"
    )
    if rule is not None:
        return rule.reason
    return SOURCE_DECLARATIONS[B696_SOURCE_ID]["compilation_formation_basis"].reason


def source_rule_enabled(source_id: str | None, key: str) -> bool:
    rule = SOURCE_DECLARATIONS.get(source_id or "", {}).get(key)
    return rule is not None and rule.value is True


def declared_static_co_partial_pressure(source_id: str | None) -> Decimal | None:
    rule = SOURCE_DECLARATIONS.get(source_id or "", {}).get(
        "static_co_partial_pressure_Pa"
    )
    if rule is None:
        return None
    if not isinstance(rule.value, Decimal):
        raise TypeError(f"{source_id}: static CO partial pressure is not Decimal")
    return rule.value


def declared_static_oxygen_partial_pressure(
    source_id: str | None,
) -> tuple[Decimal, str] | None:
    rule = SOURCE_DECLARATIONS.get(source_id or "", {}).get(
        "static_oxygen_partial_pressure_Pa"
    )
    if rule is None:
        return None
    if not isinstance(rule.value, Decimal):
        raise TypeError(f"{source_id}: static oxygen partial pressure is not Decimal")
    return rule.value, rule.reason


def declared_quantity_label_mapping(
    source_id: str | None, values: Mapping[str, Any], formula: str
) -> QuantityLabelMapping:
    rule = SOURCE_DECLARATIONS.get(source_id or "", {}).get("quantity_label_mapping")
    if rule is None:
        return QuantityLabelMapping()
    if not callable(rule.value):
        raise TypeError(f"{source_id}: quantity label mapping is not callable")
    return rule.value(values, formula)


def declared_residue_predictor(source_id: str | None) -> str | None:
    rule = SOURCE_DECLARATIONS.get(source_id or "", {}).get("residue_predictor")
    return rule.value if rule is not None and isinstance(rule.value, str) else None


def calibration_kinds_for_source(
    source_id: str | None,
) -> tuple[str | None, str | None]:
    """Return the declared calibration kind and its later derived-kind override."""
    rules = SOURCE_DECLARATIONS.get(source_id or "", {})
    kind = rules.get("calibration_kind")
    override = rules.get("calibration_kind_override")
    return (
        None if kind is None else str(kind.value),
        None if override is None else str(override.value),
    )
