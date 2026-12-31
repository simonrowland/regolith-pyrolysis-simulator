"""Vapour-rail unification package.

U0 freezes the canonical manifest union. VR-4 adds typed NASA CEA polynomial
evaluators (``nasa_cea``). VR-4b registers nasa7/nasa9/shomate as **runtime**
catalog evaluator families (dormant rows; energetics only — Ellingham keeps
phase-transition breakpoints). VR-7 adds charge-alias canonicalization for
ledger/cache-safe oxyanion names. VR-8 adds Group-A/B + monatomic-O acquisition
transcription (``trace_acquisition``). VR-10 adds the warm calibration runner
library and progressive-validation reports (``calibration``). Later VR chunks
add runtime cutovers under this package.
"""

from __future__ import annotations

from importlib import import_module

# Keep importing a channel independent of calibration and its melt engines.
_EXPORTS = {
    "ASSOCIATION_POLYMER_IDS": "u0_manifest",
    "CARRIER_ONLY_IDS": "u0_manifest",
    "CHARGE_ALIAS_CANONICAL": "catalog",
    "COLLISION_GAS_IDS": "u0_manifest",
    "FEEDSTOCK_DELTA_IDS": "u0_manifest",
    "GROUP_A_GAS_IDS": "u0_manifest",
    "GROUP_A_IDS": "trace_acquisition",
    "GROUP_B_ELEMENT_IDS": "u0_manifest",
    "GROUP_B_GAS_IDS": "u0_manifest",
    "GROUP_B_IDS": "trace_acquisition",
    "MONATOMIC_OXYGEN_ID": "trace_acquisition",
    "PO2_EXPONENT_ATOMIC_O": "trace_acquisition",
    "REFRACTORY_GAS_IDS_RAW": "u0_manifest",
    "VAPOROCK_42_IDS": "u0_manifest",
    "VAPOUR_RAIL_CALIBRATION_SIDECAR": "calibration",
    "FROZEN_ANALYTICAL_FAMILIES": "calibration",
    "FLUX_ACTIVATION_EPOCH_PRE_RG": "batch",
    "FLUX_ACTIVATION_EPOCH_RG_MANIFEST": "batch",
    "FluxActivationContext": "batch",
    "ProgressiveValidationReport": "calibration",
    "build_progressive_validation_report": "calibration",
    "build_u0_manifest": "u0_manifest",
    "canonicalize_charge_alias": "catalog",
    "canonicalize_gas_id": "u0_manifest",
    "list_pending_validation": "trace_acquisition",
    "load_trace_acquisition": "trace_acquisition",
    "load_u0_manifest": "u0_manifest",
    "load_vapour_rail_calibration_sidecar": "calibration",
    "BOUND_NOT_POINT": "activity",
    "REASON_HENRIAN_GAMMA_UNMEASURED": "activity",
    "ActivityInputDeclaration": "activity",
    "ActivityRefusalCode": "activity",
    "ActivityVerdictKind": "activity",
    "AlphaProvenance": "kinetics_anchors",
    "AssemblageIdentity": "activity",
    "BoundDirection": "activity",
    "CondensedPhaseActivityProvider": "activity",
    "KineticsAnchorRecord": "kinetics_anchors",
    "KineticsExperimentalRegime": "kinetics_anchors",
    "MageminAssemblageEvidence": "activity",
    "PhaseEndmemberMap": "activity",
    "SourceReactionActivity": "activity",
    "StandardStateIdentity": "activity",
    "StateFingerprint": "activity",
    "ThermoEnginePotentialEvidence": "activity",
    "activity_from_chemical_potentials": "activity",
    "alpha_provenance_from_mapping": "kinetics_anchors",
    "assert_alpha_source_not_vaporock": "kinetics_anchors",
    "composition_fingerprint": "activity",
    "henrian_unknown_gamma_upper_bound": "activity",
    "load_kems_anchors": "kinetics_anchors",
    "load_langmuir_anchors": "kinetics_anchors",
    "prove_pressure_monotone_nondecreasing_in_activity": "activity",
    "regimes_remain_distinct": "kinetics_anchors",
    "validation_row_may_certify": "activity",
    "IncompleteVapourBatchError": "batch",
    "ProviderDomainCandidate": "request",
    "RequestRule": "request",
    "VapourAnswer": "batch",
    "VapourBatch": "batch",
    "VapourRequestConstructionError": "batch",
    "VapourResolveState": "request",
    "build_request": "request",
    "chemical_potential_channel_refusal": "request",
    "emit_request_rules": "request",
    "resolve_vapour_batch": "request",
    "CHANNEL_O2": "channels",
    "CHANNEL_REGISTRY": "channels",
    "ChannelCompositionRefusal": "channels",
    "ChannelConstructionError": "channels",
    "ChannelEvaluationError": "channels",
    "ChannelVerdictKind": "channels",
    "CompiledReactionTerm": "channels",
    "GasChannelPotential": "channels",
    "ReactionThermoInputs": "channels",
    "attempt_channel_composition": "channels",
    "channel_linear_mass_action_factor": "channels",
    "channel_log10_contribution": "channels",
    "compile_channel_term_from_binding": "channels",
    "derived_exponent": "channels",
    "o2_potential_from_pO2_bar": "channels",
    "resolve_channel_potential": "channels",
}
__all__ = list(_EXPORTS)


# Literal names keep these edges visible to the import-boundary guard.
_OWNERS = {
    "activity": lambda: import_module("simulator.vapour_rail.activity"),
    "batch": lambda: import_module("simulator.vapour_rail.batch"),
    "calibration": lambda: import_module("simulator.vapour_rail.calibration"),
    "catalog": lambda: import_module("simulator.vapour_rail.catalog"),
    "channels": lambda: import_module("simulator.vapour_rail.channels"),
    "kinetics_anchors": lambda: import_module("simulator.vapour_rail.kinetics_anchors"),
    "request": lambda: import_module("simulator.vapour_rail.request"),
    "trace_acquisition": lambda: import_module("simulator.vapour_rail.trace_acquisition"),
    "u0_manifest": lambda: import_module("simulator.vapour_rail.u0_manifest"),
}


def __getattr__(name: str) -> object:
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    owner = _OWNERS[_EXPORTS[name]]()
    target = "DEFAULT_SIDECAR_PATH" if name == "VAPOUR_RAIL_CALIBRATION_SIDECAR" else name
    value = getattr(owner, target)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
