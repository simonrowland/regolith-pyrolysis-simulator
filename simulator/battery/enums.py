"""Closed tokens for the empirical battery schema (v2.1).

Ambiguity resolutions (simplest-correct; not owner questions):
- Rail IDs are the nine owner-bound tokens from SCHEMA-PROPOSAL-v2.1
  guard_09_05, stored as Residual.rail. Mandate §Prediction posture names
  the same nine. The owner ratified ``residue_composition`` as the ninth
  rail on 2026-10-01.
- Reference-state *convention* tokens reuse the catalog's
  ``raoultian_pure_endmember`` and extend with ``henrian_solid``,
  ``henrian_liquid``, ``hypothetical_1wt_pct``. ``single_cation_oxide`` is
  never a convention (it is a component_id / component_basis). Endmember
  phase remains a separate axis on Species.
- Quantity tokens are the v2.1 ``quantity_units`` storage enum. Aliases are
  resolved before validation, not additional quantities.
- Evidence classes are the ten closed origin classes in v2.1. Mapping from
  extract ``method_class`` is a later migration chunk.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType

from simulator.backend_names import (
    PROPRIETARY_ENGINE_NAME,
    PROPRIETARY_ENGINE_REFUSAL_CODE,
    ProprietaryEngineRefusal,
    is_proprietary_engine,
    refuse_proprietary_engine_use as _refuse_proprietary_engine_use,
)
from simulator.state_types import StateTag


class Engine(StrEnum):
    """Closed first-class engine tokens. Not derived from resolve_backend."""

    INTERNAL_ANALYTICAL = "internal-analytical"
    NASA_CEA_9 = "nasa_cea_9"
    ELLINGHAM = "ellingham"
    ANTOINE_SIDECAR = "antoine_sidecar"
    CATALOG_EVALUATOR = "catalog_evaluator"
    ALPHAMELTS = "alphamelts"
    THERMOENGINE = "thermoengine"
    VAPOROCK = "vaporock"
    MAGEMIN = "magemin"
    OPENIMCC = "openimcc"
    PROPRIETARY_REMOTE = PROPRIETARY_ENGINE_NAME

    @property
    def proprietary(self) -> bool:
        """Whether this engine's outputs require the aggregate-only route."""

        return is_proprietary_engine(self)


class Fo2Mode(StrEnum):
    ENGINE_INTRINSIC = "engine_intrinsic"
    SHARED_LADDER = "shared_ladder"


class PolymorphRejectionKind(StrEnum):
    OMITTED = "omitted"
    UNRECOGNISED = "unrecognised"
    CONTRADICTS_FORMULA = "contradicts_formula"


class Rail(StrEnum):
    """Owner-bound residual reporting rails."""

    VAPOUR = "vapour"
    MELT_ACTIVITY = "melt_activity"
    THERMOCHEMISTRY = "thermochemistry"
    SIO_EVOLUTION = "SiO_evolution"
    PYROLYSIS_YIELD = "pyrolysis_yield"
    WALL_DEPOSITION = "wall_deposition"
    REDOX = "redox"
    ALKALI_SHUTTLE = "alkali_shuttle"
    RESIDUE_COMPOSITION = "residue_composition"


class Quantity(StrEnum):
    """Complete v2.1 storage enum; equilibrium composition preserves the printed gas or condensed phase basis."""

    P_SAT = "p_sat"
    P_PARTIAL = "p_partial"
    FUGACITY = "fugacity"
    P_REFERENCE = "p_reference"
    LOG10_KF = "log10_Kf"
    LOG10_K_REACTION = "log10_K_reaction"
    LOG10_K_STAR = "log10_K_star"
    ACTIVITY = "activity"
    ACTIVITY_COEFFICIENT = "activity_coefficient"
    ACTIVITY_COEFFICIENT_TEMPERATURE_FIT = "activity_coefficient_temperature_fit"
    EVAPORATION_COEFFICIENT_ALPHA = "evaporation_coefficient_alpha"
    MASS_LOSS_FRACTION = "mass_loss_fraction"
    MASS_LOSS_FRACTION_VS_T = "mass_loss_fraction_vs_T"
    MASS_LOSS_AREAL_DENSITY = "mass_loss_areal_density"
    YIELD_FRACTION = "yield_fraction"
    O2_YIELD = "o2_yield"
    FE3_FE2_RATIO = "fe3_fe2_ratio"
    VALENCE_RATIO = "valence_ratio"
    ION_INTENSITY_RATIO = "ion_intensity_ratio"
    DELTA_FH = "delta_fH"
    DELTA_FG = "delta_fG"
    H_MINUS_H298 = "H_minus_H298"
    ENTHALPY_OF_FUSION = "heat_of_fusion"
    ENTROPY_OF_FUSION = "entropy_of_fusion"
    PARTIAL_MOLAR_ENTHALPY = "partial_molar_enthalpy"
    ENTHALPY_OF_VAPORIZATION_2ND_LAW = "enthalpy_of_vaporization_2nd_law"
    ENTHALPY_OF_VAPORIZATION_3RD_LAW = "enthalpy_of_vaporization_3rd_law"
    CP = "cp"
    S = "S"
    EVAPORATION_RATE = "evaporation_rate"
    MASS_LOSS_RATE = "mass_loss_rate"
    WALL_DEPOSIT_MASS = "wall_deposit_mass"
    WALL_DEPOSIT_AREAL_RATE = "wall_deposit_areal_rate"
    TRANSITION_TEMPERATURE = "transition_temperature"
    VISCOSITY = "viscosity"
    DENSITY = "density"
    ELECTRICAL_CONDUCTIVITY = "electrical_conductivity"
    ISOTOPE_DELTA = "isotope_delta"
    CONDENSATE_COMPOSITION = "condensate_composition"
    LIQUIDUS_COMPOSITION = "liquidus_composition"
    EVOLVED_GAS_YIELD = "evolved_gas_yield"
    ION_INTENSITY = "ion_intensity"
    INTERACTION_PARAMETER = "interaction_parameter"
    RESIDUE_COMPONENT_COMPOSITION = "residue_component_composition"
    ELEMENT_RETENTION_RATIO = "element_retention_ratio"
    EQUILIBRIUM_PHASE_COMPOSITION = "equilibrium_phase_composition"
    DISTRIBUTION_RATIO = "distribution_ratio"
    SULFIDE_CAPACITY = "sulfide_capacity"
    CHLORIDE_CAPACITY = "chloride_capacity"


class ValenceDenominatorKind(StrEnum):
    TOTAL_ELEMENT = "total_element"
    OXIDATION_STATE = "oxidation_state"


class ValenceValueForm(StrEnum):
    FRACTION = "fraction"
    RATIO = "ratio"
    LOG10_RATIO = "log10_ratio"
    AVERAGE_OXIDATION_STATE = "average_oxidation_state"


class ValencePrintedForm(StrEnum):
    MASS_FRACTION_PAIR = "mass_fraction_pair"


class ScalarPrintedForm(StrEnum):
    LOG10 = "log10"
    NEG_LOG10 = "neg_log10"
    LN = "ln"


class EvidenceClass(StrEnum):
    MEASURED_DIRECT = "measured_direct"
    MEASURED_TABULATED = "measured_tabulated"
    MEASURED_REDUCED = "measured_reduced"
    QUOTED_ATTRIBUTED = "quoted_attributed"
    QUOTED_UNATTRIBUTED = "quoted_unattributed"
    MODEL_DERIVED = "model_derived"
    AUTHOR_ESTIMATE = "author_estimate"
    FIGURE_ONLY = "figure_only"
    COMPILATION_ASSESSED = "compilation_assessed"
    ENGINE_PREDICTION = "engine_prediction"


class RawInputStatus(StrEnum):
    NOT_PRINTED = "not_printed"
    # Printed text that does not resolve to a record id or asset. It is kept
    # on the conditional-field issue and the migration queue, not as lineage.
    PRINTED_UNRESOLVED = "printed_unresolved"


class RefusalReason(StrEnum):
    INVALID_SOURCE = "invalid_source"
    UNDERDETERMINED_APPARATUS = "underdetermined_apparatus"
    METHOD_UNKNOWN = "method_unknown"
    EFFUSION_REGIME_UNVERIFIED = "effusion_regime_unverified"
    BACKGROUND_PRESSURE_HIGH = "background_pressure_high"
    BACKGROUND_PRESSURE_INTERVAL_STRADDLES = "background_pressure_interval_straddles"
    IDENTITY_MISMATCH = "identity_mismatch"
    IDENTITY_UNKNOWN = "identity_unknown"
    ELEMENT_REFERENCE_STATE_PHASE_IDENTITY_MISMATCH = (
        "element_reference_state_phase_identity_mismatch"
    )
    INVALID_IDENTITY = "invalid_identity"
    DECISION_RULE_MISSING = "decision_rule_missing"
    METRIC_DOMAIN = "metric_domain"
    UNSUPPORTED = "unsupported"
    PROPRIETARY_ENGINE_EXCLUDED = PROPRIETARY_ENGINE_REFUSAL_CODE
    NOT_PROBED = "not_probed"
    ATTEMPTED_UNAVAILABLE = "attempted_unavailable"
    ADMISSION_NOT_ADMITTED = "admission_not_admitted"
    LINEAGE_UNKNOWN = "lineage_unknown"
    REFERENTIAL_INTEGRITY = "referential_integrity"
    CYCLIC_DERIVATION = "cyclic_derivation"
    REACTION_UNBALANCED = "reaction_unbalanced"
    POLYMORPH_UNRESOLVED = "polymorph_unresolved"
    INAPPLICABLE_AXIS = "inapplicable_axis_supplied"
    RESERVOIR_RULE = "reservoir_rule"
    IDENTITY_INCOMPLETE = "identity_incomplete"
    CONDITIONAL_FIELD = "conditional_field"
    BULK_NOT_LIQUID_COMPOSITION = "bulk_not_liquid_composition"
    OPENIMCC_NOT_IMPORTABLE = "openimcc_not_importable"
    OUTSIDE_SUPPORTED_SPECIES = "outside_supported_species"
    COEFFICIENT_BASIS_MISMATCH = "coefficient_basis_mismatch"
    # SC-458. The engine bulk was built from the phase analysis this row
    # scores. Not a basis mismatch and not an incomplete identity.
    # same_run_initial_analysed_melt uses this reason with detail
    # input_is_same_run_analysed_melt.
    INPUT_COMPOSITION_IS_SCORED_PHASE_ANALYSIS = (
        "input_composition_is_scored_phase_analysis"
    )
    # d-323. A non-input melt observable whose run text does not say the
    # charge was a single melt. Crystal-bearing runs use the crystalline token.
    INPUT_PHASE_ASSEMBLAGE_UNSTATED = "input_phase_assemblage_unstated"
    INPUT_PHASE_ASSEMBLAGE_CRYSTALLINE = "input_phase_assemblage_crystalline"
    # d-325. Printed bulk scored on a phase composition when the engine
    # result is a single liquid. 100% liquid is the engine liquid mass
    # fraction, not a phase name.
    SINGLE_PHASE_BULK_IDENTITY = "single_phase_bulk_identity"
    SINGLE_PHASE_BULK_IDENTITY_ASSEMBLAGE_UNSTATED = (
        "single_phase_bulk_identity_assemblage_unstated"
    )
    ENGINE_DOES_NOT_REPORT_FE_REDOX = "engine_does_not_report_fe_redox"
    ENGINE_DOES_NOT_REPORT_FUSION = "engine_does_not_report_fusion"
    ENGINE_DOES_NOT_REPORT_PHASE_COMPOSITION = (
        "engine_does_not_report_phase_composition"
    )
    ENGINE_DOES_NOT_MODEL_SULFUR = "engine_does_not_model_sulfur"
    ENGINE_DOES_NOT_MODEL_CHLORIDE = "engine_does_not_model_chloride"
    # t-1625. The charge kept elemental metals. This engine's accepted
    # inputs do not include those metals. The metal is not dropped and
    # not rewritten as an oxide.
    ENGINE_CANNOT_ACCEPT_METAL = "engine_cannot_accept_metal"
    CAPACITY_DEFINITION_NOT_IMPLEMENTED = "capacity_definition_not_implemented"
    # Measured oxygen lies outside the Fe2+–Fe3+ oxide span. The observation
    # stays stored; this is the engine-input refusal, not a clip.
    OXYGEN_EXCESS_OUTSIDE_OXIDE_COMPONENT_SPACE = (
        "oxygen_excess_outside_oxide_component_space"
    )


def refuse_proprietary_engine_use(engine: Engine | str, *, mode: str) -> None:
    """Resolve battery tokens and retain their typed refusal reason."""

    try:
        resolved = engine if isinstance(engine, Engine) else Engine(str(engine))
    except ValueError:
        return
    try:
        _refuse_proprietary_engine_use(resolved, mode=mode)
    except ProprietaryEngineRefusal as exc:
        exc.reason = RefusalReason.PROPRIETARY_ENGINE_EXCLUDED
        raise


class CellMaterial(StrEnum):
    """Closed vocabulary for printed Knudsen-cell materials."""

    PT = "Pt"
    IR = "Ir"
    RH = "Rh"
    W = "W"
    MO = "Mo"
    TA = "Ta"
    NB = "Nb"
    RE = "Re"
    NI = "Ni"
    FE = "Fe"
    C_GRAPHITE = "C_graphite"
    AL2O3 = "Al2O3"
    SIO2 = "SiO2"
    MGO = "MgO"
    ZRO2 = "ZrO2"
    Y2O3 = "Y2O3"
    THO2 = "ThO2"
    BEO = "BeO"
    BN = "BN"
    SIC = "SiC"
    OTHER_ALLOY = "other_alloy"
    OTHER = "other"


class BenchAbsenceReason(StrEnum):
    NOT_PUBLISHED = "not_published"
    NOT_NUMERIC = "not_numeric"
    IN_CITED_SOURCE = "in_cited_source"
    ILLEGIBLE = "illegible"
    WOULD_INVENT = "would_invent"
    NOT_APPLICABLE = "not_applicable"


class BenchIdentityBasis(StrEnum):
    DESCRIBED_IN_THIS_WORK = "described_in_this_work"
    CITED_BY_AUTHOR = "cited_by_author"
    INFERRED_FROM_EMBEDDED_EVIDENCE = "inferred_from_embedded_evidence"


class NoticeKind(StrEnum):
    FLOOR_INVERSION = "floor_inversion"
    FALLBACK = "fallback"
    OUT_OF_GAMMA_DOMAIN = "out_of_gamma_domain"
    OUT_OF_CERTIFIED_BAND = "out_of_certified_band"
    DERIVATION_USES_COMPILATION = "derivation_uses_compilation"
    COMPOSITION_PROJECTED = "composition_projected"
    COMPOSITION_BINARY_COMPLEMENT = "composition_binary_complement"
    # Oxide mole fractions from printed element mass percent, when those
    # oxides account for the whole sample. Exact stoichiometry, flagged.
    COMPOSITION_OXIDE_FROM_ELEMENT_MASS_PERCENT = (
        "composition_oxide_from_element_mass_percent"
    )
    TOTAL_IRON_REPORTED_AS_FEO = "total_iron_reported_as_feo"
    PRESSURE_PROVENANCE_UNKNOWN = "pressure_provenance_unknown"
    TOTAL_PRESSURE_AMBIENT_OPEN_FURNACE = "total_pressure_ambient_open_furnace"
    SOURCE_DISAGREEMENT = "source_disagreement"
    # A nonblocking limitation of an engine model or how it is applied. The
    # reason carries detail; it adds no stratum and does not change authority.
    ENGINE_MODEL_CAVEAT = "engine_model_caveat"
    # An input was left out because this row does not take it. The reason
    # says which input and why. Not a blocking qualification.
    INPUT_OMITTED = "input_omitted"
    ARCHIVE_COMPARISON_MEMBER_MISSING = "archive_comparison_member_missing"
    FO2_FRAME_FROM_PRINTED_ATMOSPHERE = "fo2_frame_from_printed_atmosphere"
    COMPARISON_METHOD_CELL_CONSTANT_CANCELS = "comparison_method_cell_constant_cancels"
    PROBABLE_SOURCE_MISPRINT = "probable_source_misprint"
    PREDICTION_OUTSIDE_PHYSICAL_RANGE = "prediction_outside_physical_range"
    SOURCE_VALUE_OUTSIDE_PHYSICAL_RANGE = "source_value_outside_physical_range"
    UNVERIFIED_APPARATUS = "unverified_apparatus"
    CELL_MATERIAL_INFERRED = "cell_material_inferred"
    COMPOSITION_FROM_SAMPLE_CATALOG = "composition_from_sample_catalog"
    # t-1593: a named material's cited bulk analysis varies by lot
    # (JSC-1 vs JSC-1A). Advisory. Not a flagged stratum.
    LOT_VARIABILITY = "lot_variability"
    IMCC_COMPLEX_SATURATION = "imcc_complex_saturation"
    REFERENCE_PHASE_BY_CONVENTION = "reference_phase_by_convention"
    # d-460: phase inferred from a melting point when the source leaves it unstated.
    STATED_DEFAULT_CONDENSED_PHASE = "stated_default_condensed_phase"
    # A scoring-time default for an otherwise unresolved identity axis.
    STATED_DEFAULT = "stated_default"
    SPECIES_IDENTIFIED_BY_COMPOSITION = "species-identified-by-composition"
    ISOMER_MISMATCH = "isomer_mismatch"
    ISOMER_SELECTED_BY_FORMULA_ORDER = "isomer_selected_by_formula_order"
    ISOMER_DEFAULT_GROUND_STATE = "isomer_default_ground_state"
    # Extract omitted admission or said pending/pending_validation; d-056 admits by default, not a reviewer decision.
    ADMISSION_DEFAULTED = "admission_defaulted"
    # admission_status carried an evidence label. The reason names the legacy token.
    # Not a flagged stratum and not a reviewer decision.
    ADMISSION_FROM_LEGACY_TOKEN = "admission_from_legacy_token"
    VALIDATION_HARD_ISSUE_LABEL = "validation_hard_issue_label"
    FIGURE_ONLY = "figure_only"
    EVALUATED_FROM_FIT_ON_DECLARED_GRID = "evaluated_from_fit_on_declared_grid"
    APPROXIMATE_VALUE = "approximate_value"
    # The identity pressure is a band. Distinct from APPROXIMATE_VALUE, which
    # is the measured observable. An exact residue wt% must not take that stratum.
    APPROXIMATE_PRESSURE = "approximate_pressure"
    REACTIVE_CELL_NOT_MODELLED = "reactive_cell_not_modelled"
    # Fe3+/sum Fe from measured oxygen, assigning every excess O atom to Fe.
    # The reason lists any other redox-variable element that was printed.
    REDOX_FROM_MEASURED_OXYGEN_FE_ONLY_ASSUMPTION = (
        "redox_from_measured_oxygen_fe_only_assumption"
    )
    # t-1123a: printed point sits between printed liquidus positions; scored as
    # liquid, flagged (all-numeric line only). Reason carries the stated liquidus.
    LIQUIDUS_POSITION_CONTESTED = "liquidus_position_contested"
    QUENCH_ALTERED = "quench_altered"
    QUENCH_OXIDISING = "quench_oxidising"
    # t-1465: a non-finite gbase token in a phase this read did not request.
    # Advisory. The reason is the parser sentence (phase, field, raw token).
    # It is not a flagged stratum and does not void the decision band.
    UNREQUESTED_PHASE_NONFINITE = "unrequested_phase_nonfinite"
    # t-1598: printed vol% or vol-ppm of an ideal gas, stored as a mole fraction.
    IDEAL_GAS_VOLUME_FRACTION_AS_MOLE_FRACTION = (
        "ideal_gas_volume_fraction_as_mole_fraction"
    )
    # t-1597: p_bulk < p_sat(T_wall). The model predicts zero net deposition
    # (net evaporation). The miss against a measured deposit stays scored.
    # Not a flagged stratum.
    UNDERSATURATED_WALL_NET_EVAPORATION = "undersaturated_wall_net_evaporation"
    # t-1619 / d-324. A printed buffer offset was converted with the
    # calibration the paper names. Advisory. Not a flagged stratum.
    BUFFER_RELATIVE_FO2_CONVERTED = "buffer_relative_fo2_converted"
    # The extract did not name a calibration the buffer owner has, so the
    # canonical curve was used. Advisory. Not a flagged stratum.
    BUFFER_CALIBRATION_NOT_PRINTED_CANONICAL_USED = (
        "buffer_calibration_not_printed_canonical_used"
    )
    # The paper says this ΔIW is ideal FeO and metal Fe (or x_FeO/x_Fe).
    # Advisory. Not a flagged stratum. Extrapolation still uses
    # out_of_certified_band, which is the flagged stratum.
    DELTA_IW_FROM_IDEAL_FEO_FE_RATIO = "delta_iw_from_ideal_feo_fe_ratio"
    # d-326: a printed study-level orifice interval. Advisory. The coded
    # p/d regime check uses both ends of the interval. Case 1 carries no
    # value band; a raw-rate reduction puts the propagated dex band on
    # Notice.band. Not a flagged stratum.
    APPARATUS_GEOMETRY_INTERVAL_PRINTED = "apparatus_geometry_interval_printed"
    # t-1624 / d-324 extension. T is past every table and fit that sizes
    # this buffer. The central curve is still evaluated. The band is not a
    # number. Advisory. out_of_certified_band remains the flagged stratum.
    BUFFER_BAND_UNSIZED_BEYOND_ALL_CALIBRATIONS = (
        "buffer_band_unsized_beyond_all_calibrations"
    )


class ReferenceStateConvention(StrEnum):
    """Reference frames used by activity and formation records.

    Premise: FeO follows the Temkin ideal-ionic-solution model. Its expression
    is ``a_FeO = (N_Fe2+)(N_O2-)``: the first factor counts Fe2+ over the
    cation sublattice; the second counts O2- over the anion sublattice,
    including silicate anions. Pure FeO has both fractions equal to one, so
    its activity is one.
    """

    RAOULTIAN_PURE_ENDMEMBER = "raoultian_pure_endmember"
    HENRIAN_SOLID = "henrian_solid"
    HENRIAN_LIQUID = "henrian_liquid"
    HYPOTHETICAL_1WT_PCT = "hypothetical_1wt_pct"
    CONDENSED_ELEMENT_REFERENCE = "condensed_element_reference"
    TEMKIN = "temkin"


class Phase(StrEnum):
    CR = "cr"
    L = "l"
    G = "g"
    AQ = "aq"
    GLASS = "glass"
    SUPERCOOLED_L = "supercooled_l"


class QuenchState(StrEnum):
    ASSERTED_PRESERVED = "asserted_preserved"
    ASSERTED_ALTERED = "asserted_altered"
    NOT_STATED = "not_stated"


class QuenchDirection(StrEnum):
    OXIDISING = "oxidising"


class AssayScope(StrEnum):
    """Material represented by a reported residue analysis."""

    BULK_SAMPLE = "bulk_sample"
    SINGLE_PHASE = "single_phase"
    LOCAL_SPOT = "local_spot"


class PhaseRole(StrEnum):
    """Printed phase role of the observed sample.

    Thermodynamic ``Phase`` cannot separate melt, slag, metal, and matte:
    those are often all liquid. The role is the identity axis.
    """

    MELT = "melt"
    SLAG = "slag"
    GLASS = "glass"
    METAL = "metal"
    MATTE = "matte"


class Polymorph(StrEnum):
    """Closed crystal-type tokens. Compared with formula; never a qualifier alone."""

    ALPHA = "alpha"
    BETA = "beta"
    GAMMA = "gamma"
    DELTA = "delta"
    KAPPA = "kappa"
    I = "i"
    II = "ii"
    III = "iii"
    IV = "iv"
    V = "v"
    ALPHA_DELTA = "alpha_delta"
    BETA_RHOMBOHEDRAL = "beta_rhombohedral"
    QUARTZ = "quartz"
    ALPHA_QUARTZ = "alpha_quartz"
    TRIDYMITE = "tridymite"
    CRISTOBALITE_HIGH = "cristobalite_high"
    CRISTOBALITE_LOW = "cristobalite_low"
    CLINOENSTATITE = "clinoenstatite"
    # B1452 records 0274/0275, printed pp. 300–301, name aragonite.
    ARAGONITE = "aragonite"
    # B1452 record 0003 (p. 28) and records 0379/0380 (pp. 405–406) identify low form.
    KALIOPHILLITE_LOW = "kaliophillite_low"
    # B1452 records 0379-phase-02 (p. 405) and 0380-phase-02 (p. 406) name high form.
    KALIOPHILLITE_HIGH = "kaliophillite_high"
    DIOPSIDE = "diopside"
    ALBITE_HIGH = "albite_high"
    SANIDINE_HIGH = "sanidine_high"
    CORUNDUM = "corundum"
    ANDALUSITE = "andalusite"
    KYANITE = "kyanite"
    SILLIMANITE = "sillimanite"
    MULLITE = "mullite"
    WUSTITE = "wustite"
    PYRRHOTITE = "pyrrhotite"
    TROILITE = "troilite"
    MARCASITE = "marcasite"
    PYRITE = "pyrite"
    HEMATITE = "hematite"
    # JANAF Cr-014 prints "Chromium Oxide" with no mineral qualifier.
    # Eskolaite is that crystal, assigned the way lime and periclase are.
    ESKOLAITE = "eskolaite"
    MAGNETITE = "magnetite"
    ANATASE = "anatase"
    RUTILE = "rutile"
    WHITE = "white"
    RED = "red"
    RED_IV = "red_iv"
    RED_V = "red_v"
    BLACK = "black"
    YELLOW = "yellow"
    ORTHORHOMBIC = "orthorhombic"
    MONOCLINIC = "monoclinic"
    MONOHYDRATE = "monohydrate"
    DIHYDRATE = "dihydrate"
    TRIHYDRATE = "trihydrate"
    TETRAHYDRATE = "tetrahydrate"
    HEMIHEXAHYDRATE = "hemihexahydrate"
    DIASPORE = "diaspore"
    BOEHMITE = "boehmite"
    GIBBSITE = "gibbsite"
    KAOLINITE = "kaolinite"
    PYROPHYLLITE = "pyrophyllite"
    ANORTHITE = "anorthite"
    GEHLENITE = "gehlenite"
    GROSSULAR = "grossular"
    CA_AL_PYROXENE = "ca_al_pyroxene"
    MARGARITE = "margarite"
    PREHNITE = "prehnite"
    ZOISITE = "zoisite"
    WOLLASTONITE = "wollastonite"
    CYCLOWOLLASTONITE = "cyclowollastonite"
    # ThermoEngine pWo. Distinct from cyclowollastonite: that token is the
    # B1544 printed name and does not select pWo.
    PSEUDOWOLLASTONITE = "pseudowollastonite"
    LIME = "lime"
    PERICLASE = "periclase"
    DICKITE = "dickite"
    HALLOYSITE = "halloysite"
    LARNITE = "larnite"
    RANKINITE = "rankinite"
    CALCIUM_OLIVINE = "calcium_olivine"
    BCC = "bcc"
    FORSTERITE = "forsterite"
    ARSENOLITE = "arsenolite"
    CRYSTALLINE = "crystalline"
    # Chase 1998 C-002 is crystal graphite. Diamond is the other carbon allotrope.
    GRAPHITE = "graphite"
    DIAMOND = "diamond"
    REFERENCE = "reference"


class PrintedQualifierKind(StrEnum):
    """What a printed source qualifier actually is. Not a crystal token."""

    CRYSTAL = "crystal"
    ION = "ion"
    ISOMER = "isomer"
    PRESSURE = "pressure"
    NONE = "none"


class PerBasis(StrEnum):
    MOL_SPECIES = "mol_species"
    MOL_O2 = "mol_O2"
    MOL_ATOM = "mol_atom"
    KG = "kg"
    AREA_TIME = "area_time"
    INITIAL_MASS = "initial_mass"
    DIMENSIONLESS = "dimensionless"


class AmountBasis(StrEnum):
    MOL_INVENTORY = "mol_inventory"
    MOLE_FRACTION = "mole_fraction"
    MASS_PERCENT = "mass_percent"
    MOLE_PERCENT = "mole_percent"


class MethodToken(StrEnum):
    KNUDSEN_EFFUSION = "knudsen_effusion"
    STATIC_EQUILIBRIUM = "static_equilibrium"
    LANGMUIR_FREE_EVAPORATION = "langmuir_free_evaporation"
    TRANSPIRATION = "transpiration"
    TGA = "tga"
    DTA_DSC = "dta_dsc"
    EVOLVED_GAS_MS = "evolved_gas_ms"
    SOLAR_FURNACE_PYROLYSIS = "solar_furnace_pyrolysis"
    VACUUM_CHAMBER_PYROLYSIS = "vacuum_chamber_pyrolysis"
    EMF_CELL = "emf_cell"
    QUENCH_EQUILIBRATION = "quench_equilibration"
    AERODYNAMIC_LEVITATION_LASER_HEATING = "aerodynamic_levitation_laser_heating"
    ADIABATIC_CALORIMETRY = "adiabatic_calorimetry"
    DROP_CALORIMETRY = "drop_calorimetry"
    SOLUTION_CALORIMETRY = "solution_calorimetry"
    PPMS_HEAT_CAPACITY = "ppms_heat_capacity"
    MOSSBAUER_SPECTROSCOPY = "mossbauer_spectroscopy"
    XANES_SPECTROSCOPY = "xanes_spectroscopy"
    WET_CHEMICAL_ANALYSIS = "wet_chemical_analysis"
    PISTON_CYLINDER = "piston_cylinder"
    TABULATION = "tabulation"
    ENGINE_EVALUATION = "engine_evaluation"


# Source-written labels resolve through this closed legacy vocabulary. New
# source labels belong here alongside their canonical MethodToken values.
METHOD_TOKEN_ALIASES = MappingProxyType(
    {
        **{token.value: token for token in MethodToken},
        "static_capsule_vapor_pressure": MethodToken.STATIC_EQUILIBRIUM,
        "kems_effusion": MethodToken.KNUDSEN_EFFUSION,
        "kems_effusion_compiled_experiment": MethodToken.KNUDSEN_EFFUSION,
        "kems_effusion_method_context": MethodToken.KNUDSEN_EFFUSION,
        "kems_effusion_review_compilation": MethodToken.KNUDSEN_EFFUSION,
        "kems_effusion_ion_comparison": MethodToken.KNUDSEN_EFFUSION,
        "knudsen_effusion_mass_spectrometry": MethodToken.KNUDSEN_EFFUSION,
        "Knudsen-cell mass-spectrometric ion currents converted to partial pressures using the thesis calibration.": MethodToken.KNUDSEN_EFFUSION,
        "KEMS ion-current intensities converted to partial pressures using the thesis calibration (Eq. 2).": MethodToken.KNUDSEN_EFFUSION,
        "free_evaporation": MethodToken.LANGMUIR_FREE_EVAPORATION,
        "open_furnace_apparent": MethodToken.LANGMUIR_FREE_EVAPORATION,
        "solar_furnace": MethodToken.SOLAR_FURNACE_PYROLYSIS,
        "solar_vacuum_pyrolysis": MethodToken.SOLAR_FURNACE_PYROLYSIS,
        "solar_vacuum_pyrolysis_free_evaporation": MethodToken.SOLAR_FURNACE_PYROLYSIS,
        "solar_fresnel_vacuum_pyrolysis": MethodToken.SOLAR_FURNACE_PYROLYSIS,
        "solar_fresnel_continuously_pumped_vacuum_pyrolysis": MethodToken.SOLAR_FURNACE_PYROLYSIS,
        "melt_equilibration_quench": MethodToken.QUENCH_EQUILIBRATION,
        "gas_standard_state_thermo": MethodToken.TABULATION,
        "aerodynamic_levitation_laser_heating_then_quench": MethodToken.AERODYNAMIC_LEVITATION_LASER_HEATING,
        "Cr K-edge XANES silicate glass redox": MethodToken.XANES_SPECTROSCOPY,
        "Cr K-edge XANES at 1400 °C; high-temperature redox ratio preserved on quench": MethodToken.XANES_SPECTROSCOPY,
        "Cr K-edge XANES end-member mixture fit": MethodToken.XANES_SPECTROSCOPY,
        "mossbauer_room_temperature": MethodToken.MOSSBAUER_SPECTROSCOPY,
        "high_pressure_anhydrous_piston_cylinder": MethodToken.PISTON_CYLINDER,
        "piston_cylinder_equilibration_quench": MethodToken.PISTON_CYLINDER,
        "end_loaded_piston_cylinder_CCO_buffered": MethodToken.PISTON_CYLINDER,
        "Adiabatic calorimetry; experimental low-temperature heat capacities.": MethodToken.ADIABATIC_CALORIMETRY,
        "Copper-block drop calorimetry; table marks pretransition and possible melting onset.": MethodToken.DROP_CALORIMETRY,
        "Copper-block drop calorimetry; points above 753 K are marked as partial conversion of glass to crystal.": MethodToken.DROP_CALORIMETRY,
        "Copper-block drop calorimetry above the melting point; enthalpy reference is the glass at 298.15 K.": MethodToken.DROP_CALORIMETRY,
        "Copper-block drop calorimetry above 298.15 K; merged with Stull's low-temperature heat capacities for the smooth table.": MethodToken.DROP_CALORIMETRY,
        "Copper-block drop calorimetry; Table 2 measured values.": MethodToken.DROP_CALORIMETRY,
        "Copper-block drop calorimetry; Table 2 measured value not included in a printed equation fit range.": MethodToken.DROP_CALORIMETRY,
        "Drop calorimetry": MethodToken.DROP_CALORIMETRY,
        "solution_calorimetry_at_298_K": MethodToken.SOLUTION_CALORIMETRY,
        "impurity_corrected_solution_calorimetry_at_298_K": MethodToken.SOLUTION_CALORIMETRY,
        "HF solution calorimetry": MethodToken.SOLUTION_CALORIMETRY,
        "HF/HNO3 solution calorimetry": MethodToken.SOLUTION_CALORIMETRY,
        "solution calorimetry": MethodToken.SOLUTION_CALORIMETRY,
        "PPMS heat capacity": MethodToken.PPMS_HEAT_CAPACITY,
        "PPMS heat-capacity measurement": MethodToken.PPMS_HEAT_CAPACITY,
        "Physical Properties Measurement System (PPMS) heat-capacity measurement": MethodToken.PPMS_HEAT_CAPACITY,
        "57Fe Mössbauer spectroscopy; Fe3+/ΣFe is reduced from the relative areas of fitted ferric and ferrous doublets.": MethodToken.MOSSBAUER_SPECTROSCOPY,
        "Mössbauer spectroscopy": MethodToken.MOSSBAUER_SPECTROSCOPY,
        "XANES": MethodToken.XANES_SPECTROSCOPY,
        "Modified indirect potentiometric redox titration; numerator is all reduced Ti, reported as Ti3+, and Ti4+ is total Ti minus reduced Ti": MethodToken.WET_CHEMICAL_ANALYSIS,
    }
)


class ExperimentKind(StrEnum):
    LITERATURE = "literature"
    SYNTHETIC = "synthetic"


class QuotedTargetKind(StrEnum):
    OBSERVATION = "observation"
    EXPERIMENT = "experiment"


class AmbientPressureEvidenceClass(StrEnum):
    GAS_FLOW = "gas_flow"
    GAS_MIXING = "gas_mixing"
    VENTED = "vented"
    ATMOSPHERIC_PRESSURE_STATEMENT = "atmospheric_pressure_statement"


class FO2Channel(StrEnum):
    COMMANDED = "commanded"
    INTRINSIC = "intrinsic"
    BUFFER = "buffer"
    GAS_MIX = "gas_mix"


class RegimeClass(StrEnum):
    MOLECULAR = "molecular"
    TRANSITIONAL = "transitional"
    VISCOUS = "viscous"


class AdmissionStatus(StrEnum):
    ADMITTED = "admitted"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"
    PENDING = "pending"


class Authority(StrEnum):
    CERTIFIED = "certified"
    BRIDGE = "bridge"
    EXTRAPOLATED = "extrapolated"
    # d-333: a saturation composition supplied by the score-time owner, or by a
    # recorded reduction of the source's own analyses. Not a scoring eligibility
    # token; authority_allowed does not treat it as certified.
    DERIVED = "derived"
    CONVENTION = "convention"
    REFUSED = "refused"
    DERIVED_FROM_APPARATUS = "derived_from_apparatus"


class ResidualStatus(StrEnum):
    CONSISTENT_WITH_BOUND = "consistent_with_bound"
    MATCH = "match"
    MISMATCH = "mismatch"
    NO_BAND = "no_band"
    REFUSED = "refused"
    EXCLUDED = "excluded"


class ResidualExclusionKind(StrEnum):
    DEFINITIONAL_IDENTITY = "definitional-identity"


_RESIDUAL_STATUS_BUCKET = {
    ResidualStatus.CONSISTENT_WITH_BOUND: "numeric",
    ResidualStatus.MATCH: "numeric",
    ResidualStatus.MISMATCH: "numeric",
    ResidualStatus.NO_BAND: "numeric",
    ResidualStatus.REFUSED: "refused",
    ResidualStatus.EXCLUDED: "excluded",
}


def residual_status_bucket(status: ResidualStatus) -> str:
    """Exhaustive status family used by scoring, validation, and reporting."""

    return _RESIDUAL_STATUS_BUCKET[status]


def point_error_eligible(status: object) -> bool:
    """Given a numeric residual, may its distance enter point statistics?

    A satisfied inequality records the distance to the bound for audit only.
    A violated bound retains its signed shortfall as an error.
    """
    return status != ResidualStatus.CONSISTENT_WITH_BOUND


def residual_status_token(status: object) -> ResidualStatus | None:
    """Resolve stored and legacy status spellings without inventing a default."""

    token = str(status or "")
    if token in {"typed-refusal", "typed_refusal"}:
        return ResidualStatus.REFUSED
    try:
        return ResidualStatus(token)
    except ValueError:
        return None


class ExecutionState(StrEnum):
    PRODUCED = "produced"
    ATTEMPTED_UNAVAILABLE = "attempted_unavailable"
    UNSUPPORTED = "unsupported"
    NOT_PROBED = "not_probed"


class SourceRelation(StrEnum):
    INDEPENDENT = "independent"
    SAME_INPUT = "same_input"
    TRAINING = "training"
    QUOTED_OVERLAP = "quoted_overlap"
    CORRELATED = "correlated"
    UNKNOWN = "unknown"


class MetricOperation(StrEnum):
    ABSOLUTE = "absolute"
    RELATIVE = "relative"
    DEX = "dex"


class ValueKind(StrEnum):
    POINT = "point"
    SERIES = "series"
    BOUND = "bound"
    INTERVAL = "interval"
    ORDERING = "ordering"
    CATEGORICAL = "categorical"
    RELATIVE_SERIES = "relative_series"
    EXPRESSION = "expression"
    UNAVAILABLE = "unavailable"


class BoundDirection(StrEnum):
    LOWER = "lower"
    UPPER = "upper"


class BoundInclusivity(StrEnum):
    INCLUDED = "included"
    EXCLUDED = "excluded"
    UNKNOWN = "unknown"


class UncertaintyKind(StrEnum):
    PRINTED = "printed"
    DERIVED = "derived"
    NONE = "none"


class AssetRole(StrEnum):
    PDF = "pdf"
    PAGE_RENDER = "page_render"
    MINERU_MD = "mineru_md"
    PDFTOTEXT = "pdftotext"
    TABLE_CSV = "table_csv"
    COMPILATION_RECORD = "compilation_record"


class IdentityEqualKind(StrEnum):
    EQUAL = "equal"
    IDENTITY_MISMATCH = "identity_mismatch"
    IDENTITY_UNKNOWN = "identity_unknown"
    INVALID_IDENTITY = "invalid_identity"


# Canonical storage unit from quantity (+ per, where the unit names the basis).
# v2.1: unit is derived, not an identity key.
QUANTITY_UNITS: dict[Quantity, str] = {
    Quantity.P_SAT: "Pa",
    Quantity.P_PARTIAL: "Pa",
    Quantity.FUGACITY: "Pa",
    Quantity.P_REFERENCE: "Pa",
    Quantity.LOG10_KF: "dimensionless",
    Quantity.LOG10_K_REACTION: "dimensionless",
    Quantity.LOG10_K_STAR: "dimensionless",
    Quantity.ACTIVITY: "dimensionless",
    Quantity.ACTIVITY_COEFFICIENT: "dimensionless",
    Quantity.ACTIVITY_COEFFICIENT_TEMPERATURE_FIT: "dimensionless",
    Quantity.EVAPORATION_COEFFICIENT_ALPHA: "dimensionless",
    Quantity.MASS_LOSS_FRACTION: "dimensionless",
    Quantity.MASS_LOSS_FRACTION_VS_T: "dimensionless",
    Quantity.MASS_LOSS_AREAL_DENSITY: "kg_per_m2",
    Quantity.YIELD_FRACTION: "dimensionless",
    Quantity.O2_YIELD: "dimensionless",
    Quantity.FE3_FE2_RATIO: "dimensionless",
    Quantity.VALENCE_RATIO: "dimensionless",
    Quantity.ION_INTENSITY_RATIO: "dimensionless",
    Quantity.DELTA_FH: "kJ_per_declared_mol_basis",
    Quantity.DELTA_FG: "kJ_per_declared_mol_basis",
    Quantity.H_MINUS_H298: "kJ_per_declared_mol_basis",
    # Unit check: (kJ/mol) × (1000 J/kJ) / K = J/(mol·K).
    Quantity.ENTHALPY_OF_FUSION: "kJ_per_declared_mol_basis",
    Quantity.PARTIAL_MOLAR_ENTHALPY: "kJ_per_declared_mol_basis",
    Quantity.ENTHALPY_OF_VAPORIZATION_2ND_LAW: "kJ_per_declared_mol_basis",
    Quantity.ENTHALPY_OF_VAPORIZATION_3RD_LAW: "kJ_per_declared_mol_basis",
    Quantity.CP: "J_per_declared_mol_basis_per_K",
    Quantity.S: "J_per_declared_mol_basis_per_K",
    Quantity.ENTROPY_OF_FUSION: "J_per_declared_mol_basis_per_K",
    Quantity.EVAPORATION_RATE: "kg_per_s",
    Quantity.MASS_LOSS_RATE: "kg_per_s",
    Quantity.WALL_DEPOSIT_MASS: "kg",
    Quantity.WALL_DEPOSIT_AREAL_RATE: "kg_per_m2_s",
    Quantity.TRANSITION_TEMPERATURE: "K",
    Quantity.VISCOSITY: "Pa_s",
    Quantity.DENSITY: "kg_per_m3",
    Quantity.ELECTRICAL_CONDUCTIVITY: "S_per_m",
    Quantity.ISOTOPE_DELTA: "per_mil",
    Quantity.CONDENSATE_COMPOSITION: "component_mole_fraction_vector",
    Quantity.LIQUIDUS_COMPOSITION: "component_mole_fraction_vector",
    Quantity.EVOLVED_GAS_YIELD: "mol_species_per_initial_kg",
    Quantity.ION_INTENSITY: "subtype_defined",
    Quantity.INTERACTION_PARAMETER: "subtype_defined",
    Quantity.RESIDUE_COMPONENT_COMPOSITION: "subtype_defined",
    Quantity.ELEMENT_RETENTION_RATIO: "dimensionless",
    Quantity.EQUILIBRIUM_PHASE_COMPOSITION: "subtype_defined",
    Quantity.DISTRIBUTION_RATIO: "dimensionless",
    Quantity.SULFIDE_CAPACITY: "dimensionless",
    Quantity.CHLORIDE_CAPACITY: "dimensionless",
}

MEASURED_EVIDENCE = frozenset(
    {
        EvidenceClass.MEASURED_DIRECT,
        EvidenceClass.MEASURED_TABULATED,
        EvidenceClass.MEASURED_REDUCED,
    }
)

FORMATION_QUANTITIES = frozenset(
    {Quantity.DELTA_FH, Quantity.DELTA_FG, Quantity.LOG10_KF}
)
EQUILIBRIUM_FIT_QUANTITIES = frozenset({Quantity.LOG10_K_STAR})
PURE_STANDARD_THERMO = frozenset(
    {Quantity.CP, Quantity.S, Quantity.H_MINUS_H298}
)
FUSION_QUANTITIES = frozenset(
    {Quantity.ENTHALPY_OF_FUSION, Quantity.ENTROPY_OF_FUSION}
)
VAPORIZATION_ENTHALPIES = frozenset(
    {
        Quantity.ENTHALPY_OF_VAPORIZATION_2ND_LAW,
        Quantity.ENTHALPY_OF_VAPORIZATION_3RD_LAW,
    }
)
MELT_ACTIVITY_QUANTITIES = frozenset(
    {
        Quantity.ACTIVITY,
        Quantity.ACTIVITY_COEFFICIENT,
        Quantity.INTERACTION_PARAMETER,
    }
)
# Phase compositions and printed capacities share the melt_activity rail.
# They are not members of MELT_ACTIVITY_QUANTITIES: that set is the activity
# profile and the activity engine branch.
PHASE_COMPOSITION_QUANTITIES = frozenset(
    {
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        Quantity.DISTRIBUTION_RATIO,
    }
)
PRINTED_CAPACITY_QUANTITIES = frozenset(
    {
        Quantity.SULFIDE_CAPACITY,
        Quantity.CHLORIDE_CAPACITY,
    }
)
PHASE_ROW_QUANTITIES = PHASE_COMPOSITION_QUANTITIES | PRINTED_CAPACITY_QUANTITIES
# Closed subtype tokens on a printed phase-composition row. Equilibrium
# ratios (Darken–Gurry r, pCO2/pCO) reuse EQUILIBRIUM_PHASE_COMPOSITION
# with a free-text basis and are not in this set. ppm_mass is the printed
# mass-ppm scale; it is not a weight percent and is not stored converted.
# element_ppm_by_mass is the residue ppm subtype, a different quantity.
# element_wt_percent stores printed elemental wt% with measured O. The
# cation relabel (all Fe as FeO) is a separate step and does not rebuild O.
ELEMENT_WT_PERCENT_BASIS = "element_wt_percent"
PHASE_BASIS_TOKENS = frozenset({
    "wt_percent",
    "mole_fraction",
    "element_ppm_by_mass",
    "ppm_mass",
    ELEMENT_WT_PERCENT_BASIS,
})

# Hero-chart funnel 1a. Exact printed subtypes from the funnelrule top
# groups, plus nothing else. A free-text basis outside this set stays
# quantity_not_predicted. These strings are weight percent already; they
# are not a pattern and they do not rename a different observable.
# The funnelrule table cuts three labels before the clause the extract
# stores. Each cut count (381, 194, 59) is one stored sentence, so that
# sentence is a member. The shorter table text stays a member too.
# "X mass percent in Y phase", "X wt% in silicate glass", and "oxide wt.%"
# are different wordings and are not members.
PROSE_WT_PERCENT_PHASE_SUBTYPES = frozenset({
    "oxide wt%",
    "oxide mass percent in liquid phase",
    "Electron-microprobe wt.% as printed",
    "Electron-microprobe wt.% as printed; elemental component in quenched silicate glass.",
    "Analyzed glass composition, mass%",
    "Analyzed glass composition, mass%; each glass composition is normalized to 100%.",
    "S content in silicate melt (Gl), wt.%",
    "Cu2O mass percent in Metal phase",
    "Cu2O mass percent in Slag phase",
    "ICP-OES measured oxide wt.% as printed",
    "ICP-OES measured oxide wt.% as printed.",
})

# Hero-chart funnel 1b. Exact mole-percent subtypes. The value is mol% on
# a 0–100 scale. The mapped oxide is the component the prose names. None
# means the subtype does not name an oxide, so the species formula is the
# component. A formula that disagrees with a named oxide is not this map.
PROSE_MOLE_PERCENT_PHASE_COMPONENT = {
    "SiO2 mol pct in the phase, Table 5": "SiO2",
    "CaO mol pct in the phase, Table 5": "CaO",
    "FeO1.5 mol pct in the phase, Table 5": "FeO1.5",
    "oxide mole percent in solid phase": None,
}


def effective_phase_basis(subtype: str | None) -> str | None:
    """Closed phase-basis token, or the wt% / mole-percent prose it names.

    Anything else is None. Callers do not pattern-match free text.
    """

    if subtype in PHASE_BASIS_TOKENS:
        return subtype
    if subtype in PROSE_WT_PERCENT_PHASE_SUBTYPES:
        return "wt_percent"
    if subtype in PROSE_MOLE_PERCENT_PHASE_COMPONENT:
        return "mole_percent"
    return None

# 1 wt% = 1 mass part per 100. 1 ppm by mass = 1 mass part per 1_000_000.
# 1e6 / 1e2 = 1e4, so 1 wt% = 10_000 ppm and wt% = ppm / 1e4.
# Unit check: ppm_mass / 1e4 = (mass fraction × 1e6) / 1e4
#   = mass fraction × 1e2 = wt%.
# Sanity: 2500 ppm = 0.25 wt%; 10000 ppm = 1 wt%.
_PPM_MASS_PER_WT_PERCENT = Decimal("10000")


def ppm_mass_to_wt_percent(ppm: Decimal) -> Decimal:
    """Scale a mass-ppm amount onto weight percent.

    This is the only conversion for subtype ppm_mass. A stored
    phase-composition point stays the printed ppm. A scorer that holds an
    engine wt% map refuses the row; it does not call this on the stored point.
    """

    return ppm / _PPM_MASS_PER_WT_PERCENT

KINETIC_YIELD_QUANTITIES = frozenset(
    {
        Quantity.EVAPORATION_COEFFICIENT_ALPHA,
        Quantity.EVAPORATION_RATE,
        Quantity.MASS_LOSS_RATE,
        Quantity.MASS_LOSS_FRACTION,
        Quantity.MASS_LOSS_FRACTION_VS_T,
        Quantity.YIELD_FRACTION,
        Quantity.EVOLVED_GAS_YIELD,
        Quantity.O2_YIELD,
        Quantity.CONDENSATE_COMPOSITION,
        Quantity.WALL_DEPOSIT_MASS,
    }
)
EXTENSIVE_YIELD_QUANTITIES = frozenset(
    {
        Quantity.EVAPORATION_RATE,
        Quantity.MASS_LOSS_RATE,
        Quantity.MASS_LOSS_FRACTION,
        Quantity.MASS_LOSS_FRACTION_VS_T,
        Quantity.YIELD_FRACTION,
        Quantity.EVOLVED_GAS_YIELD,
        Quantity.O2_YIELD,
        Quantity.WALL_DEPOSIT_MASS,
    }
)
# The pyrolysis-yield rail. Mass-loss fraction is the only member whose
# predictor reads exposed area. The other four stay on the rail so an
# unused apparatus fact is not treated as a missing input.
PYROLYSIS_YIELD_QUANTITIES = frozenset(
    {
        Quantity.YIELD_FRACTION,
        Quantity.O2_YIELD,
        Quantity.MASS_LOSS_FRACTION,
        Quantity.MASS_LOSS_FRACTION_VS_T,
        Quantity.EVOLVED_GAS_YIELD,
    }
)
CONDENSED_PHASES = frozenset({Phase.CR, Phase.L, Phase.GLASS, Phase.SUPERCOOLED_L})
