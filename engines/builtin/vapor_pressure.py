"""Builtin VAPOR_PRESSURE provider (Antoine + Ellingham).

Kernel-registered authoritative provider for the ``VAPOR_PRESSURE``
intent. VapoRock may run beside it as a diagnostic shadow, but the
pressure dict consumed by evaporation comes from this builtin provider.

The provider:

- reads ``process.cleaned_melt`` from the account view (the only
  account it declares),
- looks up Antoine coefficients from the ``vapor_pressures.yaml``
  payload passed at construction time,
- combines Ellingham oxide-decomposition equilibrium with phase-correct
  reference terms to compute per-species effective equilibrium pressures at the
  request's ``temperature_C``. Every oxygen-dependent channel reads one resolved
  melt-surface pO2; overhead ``pO2_bar`` remains the separate gas-side
  transport/backpressure channel. Only
  ``pure_component_antoine`` sidecars are used for pure-component reference
  pressures when present; legacy ``antoine`` rows are used only when no
  sidecar exists. ``pseudo_psat_backsolved_from_vaporock`` rows are backsolved
  VapoRock curve-fit fallbacks only when their legacy ``antoine`` block is the
  selected coefficient source,
- returns an :class:`IntentResult` with ``transition=None``
  (diagnostic; VAPOR_PRESSURE owns no ledger mutation -- that belongs
  to ``EVAPORATION_TRANSITION``) and a ``vapor_pressures_Pa``
  diagnostic.

The :class:`CapabilityProfile` still declares the intent as
authority-capable so the registry will accept this provider in the
fallback slot (a fallback that is not authority-capable would only
produce diagnostic shadow output -- legal but useless as a real
backup).  Registry slot vs. capability is intentionally separate: the
profile says "I CAN be authoritative"; the kernel wiring decides
whether this build session actually uses this provider as the
authority or as fallback.

Account declaration: ``process.cleaned_melt`` only.  The provider must
not see gas / metal / sulfide / salt accounts -- the kernel filter
enforces this.  Mirrors the same constraint AlphaMELTS has (binding
spec §7).
"""

from __future__ import annotations

import math
import warnings as runtime_warnings
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Annotations only; the runtime import stays lazy because simulator
    # package init re-enters this module (see __init__ below).
    from simulator.vapour_rail.channels import (
        CompiledReactionTerm,
        GasChannelPotential,
    )

from engines.antoine import (
    _AntoineCoefficientRefusal,
    _is_missing_antoine_intercept,
    _antoine_skip_notices_for_omitted_species,
    _append_antoine_skip_notice,
    _antoine_log10_pressure,
    _antoine_skip_reason_for_refusal,
    _read_antoine_coefficients,
)
from engines.vapor_limits import BUILTIN_VAPOR_BELOW_400K_LIMIT_K
from engines.builtin._common import (
    composition_wt_pct_from_account_view,
    diagnostic_control_audit,
    reject_wrong_intent,
    resolve_request_vacuum_floor_bar,
    resolve_transport_pO2_bar,
)
from simulator.vapour_rail.domain_policy import (
    DomainPolicyError,
    declared_domain_transition,
)
from simulator.chemistry.kernel.capabilities import CapabilityProfile, ChemistryIntent
from simulator.chemistry.kernel.dto import IntentRequest, IntentResult
from simulator.chemistry.kernel.provider import ChemistryProvider
from simulator.chemistry.gas_rail_authority import (
    _gas_rail_block_is_authoritative,
)


# Vapor-pressure convention contract (`data/vapor_pressures.yaml`):
# - Metals with `pure_component_antoine` sidecars evaluate that block as
#   `P_sat_pure`, then multiply by Ellingham `a_M` -- single-counted.
# - Metals with `fit_target: pseudo_psat_backsolved_from_vaporock` have raw
#   legacy Antoine evaluated as a pseudo-standard term only when no
#   pure-component sidecar is available.
# - Metal or oxide vapor rows with `fit_target: standard_reaction_term` use raw
#   Antoine as a ΔG-equivalent term, consumed with explicit oxide-activity +
#   pO2 exponents -- single-counted via explicit reaction stoichiometry.
# Dispatch keeps the existing math, but uses `fit_target` for honest source
# labels and runtime warnings when pseudo VapoRock curve-fit fallback rows are
# actually used.
#
# Canonical Ellingham table now lives in the dependency-free leaf
# ``simulator.chemistry.ellingham_thermo`` so both this provider and the
# EquilibriumMixin fallback can import it at module level without closing an
# import cycle. Re-exported here under the legacy ``_ELLINGHAM_THERMO`` name
# (consumed by metallothermic_step, vaporock/provider, and tests).
from simulator.chemistry.ellingham_thermo import (  # noqa: E402
    ELLINGHAM_METAL_PHASE_GAS,
    ELLINGHAM_FIT_RANGE_K,
    ELLINGHAM_THERMO as _ELLINGHAM_THERMO,
    _ellingham_oxide_activity_reference,
    ellingham_authority_diagnostic,
    ellingham_authority_limit,
    ellingham_delta_g_kj_per_mol_o2,
    ellingham_fit_range_K,
    ellingham_metal_phase_kind,
    ellingham_segment_for_temperature,
    ellingham_stoichiometry,
)
from simulator.chemistry.melt_activity import (  # noqa: E402
    ALPHAMELTS_CROSS_CHECK_STATUS,
    MELT_OXIDE_CATIONS_PER_FORMULA,
    MELT_OXIDE_ACTIVITY_LIMITATION,
    MELT_OXIDE_ACTIVITY_TIER,
    melt_oxide_activity,
    normalize_high_t_melt_activity,
    single_cation_component_formula,
    single_cation_mole_fractions,
)
from simulator.metal_saturation_floor import (  # noqa: E402
    apply_melt_metal_saturation_floor,
    activities_for_metal_saturation_floor,
)
from simulator.melt_backend import openimcc_bridge  # noqa: E402
from simulator.physical_constants import (  # noqa: E402
    GAS_CONSTANT,
    MELT_DISSOCIATION_PO2_MAX_BAR,
    MELT_DISSOCIATION_PO2_MIN_BAR,
    PA_PER_BAR,
)


def physical_melt_dissociation_pO2_bar(fO2_log: float) -> tuple[float, bool]:
    """Map log10 melt fO2 to a physically bounded pO2 in bar (b-148).

    Premise: vapor-pressure mass action for oxide-coupled carriers uses the
    melt's oxygen chemical potential as pO2_bar = 10**(fO2_log). That pO2
    must remain a *melt* state, not a float-range sentinel.
    Algebra: p = clamp(10**fO2_log, p_min, p_max) with
    p_min = MELT_DISSOCIATION_PO2_MIN_BAR and
    p_max = MELT_DISSOCIATION_PO2_MAX_BAR.
    Unit check: fO2_log is log10(bar); returned pO2 is bar absolute.
    Sanity: fO2_log = 0 → 1 bar (pure O2); fO2_log = 300 no longer yields
    1e300 bar (which made AlO2 ∝ pO2^0.25 explode by ~75 dex — b-148).

    Returns ``(pO2_bar, was_clamped)``. Callers should surface a warning
    when ``was_clamped`` is true so the redox pathology stays visible.
    """
    fO2 = float(fO2_log)
    # log10 clamp first so 10**fO2 never under/overflows to 0/inf before the
    # physical envelope is applied (fO2_log=-400 → 0.0 in float64 otherwise).
    log_min = math.log10(MELT_DISSOCIATION_PO2_MIN_BAR)
    log_max = math.log10(MELT_DISSOCIATION_PO2_MAX_BAR)
    # nan is missing input, not an envelope outlier. Mapping it onto either
    # edge invents a melt pO2; Fe-free melts never reach the Kress91
    # finite-controls guard, so the provider must refuse here.
    if math.isnan(fO2):
        raise VaporPressureComputationError(
            f"melt dissociation fO2_log must be finite; got {fO2_log!r}"
        )
    if not math.isfinite(fO2):
        # Lifted from the "unreachable after log clamp" branch below. The
        # previous sign-blind `return MAX_BAR, True` preempted that
        # sign-aware form and mapped -inf (infinitely reducing) onto the
        # most oxidizing edge. ±inf are envelope outliers; the sign of
        # the log chooses the edge.
        return (
            MELT_DISSOCIATION_PO2_MIN_BAR if fO2 < 0.0 else MELT_DISSOCIATION_PO2_MAX_BAR,
            True,
        )
    if fO2 < log_min:
        return MELT_DISSOCIATION_PO2_MIN_BAR, True
    if fO2 > log_max:
        return MELT_DISSOCIATION_PO2_MAX_BAR, True
    raw = 10.0 ** fO2
    if not math.isfinite(raw) or raw <= 0.0:
        # Should be unreachable after the log clamp; fail closed at the edge.
        return (
            MELT_DISSOCIATION_PO2_MIN_BAR if fO2 < 0.0 else MELT_DISSOCIATION_PO2_MAX_BAR,
            True,
        )
    return raw, False


def _solve_surface_pO2_bar(
    intrinsic_fO2_log: float | None,
    temperature_K: float,
    floor_activities: Mapping[str, float] | None,
    *,
    fallback_pO2_bar: float | None = None,
    apply_metal_saturation_floor: bool = True,
) -> tuple[float | None, float, bool, dict[str, object] | None]:
    """Resolve the one oxygen potential used by all channels on a surface.

    Premise: a single evaporating surface has one melt-side oxygen potential;
    headspace pO2 remains a transport input, not a second equilibrium value.
    Algebra: when intrinsic fO2 is present, apply the liquid-standard metal
    saturation floor once, then map its log10(bar) value through the physical
    melt envelope. Without intrinsic fO2, retain the caller's legacy pO2 input.
    Unit check: both the input fO2 logarithm and output pO2 are referenced to
    bar; pressure laws consume the returned absolute bar value. Sanity: a
    binding floor changes every oxygen-dependent channel through this shared
    value, while a floor that does not bind leaves the candidate unchanged.

    Returns ``(resolved_fO2_log, surface_pO2_bar, was_clamped, floor_notice)``.
    The log and notice are ``None`` on the legacy no-intrinsic-fO2 path.
    """

    if intrinsic_fO2_log is None:
        if fallback_pO2_bar is None:
            raise ValueError(
                "surface pO2 requires intrinsic fO2 or a fallback pO2"
            )
        return None, float(fallback_pO2_bar), False, None

    resolved_fO2_log = float(intrinsic_fO2_log)
    floor_notice: dict[str, object] | None = None
    if apply_metal_saturation_floor:
        resolved_fO2_log, floor_notice = apply_melt_metal_saturation_floor(
            resolved_fO2_log,
            float(temperature_K),
            floor_activities,
        )
    surface_pO2_bar, was_clamped = physical_melt_dissociation_pO2_bar(
        resolved_fO2_log
    )
    return resolved_fO2_log, surface_pO2_bar, was_clamped, floor_notice


MELT_DISSOCIATION_PO2_FLOOR_INVERSION_REASON = (
    "melt_dissociation_pO2_floor_inverted_through_mass_action"
)
COMPILED_SOURCE_ACTIVITY_FLOOR = 1.0e-300
COMPILED_SOURCE_ACTIVITY_FLOOR_REASON = "source_activity_floored"
# Catalog operating-envelope lower bound from
# test_catalog_operating_envelope_no_nonphysical_pressure (1e-12 bar).
# That sweep stays under CATALOG_PHYSICAL_PRESSURE_CEILING_PA; the 1e-30
# floor is 18 dex below the band and is not a certified melt state.
MELT_DISSOCIATION_PO2_MASS_ACTION_CERTIFIED_MIN_BAR = 1.0e-12


def _pO2_is_melt_dissociation_floor(pO2_bar: float) -> bool:
    """True when mass-action pO2 is at or below the b-148 envelope floor.

    ``10**log10(MIN)`` is 9.999e-31 in float64, slightly below the 1e-30
    literal the clamp returns for fO2 < log10(MIN). Equality to MIN would
    miss the exact-edge case that does not set was_clamped.
    """

    try:
        oxygen = float(pO2_bar)
    except (TypeError, ValueError):
        return False
    return math.isfinite(oxygen) and oxygen > 0.0 and (
        oxygen <= MELT_DISSOCIATION_PO2_MIN_BAR
    )


def melt_dissociation_pO2_floor_inversion_notice(
    *,
    species: str,
    pressure_Pa: float,
    pO2_bar_used: float,
    pO2_exponent: float | None,
    pressure_rail: str | None,
    fO2_log: float | None,
    was_clamped: bool,
) -> dict[str, Any] | None:
    """Typed predict-and-flag notice when the pO2 floor inverts p_M.

    Premise: oxide-coupled metal pressure follows mass action
    ``p_M ∝ a * (pO2 / pO2_ref)^n`` with n < 0 (Si n=-1, pO2_ref=1e-9 bar;
    Na n=-0.25, pO2_ref=1 bar; Ellingham gas_fugacity
    ``p_M ∝ (K a^{n_ox} / pO2)^{1/n_M}``, so n_eff = -1/n_M).
    Algebra: at pO2 = MIN = 1e-30 bar, Si's pO2 term is
    (1e-30/1e-9)^{-1} = 1e21; Na's is (1e-30)^{-0.25} = 10^{7.5} ≈ 3.16e7;
    Mg (n_M=2) scales as (pO2)^{-0.5} so MIN vs 1e-9 is 10^{10.5} ≈ 3.16e10.
    Unit check: pO2/pO2_ref is bar/bar dimensionless; P remains Pa.
    Sanity: catalog envelope at 1e-12 bar keeps Si ~1e-8 Pa; the floor
    lands Si at ~7e9 Pa (above CATALOG_PHYSICAL_PRESSURE_CEILING_PA).
    Positive-n carriers (AlO2 n=+0.25) shrink at the floor — not inversion.
    Every oxygen-dependent provider channel now uses the same surface pO2,
    including Fe and SiO. They receive this notice when the shared surface
    value reaches the floor, regardless of overhead transport pO2.

    Predict-and-flag: the number stays; the notice carries the original
    reason, authority_level, and certified pO2 band. Do not retune MIN.
    """

    if not _pO2_is_melt_dissociation_floor(pO2_bar_used):
        return None
    if pO2_exponent is not None:
        try:
            exponent = float(pO2_exponent)
        except (TypeError, ValueError):
            exponent = None
        else:
            if not math.isfinite(exponent) or exponent >= 0.0:
                return None
    elif str(pressure_rail or "") not in {
        "gas_fugacity",
        "liquid_oxide_standard_reaction",
        "gas_rail_liquid_oxide_standard_reaction",
    }:
        return None
    try:
        pressure = float(pressure_Pa)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(pressure) or pressure <= 0.0:
        return None
    fO2_payload: float | None
    try:
        fO2_payload = float(fO2_log) if fO2_log is not None else None
    except (TypeError, ValueError):
        fO2_payload = None
    if fO2_payload is not None and not math.isfinite(fO2_payload):
        fO2_payload = None
    return {
        "reason": MELT_DISSOCIATION_PO2_FLOOR_INVERSION_REASON,
        "authority_level": "extrapolated",
        "certified_band": {
            "pO2_bar": (
                MELT_DISSOCIATION_PO2_MASS_ACTION_CERTIFIED_MIN_BAR,
                MELT_DISSOCIATION_PO2_MAX_BAR,
            )
        },
        "pO2_bar_used": float(pO2_bar_used),
        "envelope_bar": (
            MELT_DISSOCIATION_PO2_MIN_BAR,
            MELT_DISSOCIATION_PO2_MAX_BAR,
        ),
        "fO2_log": fO2_payload,
        "was_clamped": bool(was_clamped),
        "species": str(species),
        "pressure_Pa": pressure,
        "pO2_exponent": (
            None if pO2_exponent is None else float(pO2_exponent)
        ),
        "pressure_rail": str(pressure_rail or "") or None,
    }


def _attach_pO2_floor_inversion_notices(
    *,
    vapor_pressures: dict[str, float],
    vapor_pressure_sources: dict[str, str],
    vapor_pressure_provenance: dict[str, dict[str, Any]],
    fO2_log: float | None,
    was_clamped: bool,
) -> dict[str, dict[str, Any]]:
    """Single choke: flag published channel pressures that used the pO2 floor."""

    notices: dict[str, dict[str, Any]] = {}
    token = MELT_DISSOCIATION_PO2_FLOOR_INVERSION_REASON
    for species, pressure_Pa in vapor_pressures.items():
        provenance = vapor_pressure_provenance.get(species) or {}
        notice = melt_dissociation_pO2_floor_inversion_notice(
            species=str(species),
            pressure_Pa=float(pressure_Pa),
            pO2_bar_used=float(provenance.get("pO2_bar") or 0.0),
            pO2_exponent=provenance.get("pO2_exponent"),
            pressure_rail=provenance.get("pressure_rail"),
            fO2_log=fO2_log,
            was_clamped=was_clamped,
        )
        if notice is None:
            continue
        notices[str(species)] = notice
        provenance["floor_inversion_notice"] = notice
        # Public carrier extra copies provenance["extrapolation_notice"]
        # (request.py). Dual-write so wall/Pareto see the existing
        # reason/authority/band without a new result field. Do not replace
        # a temperature-range notice already on that key.
        if provenance.get("extrapolation_notice") is None:
            provenance["extrapolation_notice"] = notice
        vapor_pressure_provenance[str(species)] = provenance
        source = str(vapor_pressure_sources.get(species) or "")
        if source and token not in source.split(":"):
            vapor_pressure_sources[species] = f"{source}:{token}"
    return notices


def _vapor_pressure_temperature_extrapolation_notice(
    *,
    temperature_K: float,
    valid_range_K: tuple[float, float],
    reason: str,
) -> dict[str, Any]:
    band = (float(valid_range_K[0]), float(valid_range_K[1]))
    return {
        "temperature_K": float(temperature_K),
        "valid_range_K": band,
        "authority_level": "extrapolated",
        "certified_band": {"temperature_K": band},
        "reason": reason,
    }


class VaporPressureComputationError(RuntimeError):
    """Raised when vapor-pressure math cannot produce an authoritative value."""


class VaporPressureRangeError(VaporPressureComputationError):
    """A requested Antoine pressure lies outside its certified source range."""

    terminal_refusal = True


class VaporPressureNumericalOverflowError(OverflowError):
    """Typed recipe-physics overflow from vapor-pressure exponentiation."""


class VaporPressureFallbackWarning(RuntimeWarning):
    """Pseudo VapoRock curve-fit fallback is being used for vapor pressure."""


class HighUncertaintyVaporPressureFallbackWarning(VaporPressureFallbackWarning):
    """High-residual or low-confidence pseudo VapoRock fallback was used."""


FIT_TARGET_PURE_COMPONENT = "pure_component_psat"
FIT_TARGET_PSEUDO_VAPOROCK = "pseudo_psat_backsolved_from_vaporock"
FIT_TARGET_STANDARD_REACTION = "standard_reaction_term"
COEFF_BLOCK_ANTOINE = "antoine"
COEFF_BLOCK_PURE_COMPONENT = "pure_component_antoine"
GAS_RAIL_STANDARD_REACTION_KEY = "gas_rail_standard_reaction"
LIQUID_OXIDE_STANDARD_REACTION_KEY = "liquid_oxide_standard_reaction"
RECONSTRUCTED_VAPOR_PRESSURE_SEGMENT_KEY = (
    "reconstructed_vapor_pressure_segment"
)
VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG = (
    "authority_limited_by_reconstructed_vapor_pressure_segment"
)
VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_STATUS = "reconstructed_limited"
PSEUDO_VAPOROCK_CURVE_FIT_SOURCE = "vaporock_backsolved_curve_fit"
ELLINGHAM_STANDARD_PRESSURE_PA = PA_PER_BAR
# A computed partial pressure at or below this floor is left out of
# vapor_pressures_Pa. The omission record is the proof; absence alone is not.
VAPOR_PRESSURE_REPORTING_THRESHOLD_PA = 1e-15
_BUILTIN_VAPOR_SOURCE_CLASSES = frozenset(
    {
        "builtin_authoritative",
        "builtin_extrapolation_limited",
        "builtin_fallback",
    }
)


def _fit_target(row: Mapping[str, Any] | None) -> str:
    return str((row or {}).get("fit_target", "") or "").strip()


def _publishes_vapor_pressure(
    pressure_Pa: float, *, retain_subthreshold: bool
) -> bool:
    """True when this computed pressure is copied onto vapor_pressures_Pa."""

    return pressure_Pa > 0.0 and (
        retain_subthreshold
        or pressure_Pa > VAPOR_PRESSURE_REPORTING_THRESHOLD_PA
    )


def _record_reporting_threshold_omission(
    omissions: dict[str, dict[str, Any]],
    species: str,
    pressure_Pa: float,
    *,
    field: str,
    pressure_rail: str,
) -> None:
    """Record a species evaluated on this call and found at or below the floor.

    Negative pressure fails the positivity gate and is not this record.
    A species skipped before a pressure exists gets no record.
    """

    if (
        not math.isfinite(pressure_Pa)
        or pressure_Pa < 0.0
        or pressure_Pa > VAPOR_PRESSURE_REPORTING_THRESHOLD_PA
    ):
        return
    omissions[str(species)] = {
        "species": str(species),
        "reporting_threshold_Pa": VAPOR_PRESSURE_REPORTING_THRESHOLD_PA,
        "computed_pressure_Pa": float(pressure_Pa),
        "field": field,
        "pressure_rail": pressure_rail,
    }


def _gas_rail_standard_reaction_block(
    row: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Optional liquid-oxide standard reaction for the gas rail only.

    Used by Ca/Mg two-rail metals: condensed pure-component Antoine is
    preserved below boiling; above boiling the solid-oxide Ellingham gas
    term is replaced by a liquid-oxide standard reaction that matches the
    pure-liquid Raoultian activity basis.

    Demoted blocks (``status: dormant_*`` / ``authoritative: false``) stay in
    YAML as provenance but do not select the gas-rail path — Builtin then uses
    gas_fugacity above the metal boil.
    """

    block = (row or {}).get(GAS_RAIL_STANDARD_REACTION_KEY)
    if not _is_mapping(block):
        return None
    if not _gas_rail_block_is_authoritative(block):
        return None
    return block


def _liquid_oxide_standard_reaction_block(
    row: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Optional full-T liquid-oxide standard reaction for oxide-coupled metal P.

    Used by Al/Ti/Cr/Mn: pure-component Antoine remains the pure-metal Psat
    sidecar (NBP/NIST ground truth); oxide-coupled runtime pressure uses this
    liquid-standard term instead of solid-oxide Ellingham × activity.
    """

    block = (row or {}).get(LIQUID_OXIDE_STANDARD_REACTION_KEY)
    return block if _is_mapping(block) else None

def _o2_channel_term_and_potential(
    *,
    pO2_exponent: float,
    pO2_bar: float,
    pO2_reference_bar: float,
    temperature_K: float,
    reaction_plane: str,
) -> tuple[CompiledReactionTerm | None, GasChannelPotential | None]:
    """Route a legacy linear-space rail's O2 dependence through channel #1.

    The owner-gated O2 factory validates finite-positive oxygen and records
    a notice outside its stated evaluator band. The returned potential keeps
    the actual input; mass action applies ``(p / p_ref) ** e`` with bar/bar
    dimensionless. In-band results retain the pre-migration IEEE identity.

    Returns ``(None, None)`` for a zero exponent (no O2 dependence).
    """

    from simulator.vapour_rail.channels import (
        compile_o2_channel_term,
        o2_potential_from_pO2_bar,
    )

    exponent = float(pO2_exponent)
    if not exponent:
        return None, None
    p_ref = max(1e-30, float(pO2_reference_bar) or 1.0)
    term = compile_o2_channel_term(
        signed_nu_o2=-exponent,
        target_nu=1.0,
        reaction_plane=reaction_plane,
    )
    potential = o2_potential_from_pO2_bar(
        pO2_bar=float(pO2_bar),
        temperature_K=float(temperature_K),
        reaction_plane=reaction_plane,
        pO2_reference_bar=p_ref,
    )
    return term, potential


def _standard_reaction_pressure_Pa(
    *,
    P_reference_Pa: float,
    oxide_activity_value: float,
    activity_exponent: float,
    o2_term: CompiledReactionTerm | None,
    o2_potential: GasChannelPotential | None,
) -> tuple[float, float, bool]:
    """Return (P_eq_Pa, activity_factor, pO2_scaled) for a standard reaction.

    t-571: the O2 factor arrives as a typed channel term + owner-gated
    potential (see :func:`_o2_channel_term_and_potential`) and is applied
    through :func:`channel_linear_mass_action_factor` — the channel
    interface's linear-composer form, bit-identical to the pre-migration
    ``(p_clamped / p_ref) ** e``.
    """

    from simulator.vapour_rail.channels import channel_linear_mass_action_factor

    activity_factor = max(float(oxide_activity_value), 0.0) ** float(
        activity_exponent
    )
    P_eq_Pa = float(P_reference_Pa) * activity_factor
    pO2_scaled = False
    if o2_term is not None:
        # b-148: the physical melt pO2 envelope is applied inside the
        # channel factory — never mass-action a float sentinel (1e300)^n
        # through positive-n carriers (AlO2, CrO2, …).
        P_eq_Pa *= channel_linear_mass_action_factor(o2_term, o2_potential)
        pO2_scaled = True
    return P_eq_Pa, activity_factor, pO2_scaled


def _compiled_source_reaction_basis(
    catalog: Any,
    compiled_species: Any,
) -> dict[str, Any] | None:
    """Read one selected catalog reaction and derive its provider powers.

    For ``q A + ... -> nu V + nu_O2 O2 + ...``, equilibrium gives
    ``P_V ∝ a_A**(q/nu) * pO2**(-nu_O2/nu)``.  The coefficients are ratios
    of reaction extents and are dimensionless.  Reading the selected source
    reaction keeps the provider's activity and oxygen powers tied to the same
    formula units and reaction as the catalog K.
    """

    reaction_id = getattr(compiled_species, "source_reaction_id", None)
    if not reaction_id:
        return None
    payload = getattr(catalog, "_catalog_payload", None)
    if not isinstance(payload, Mapping):
        raise VaporPressureComputationError(
            f"{compiled_species.species_id}: source reaction catalog payload is missing"
        )
    families = payload.get("families")
    family = families.get(compiled_species.family_id) if isinstance(families, Mapping) else None
    physical = family.get("physical_properties") if isinstance(family, Mapping) else None
    species_rows = physical.get("species") if isinstance(physical, Mapping) else None
    row = species_rows.get(compiled_species.species_id) if isinstance(species_rows, Mapping) else None
    reactions = row.get("source_reactions") if isinstance(row, Mapping) else None
    matches = (
        [
            reaction
            for reaction in reactions
            if isinstance(reaction, Mapping)
            and reaction.get("id") == reaction_id
        ]
        if isinstance(reactions, list)
        else []
    )
    if len(matches) != 1:
        raise VaporPressureComputationError(
            f"{compiled_species.species_id}: selected source reaction "
            f"{reaction_id!r} must resolve once"
        )
    reaction = matches[0]
    reactants = reaction.get("reactants")
    products = reaction.get("products")
    if not isinstance(reactants, list) or not isinstance(products, list):
        raise VaporPressureComputationError(
            f"{compiled_species.species_id}: source reaction sides are malformed"
        )

    from simulator.vapour_rail.catalog import _strip_phase_suffix

    def coefficient(side: list[Any], formula: str) -> float:
        wanted = _strip_phase_suffix(formula)
        total = 0.0
        for participant in side:
            if not isinstance(participant, Mapping):
                raise VaporPressureComputationError(
                    f"{compiled_species.species_id}: source reaction participant is malformed"
                )
            if _strip_phase_suffix(str(participant.get("formula") or "")) != wanted:
                continue
            try:
                amount = float(participant.get("stoichiometry"))
            except (TypeError, ValueError, OverflowError) as exc:
                raise VaporPressureComputationError(
                    f"{compiled_species.species_id}: source reaction coefficient is malformed"
                ) from exc
            if not math.isfinite(amount) or amount <= 0.0:
                raise VaporPressureComputationError(
                    f"{compiled_species.species_id}: source reaction coefficient must be finite and positive"
                )
            total += amount
        return total

    target_formula = str(compiled_species.formula)
    target_nu = coefficient(products, target_formula)
    if target_nu <= 0.0:
        raise VaporPressureComputationError(
            f"{compiled_species.species_id}: source reaction has no target-vapor product"
        )
    nu_o2 = coefficient(products, "O2") - coefficient(reactants, "O2")
    declaration = getattr(compiled_species, "source_reaction_activity", None)
    activity_input = reaction.get("activity_input")
    activity_component_id = None
    activity_standard_state = None
    if isinstance(activity_input, Mapping):
        raw_component_id = activity_input.get("component_id")
        if not isinstance(raw_component_id, str) or not raw_component_id.strip():
            raise VaporPressureComputationError(
                f"{compiled_species.species_id}: source activity component is malformed"
            )
        activity_component_id = raw_component_id.strip()
        raw_standard_state = activity_input.get("standard_state")
        if isinstance(raw_standard_state, Mapping):
            activity_standard_state = raw_standard_state
    elif declaration is not None:
        activity_component_id = str(declaration.component_id)
    activity_nu = (
        coefficient(reactants, activity_component_id)
        if activity_component_id is not None
        else 0.0
    )
    if activity_component_id is not None and activity_nu <= 0.0:
        raise VaporPressureComputationError(
            f"{compiled_species.species_id}: declared activity component is not consumed by its source reaction"
        )
    activity_exponent = activity_nu / target_nu
    pO2_exponent = -nu_o2 / target_nu

    activity_reference = None
    if activity_standard_state is not None:
        activity_reference = {
            "component_id": activity_component_id,
            "phase": str(activity_standard_state.get("phase") or ""),
            "convention": str(
                activity_standard_state.get("convention") or ""
            ),
            "component_basis": str(
                activity_standard_state.get("component_basis") or ""
            ),
        }
    elif declaration is not None:
        standard_state = declaration.standard_state
        activity_reference = {
            "component_id": activity_component_id,
            "phase": str(standard_state.phase),
            "convention": str(standard_state.convention),
            "component_basis": str(standard_state.component_basis),
        }

    # The source K may declare its phase on the selected reaction, or the
    # corresponding provider reaction formula may identify the reactant phase.
    # Do not infer a grounded liquid K from an activity's phase label alone.
    activity_reactant_formula = next(
        (
            str(participant.get("formula"))
            for participant in reactants
            if isinstance(participant, Mapping)
            and activity_component_id is not None
            and _strip_phase_suffix(
                str(participant.get("formula") or "")
            )
            == _strip_phase_suffix(activity_component_id)
        ),
        None,
    )
    K_phase = None
    K_standard_state = reaction.get("thermodynamic_standard_state")
    if isinstance(K_standard_state, Mapping) and K_standard_state.get("phase"):
        K_phase = str(K_standard_state["phase"])
    display_reaction = row.get("reaction") if isinstance(row, Mapping) else None
    display_formula = (
        display_reaction.get("formula")
        if isinstance(display_reaction, Mapping)
        else None
    )
    K_phase_formula = None
    phase_tokens = {
        "l": "liquid",
        "liq": "liquid",
        "liquid": "liquid",
        "s": "crystalline",
        "cr": "crystalline",
        "solid": "crystalline",
    }
    if activity_reactant_formula is not None:
        import re

        match = re.fullmatch(
            r"([A-Za-z][A-Za-z0-9.]*)\(([^()]*)\)",
            activity_reactant_formula,
        )
        if match is not None:
            K_phase_formula = (
                f"{_strip_phase_suffix(match.group(1))}"
                f"({match.group(2).strip()})"
            )
            if K_phase is None:
                K_phase = phase_tokens.get(match.group(2).strip().lower())
    if isinstance(display_formula, str):
        import re

        activity_formula = (
            _strip_phase_suffix(activity_component_id)
            if activity_component_id is not None
            else target_formula
        )
        for match in re.finditer(r"([A-Za-z][A-Za-z0-9.]*)\(([^()]*)\)", display_formula):
            if _strip_phase_suffix(match.group(1)) == activity_formula:
                K_phase_formula = f"{activity_formula}({match.group(2).strip()})"
                if K_phase is None:
                    K_phase = phase_tokens.get(match.group(2).strip().lower())
                break

    return {
        "reaction": reaction,
        "target_formula": target_formula,
        "target_stoichiometry": target_nu,
        "activity_component_id": activity_component_id,
        "activity_stoichiometry": activity_nu,
        "activity_exponent": activity_exponent,
        "pO2_exponent": pO2_exponent,
        "activity_reference": activity_reference,
        "K_reference_phase": K_phase,
        "K_reference_formula_unit": (
            K_phase_formula
            or activity_reactant_formula
            or activity_component_id
        ),
        "display_reaction_formula": display_formula,
    }


def _liquid_melt_activity_for_component(
    oxide_activity: Any,
    component_id: str,
) -> float:
    """Return the melt activity on the source reaction's declared formula unit."""

    from simulator.vapour_rail.catalog import _strip_phase_suffix

    component = _strip_phase_suffix(component_id)
    if component == oxide_activity.parent_oxide:
        return float(oxide_activity.thermodynamic_parent_activity())
    if component == single_cation_component_formula(
        oxide_activity.parent_oxide
    ):
        return float(oxide_activity.activity)
    raise VaporPressureComputationError(
        f"declared source activity component {component_id!r} does not match "
        f"melt oxide {oxide_activity.parent_oxide!r} or single-cation "
        f"component {oxide_activity.single_cation_component!r}"
    )


_HIGH_T_FLUX_OXIDES: tuple[str, ...] = (
    "Na2O",
    "K2O",
    "SiO2",
    "FeO",
    "MgO",
    "CaO",
    "Al2O3",
    "TiO2",
)
_HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS: dict[str, dict[str, str]] = {
    "K2O": {
        "authority": "constant_gamma",
        "ruling": "owner 2026-09-26",
        "citation": (
            "c3-owner-ruling-B-spec.md; "
            "../2026-09-26-k-activity-triangulation/"
            "zhang-controller-findings.md#correction"
        ),
        "tracking_id": "t-999",
    },
}

# Same-composition temperature probes for nonconvergence. Inspect the whole
# bounded schedule so a success for one parent cannot hide a farther
# neighbour for another. Points outside [1700, 3000] K are not called; that
# is the datapack domain, and a probe past it is a typed domain refusal
# rather than a gamma observation.
_TEMPERATURE_BRIDGE_OFFSETS_K = (25.0, 50.0, 75.0)
_TEMPERATURE_BRIDGE_MAX_CALLS = 2 * len(_TEMPERATURE_BRIDGE_OFFSETS_K)
_TEMPERATURE_BRIDGE_CAP_K = max(_TEMPERATURE_BRIDGE_OFFSETS_K)
# Warn beyond two probe spacings (2 × 25 K = 50 K); the hard cap is the
# full schedule span (3 × 25 K = 75 K). Both limits follow the probe schedule.
_TEMPERATURE_BRIDGE_SPACING_K = min(
    right - left
    for left, right in zip(
        _TEMPERATURE_BRIDGE_OFFSETS_K,
        _TEMPERATURE_BRIDGE_OFFSETS_K[1:],
    )
)
_TEMPERATURE_BRIDGE_FAR_ANCHOR_WARNING_GAP_K = (
    2 * _TEMPERATURE_BRIDGE_SPACING_K
)

# One diagnostic-tier data table. This is the warning threshold suggested
# by d-175, not an accuracy calibration or a ceiling on projected solves.
_PROJECTED_COMPOSITION_WARNING_TIERS = (
    {
        "flag": "projected_composition_high_omission",
        "above_omitted_wt_pct": 5.0,
        "provenance": "owner d-175 / b-921 round 4 brief, 2026-10-18: flag above 5 wt%; no solve cap",
    },
)

# Gamma(KO0.5) is read from the production bridge's activity_coefficients row.
# Its activity is the square root of the K2O parent activity, and its x is the
# single-cation mole fraction: K cation moles divided by all cation moles.
# The Zhang anchor passes composition_kg in oxide wt% (the eight supported
# oxides from the bridge test); the bridge converts that mass basis to moles.
# Activity and mole fraction are both dimensionless, so their ratio Gamma is
# dimensionless too. This reproduces the wording-file sanity values: D066 is
# 1.67e-6 / 9.44e-6 and published-core is 3.5e-9 / 2.4e-8 at 1473 / 1673 K.
# The content digest keys each evaluation so packs sharing a model id cannot
# reuse one another's numbers.
_K2O_PACK_EVALUATIONS_BY_DIGEST: dict[str, dict[str, Any]] = {
    "ae979b68295f6e653fb1c37d6b381f06cb0be8d4c5b421e673420a6e4596357c": {
        "pack_alias": "published-core",
        "model_id": "IMCC-SF04",
        "pack_version": "1.0.2",
        "gamma_ko0_5_by_temperature_K": {
            1473.15: "3.5e-9",
            1673.15: "2.4e-8",
        },
        "kcaal_si2o7_active_by_temperature_K": {
            1473.15: True,
            1673.15: True,
        },
    },
    "02c88c04fe09f8f494adda8a76e1f95fee536d11b2b6d66639aaea097fce5e75": {
        "pack_alias": "default",
        "model_id": "IMCC-SF04-D066",
        "pack_version": "1.0.3-d066-v1",
        "gamma_ko0_5_by_temperature_K": {
            1473.15: "1.67e-6",
            1673.15: "9.44e-6",
        },
        "kcaal_si2o7_active_by_temperature_K": {
            1473.15: False,
            1673.15: False,
        },
    },
}


def _k2o_authority_exclusion_for_pack_digest(
    pack_digest: str | None,
    model_id: str | None,
    pack_version: str | None,
    *,
    activity_step_dex: float | None = None,
) -> dict[str, str]:
    """Build the retained K2O ruling notice from the loaded pack evaluation."""

    exclusion = dict(_HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS["K2O"])
    evaluation = _K2O_PACK_EVALUATIONS_BY_DIGEST.get(str(pack_digest or ""))
    if evaluation is None:
        reason = (
            "K2O remains excluded from the openimcc activity authority above "
            "the cap by owner ruling of 2026-09-26, retained pending "
            "re-evaluation under the D066 pack (t-1194); no evaluation exists "
            f"for this pack (model id {model_id!r}, version {pack_version!r}, "
            f"digest {pack_digest!r}). Constant-gamma K is also uncertified "
            "(t-999)."
        )
    else:
        loaded_gamma = evaluation["gamma_ko0_5_by_temperature_K"]
        loaded_active = evaluation["kcaal_si2o7_active_by_temperature_K"]

        def complex_state(active: bool) -> str:
            return "active" if active else "inactive"

        reason = (
            "K2O remains excluded from the openimcc activity authority above "
            "the cap by owner ruling of 2026-09-26, retained pending "
            "re-evaluation under the D066 pack (t-1194). The original ruling "
            "was established using published-core. For loaded pack "
            f"{evaluation['pack_alias']} ({model_id}, version {pack_version}, "
            f"digest {pack_digest}), "
            "KCaAlSi2O7 is "
            f"{complex_state(loaded_active[1473.15])} at 1473 K and "
            f"{complex_state(loaded_active[1673.15])} at 1673 K, with "
            "Gamma(KO0.5) values "
            f"{loaded_gamma[1473.15]} and {loaded_gamma[1673.15]}. "
            "Zhang et al. (2021, ACS Earth Space Chem.) measured "
            "alpha*Gamma(KO0.5) = 6.9e-8 at 1473 K and 1.11e-6 at "
            "1673 K for the cited N-MORB-like basalt."
        )
        if activity_step_dex is not None:
            reason += (
                " At this evaluated above-cap input, the OpenIMCC over "
                "constant-gamma K2O activity step is "
                f"{activity_step_dex:+.2f} dex."
            )
        reason += " Constant-gamma K is also uncertified (t-999)."
    exclusion["reason"] = reason
    return exclusion


# d-207 ("Move activity only", 2026-10-20): keep SiO evolution and the vapour
# channels on the builtin analytical model through this boundary, then select
# OpenIMCC above it pending investigation of OpenIMCC's 1700-1950 K SiO
# under-prediction. This source-selection boundary is not a VapoRock band edge.
BUILTIN_VAPOUR_CHANNEL_SWITCH_K = 1950.0
# Same physical outcome as _internal_analytical_equilibrium's cold path.
# simulator.evaporation accepts an empty pressure map below this limit only
# when the equilibrium diagnostic carries this exact token. The subprocess
# projection reads the token; it does not grow a second temperature check.
BUILTIN_VAPOR_BELOW_400K_ZERO_REASON = "internal_analytical_below_400K"


def openimcc_binding_selected_by_inputs(
    *,
    temperature_K: float,
    controls: Mapping[str, Any],
    quantity_class: str = "activity",
) -> bool:
    if quantity_class not in {"activity", "vapour"}:
        raise ValueError(f"Unknown OpenIMCC quantity class: {quantity_class!r}")
    mode = normalize_high_t_melt_activity(
        controls.get("high_t_melt_activity", "openimcc")
    )
    if mode != "openimcc":
        return False
    if quantity_class == "vapour":
        return temperature_K > BUILTIN_VAPOUR_CHANNEL_SWITCH_K
    return temperature_K >= openimcc_bridge._temperature_domain_K()[0]


def _high_t_composition_vector(composition_mol: Mapping[str, float]) -> dict[str, float]:
    return {
        parent: fraction
        for parent, fraction in single_cation_mole_fractions(composition_mol).items()
        if parent in _HIGH_T_FLUX_OXIDES
    }


def _same_composition_temperature_bridge(
    composition_mol: Mapping[str, float],
    temperature_K: float,
    refusal_types: tuple[type[BaseException], ...],
    *,
    activity_basis_mol: Mapping[str, float],
) -> dict[str, Any]:
    """Resolve each parent's bracketed or nearest gamma on the T schedule."""

    from simulator.melt_backend.openimcc_bridge import evaluate_cleaned_melt

    points: list[tuple[float, dict[str, float]]] = []
    attempted: list[float] = []
    domain_low, domain_high = openimcc_bridge._temperature_domain_K()

    for offset in _TEMPERATURE_BRIDGE_OFFSETS_K:
        if len(attempted) >= _TEMPERATURE_BRIDGE_MAX_CALLS:
            break
        for sign in (1.0, -1.0):
            if len(attempted) >= _TEMPERATURE_BRIDGE_MAX_CALLS:
                break
            probe_T = float(temperature_K) + sign * float(offset)
            if probe_T < domain_low or probe_T > domain_high:
                continue
            if abs(probe_T - float(temperature_K)) > _TEMPERATURE_BRIDGE_CAP_K:
                continue
            attempted.append(probe_T)
            try:
                cleaned = evaluate_cleaned_melt(
                    composition_mol=composition_mol,
                    temperature_K=probe_T,
                    allow_extrapolation=False,
                )
            except refusal_types:
                continue
            probe_authority = {
                "provider": "openimcc",
                "activities_by_oxide": {
                    oxide: float(activity)
                    for oxide, activity in cleaned.single_cation_activities.items()
                },
                "openimcc_pack_model_id": cleaned.bridge.pack_model_id,
                "openimcc_pack_version": cleaned.bridge.pack_version,
                "openimcc_pack_digest": cleaned.bridge.pack_digest,
            }
            gammas: dict[str, float] = {}
            for oxide in probe_authority["activities_by_oxide"]:
                if oxide in _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS:
                    continue
                activity = _high_t_activity_for_parent(
                    oxide,
                    activity_basis_mol,
                    temperature_K=probe_T,
                    authority=probe_authority,
                )
                if (
                    activity is None
                    or activity.activity_model != "openimcc_single_cation_activity"
                    or not (activity.effective_gamma > 0.0)
                ):
                    continue
                gammas[oxide] = float(activity.effective_gamma)
            if gammas:
                points.append((probe_T, gammas))
    continuations_by_parent: dict[str, dict[str, Any]] = {}
    parents = {oxide for _probe_T, gammas in points for oxide in gammas}
    for oxide in sorted(parents):
        observations = [
            (probe_T, gammas[oxide])
            for probe_T, gammas in points
            if oxide in gammas
        ]
        target_T = float(temperature_K)
        lower = min(
            (point for point in observations if point[0] < target_T),
            key=lambda point: abs(point[0] - target_T),
            default=None,
        )
        upper = min(
            (point for point in observations if point[0] > target_T),
            key=lambda point: abs(point[0] - target_T),
            default=None,
        )
        lower_gap_K = abs(lower[0] - target_T) if lower is not None else None
        upper_gap_K = abs(upper[0] - target_T) if upper is not None else None
        lower_in_span = (
            lower is not None and lower_gap_K <= _TEMPERATURE_BRIDGE_CAP_K
        )
        upper_in_span = (
            upper is not None and upper_gap_K <= _TEMPERATURE_BRIDGE_CAP_K
        )
        if lower_in_span and upper_in_span:
            lower_T, lower_gamma = lower
            upper_T, upper_gamma = upper
            # Regular-solution behaviour gives RT ln(gamma) ~= W, so
            # ln(gamma) ~= W/(R T) is approximately linear in 1/T. For
            # x=1/T, alpha=(x_target-x_upper)/(x_lower-x_upper), and
            # ln(gamma_target)=alpha ln(gamma_lower)+(1-alpha)ln(gamma_upper).
            # Each x has units K^-1; alpha and gamma are dimensionless. If
            # the target equals an anchor, or the anchors coincide, the limit
            # is that anchor's gamma. At h133 quantized SiO2, the 2303.15 K
            # and 2403.15 K anchors give 0.020802418536658367 at 2378.15 K,
            # close to its independent warm-solver activity 0.02080166433881563;
            # fixed composition makes interpolating ln(activity) equivalent.
            if lower_T == upper_T or target_T == lower_T:
                gamma = float(lower_gamma)
            elif target_T == upper_T:
                gamma = float(upper_gamma)
            else:
                target_inverse_T = 1.0 / target_T
                lower_inverse_T = 1.0 / lower_T
                upper_inverse_T = 1.0 / upper_T
                lower_weight = (
                    (target_inverse_T - upper_inverse_T)
                    / (lower_inverse_T - upper_inverse_T)
                )
                gamma = math.exp(
                    lower_weight * math.log(float(lower_gamma))
                    + (1.0 - lower_weight) * math.log(float(upper_gamma))
                )
            continuations_by_parent[oxide] = {
                "method": "interpolated_converged_temperature_neighbors",
                "gamma": gamma,
                "lower_anchor_temperature_K": float(lower_T),
                "upper_anchor_temperature_K": float(upper_T),
                "lower_anchor_gap_K": float(lower_gap_K),
                "upper_anchor_gap_K": float(upper_gap_K),
            }
        else:
            available = [
                point for point, in_span in (
                    (lower, lower_in_span), (upper, upper_in_span),
                )
                if point is not None and in_span
            ]
            if not available:
                continue
            anchor_temperature_K, gamma = min(
                available,
                key=lambda point: abs(point[0] - target_T),
            )
            anchor_gap_K = abs(anchor_temperature_K - target_T)
            continuations_by_parent[oxide] = {
                "method": "nearest_converged_temperature_neighbor",
                "gamma": float(gamma),
                "anchor_temperature_K": float(anchor_temperature_K),
                "anchor_gap_K": float(anchor_gap_K),
            }
    return {
        "call_count": len(attempted),
        "attempted_temperatures_K": attempted,
        "cap_K": _TEMPERATURE_BRIDGE_CAP_K,
        "continuations_by_parent": continuations_by_parent,
    }


def _openimcc_parent_activity_fallback_notice(
    parent_oxide: str,
    *,
    missing: bool,
    reason: str,
    number_authority: str,
) -> dict[str, Any]:
    code = (
        "openimcc_parent_activity_missing_table_fallback"
        if missing
        else "openimcc_parent_activity_zero_table_fallback"
    )
    message = (
        f"{code}: parent_oxide={parent_oxide}; reason={reason}; "
        f"number_authority={number_authority}"
    )
    return {
        "kind": "high_t_melt_activity_parent_activity_fallback",
        "type": "typed_notice",
        "code": code,
        "flag": code,
        "authority": "extrapolated",
        "parent": parent_oxide,
        "reason": reason,
        "number_authority": number_authority,
        "evidence_tier": "PREDICT_AND_FLAG",
        "message": message,
    }


def _build_high_t_melt_activity_authority(
    *,
    composition_mol: Mapping[str, float],
    temperature_K: float,
    controls: Mapping[str, Any],
    below_cap_fe_activity: float,
    below_cap_fe_activity_basis: str,
) -> dict[str, Any] | None:
    """Resolve melt activity once; the quantity gate controls its pressure use."""

    if not openimcc_binding_selected_by_inputs(
        temperature_K=temperature_K,
        controls=controls,
        quantity_class="activity",
    ):
        return None
    mode = "openimcc"

    base: dict[str, Any] = {
        "schema": "high_t_melt_activity.v1",
        "requested": mode,
        "temperature_K": float(temperature_K),
        # Preserve the legacy metadata keys consumed by runner fixtures.
        "vaporock_cap_K": float(BUILTIN_VAPOUR_CHANNEL_SWITCH_K),
        "above_vaporock_cap": temperature_K > BUILTIN_VAPOUR_CHANNEL_SWITCH_K,
        "fallback": False,
        "provider": "openimcc",
        "composition_policy": {},
        "notices": [],
        "seam": {},
        "authority_exclusions": {},
        # These v1 diagnostic slots remain stable, but no call history is
        # retained or reported as a refusal streak.
        "consecutive_refusal_count": 0,
        "last_extrapolated_gamma_by_parent": {},
    }
    vapour_selected = openimcc_binding_selected_by_inputs(
        temperature_K=temperature_K, controls=controls, quantity_class="vapour",
    )
    certificates: dict[str, Any] = {}
    base["certified_effective_gamma_by_parent"] = certificates
    from simulator.melt_backend.openimcc_bridge import (
        _IMCC_REFUSAL_ERROR_TYPE,
        _cleaned_melt_projection,
        OpenImccCompositionPolicyRefusal,
        OpenImccUnavailableError,
        evaluate_cleaned_melt,
    )

    expected_refusal_types = (
        OpenImccCompositionPolicyRefusal,
        OpenImccUnavailableError,
    )
    if _IMCC_REFUSAL_ERROR_TYPE is not None:
        expected_refusal_types += (_IMCC_REFUSAL_ERROR_TYPE,)
    solve_composition = composition_mol
    projection_notice = None
    projection_classification = None
    try:
        try:
            cleaned = evaluate_cleaned_melt(
                composition_mol=solve_composition,
                temperature_K=temperature_K,
                allow_extrapolation=temperature_K > openimcc_bridge._temperature_domain_K()[1],
            )
        except OpenImccCompositionPolicyRefusal as policy_refusal:
            if policy_refusal.code != "openimcc_projection_over_threshold":
                raise
            # d-175 (2026-10-18): composition coverage is not a numerical
            # gap. Reuse OpenIMCC's projection (including Fe2O3 -> FeO) and
            # solve the remaining oxide basis at the actual T. Its existing
            # mole -> wt% conversion normalizes the retained mass to 100%:
            # w'_i = 100 m_i / sum(retained m), all masses in kg, so w' is
            # wt%. On the folded-iron basis, omitting fraction f of that
            # represented mass rescales retained weights by 1/(1-f); f -> 0
            # recovers the unprojected folded-iron input. Reported omitted
            # wt% uses the original source mass (before the iron fold).
            # This removes the omitted components' interactions, not their
            # ledger mass.
            # A fresh equilibrium tracks current T and retained chemistry;
            # a frozen gamma can drift for hundreds of kelvin and cannot.
            # Activities keep the projected pure-liquid reference. Reporting
            # gamma_eff = a_projected / X_bulk_single absorbs the changed
            # cation denominator; do NOT dilute a by (1-f), a mass fraction
            # rather than a cation fraction. Then gamma_eff*X_bulk returns
            # a_projected exactly (all dimensionless). The omitted chemistry
            # is unmodelled, so this is extrapolated, never a certificate.
            _, solve_composition = _cleaned_melt_projection(composition_mol)
            projection_classification = dict(
                policy_refusal.diagnostics["composition_projection_classification"]
            )
            projection_notice = {
                "code": "projected_composition_solve",
                "method": "projected_composition_solve",
                "authority": "extrapolated",
                "temperature_K": float(temperature_K),
                "omitted_component_wt_pct": dict(
                    projection_classification["dropped_component_wt_pct"]
                ),
                "omitted_total_wt_pct": projection_classification["dropped_total_wt_pct"],
                "projection_threshold_wt_pct": projection_classification["threshold_wt_pct"],
                "original_refusal": {
                    "code": policy_refusal.code,
                    "type": type(policy_refusal).__name__,
                    "detail": str(policy_refusal),
                },
            }
            projection_notice["warning_tiers"] = [
                dict(tier) for tier in _PROJECTED_COMPOSITION_WARNING_TIERS
                if projection_notice["omitted_total_wt_pct"] > tier["above_omitted_wt_pct"]
            ]
            base["projected_composition_solve"] = projection_notice
            base["notices"].append(projection_notice)
            cleaned = evaluate_cleaned_melt(
                composition_mol=solve_composition,
                temperature_K=temperature_K,
                allow_extrapolation=temperature_K > openimcc_bridge._temperature_domain_K()[1],
            )
    except expected_refusal_types as exc:
        code = str(getattr(exc, "code", "openimcc_evaluation_refused"))
        diagnostics = getattr(exc, "diagnostics", {})
        classification = (
            diagnostics.get("composition_projection_classification")
            if isinstance(diagnostics, Mapping)
            else None
        )
        fallback_reason = {
            "code": code,
            "type": type(exc).__name__,
            "detail": str(exc),
        }
        if code == "imcc_nonconvergence" or isinstance(exc, OpenImccUnavailableError):
            base["backend_failure_disposition"] = code
        fallback_notice = {
            "code": code,
            "reason": code,
            "authority": "extrapolated",
            "message": str(exc),
        }
        if isinstance(diagnostics, Mapping):
            for residual_key in ("residual_inf", "residual_l2"):
                if residual_key not in diagnostics:
                    continue
                fallback_reason[residual_key] = diagnostics[residual_key]
                fallback_notice[residual_key] = diagnostics[residual_key]
        base.update(
            {
                "provider": "constant_gamma",
                "fallback": True,
                "authority": "extrapolated",
                "fallback_reason": fallback_reason,
                "notices": base["notices"] + [fallback_notice],
                "activities_by_oxide": {},
                "openimcc_extrapolated": False,
                "openimcc_flags": [],
                "openimcc_notices": [],
                "composition_projection_classification": (
                    dict(projection_classification or classification)
                    if projection_classification or isinstance(classification, Mapping)
                    else {}
                ),
            }
        )
        relaxed_projection = (
            classification.get("openimcc_projection_crmn_relaxed")
            if isinstance(classification, Mapping)
            else None
        )
        if isinstance(relaxed_projection, Mapping):
            base["openimcc_projection_crmn_relaxed"] = dict(relaxed_projection)
        held = {}
        # A numerical nonconvergence uses the nearest successful probe on
        # each side when both exist; otherwise it holds the nearest one-sided
        # neighbour. With no same-request neighbour, the caller uses the
        # constant-gamma fallback above.
        bridge_result = (
            _same_composition_temperature_bridge(
                solve_composition, float(temperature_K), expected_refusal_types,
                activity_basis_mol=composition_mol,
            )
            if code == "imcc_nonconvergence"
            else None
        )
        bridge_continuations = (
            bridge_result["continuations_by_parent"] if bridge_result else {}
        )
        if bridge_result is not None:
            base["temperature_bridge"] = {
                "call_count": bridge_result["call_count"],
                "attempted_temperatures_K": list(
                    bridge_result["attempted_temperatures_K"]
                ),
                "cap_K": bridge_result["cap_K"],
            }
        for parent, continuation in bridge_continuations.items():
            if parent not in composition_mol:
                continue
            method = str(continuation["method"])
            if method == "interpolated_converged_temperature_neighbors":
                anchor_gaps = [
                    float(continuation["lower_anchor_gap_K"]),
                    float(continuation["upper_anchor_gap_K"]),
                ]
                anchor_details = {
                    "lower_anchor_temperature_K": float(
                        continuation["lower_anchor_temperature_K"]
                    ),
                    "upper_anchor_temperature_K": float(
                        continuation["upper_anchor_temperature_K"]
                    ),
                    "lower_anchor_gap_K": anchor_gaps[0],
                    "upper_anchor_gap_K": anchor_gaps[1],
                }
            else:
                anchor_gaps = [float(continuation["anchor_gap_K"])]
                anchor_details = {
                    "anchor_temperature_K": float(
                        continuation["anchor_temperature_K"]
                    ),
                    "anchor_gap_K": anchor_gaps[0],
                }
            if not all(
                0.0 <= gap <= _TEMPERATURE_BRIDGE_CAP_K
                for gap in anchor_gaps
            ):
                continue
            far_anchor = any(
                gap > _TEMPERATURE_BRIDGE_FAR_ANCHOR_WARNING_GAP_K
                for gap in anchor_gaps
            )
            if method == "interpolated_converged_temperature_neighbors":
                anchor_message = (
                    "Interpolated the effective single-cation gamma in 1/T "
                    "between same-composition neighbours at "
                    f"{anchor_details['lower_anchor_temperature_K']:.2f} K "
                    f"(gap {anchor_gaps[0]:.2f} K) and "
                    f"{anchor_details['upper_anchor_temperature_K']:.2f} K "
                    f"(gap {anchor_gaps[1]:.2f} K)"
                )
            else:
                anchor_message = (
                    "Nearest converged same-composition temperature "
                    f"neighbour at {anchor_details['anchor_temperature_K']:.2f} K "
                    f"(gap {anchor_gaps[0]:.2f} K) supplies the effective "
                    "single-cation gamma"
                )
            if far_anchor:
                anchor_message += (
                    "; at least one anchor gap exceeds the schedule-derived "
                    f"{_TEMPERATURE_BRIDGE_FAR_ANCHOR_WARNING_GAP_K:.1f} K "
                    "notice threshold"
                )
            notice = {
                "code": "hold_last_certified_effective_gamma",
                "type": "typed_notice",
                "authority": "extrapolated",
                "parent": parent,
                "method": method,
                "gamma_applied": float(continuation["gamma"]),
                **anchor_details,
                "bridge_call_count": bridge_result["call_count"],
                "bridge_cap_K": bridge_result["cap_K"],
                "bridge_attempted_temperatures_K": list(
                    bridge_result["attempted_temperatures_K"]
                ),
                "original_refusal": dict(fallback_reason),
                "message": anchor_message,
            }
            held[parent] = notice
            base["notices"].append(notice)
        base["held_effective_gamma_by_parent"] = held
        return base

    bridge = cleaned.bridge
    policy_notices: list[dict[str, Any]] = []
    if cleaned.policy.get("notice"):
        policy_notices.append(dict(cleaned.policy["notice"]))
    if cleaned.policy.get("fe2o3_fold"):
        policy_notices.append(dict(cleaned.policy["fe2o3_fold"]))
    relaxed_projection = cleaned.policy.get("openimcc_projection_crmn_relaxed")
    if isinstance(relaxed_projection, Mapping):
        policy_notices.append(dict(relaxed_projection))
    from simulator.melt_backend.openimcc_bridge import (
        imcc_complex_saturation_notices,
    )

    typed_openimcc_notices = list(
        imcc_complex_saturation_notices(
            bridge.flags,
            bridge.acid_sink_ratio,
            bridge.parent_oxide_x_star_ratios,
        )
    )
    base["notices"].extend(typed_openimcc_notices)
    base.update(
        {
            "activities_by_oxide": dict(cleaned.single_cation_activities),
            "openimcc_activities_by_oxide": dict(
                cleaned.single_cation_activities
            ),
            "composition_policy": dict(cleaned.policy),
            "composition_projection_classification": dict(
                cleaned.policy.get("composition_projection_classification", {})
            ),
            "openimcc_version": bridge.openimcc_version,
            "openimcc_pack_model_id": bridge.pack_model_id,
            "openimcc_pack_version": bridge.pack_version,
            "openimcc_pack_digest": bridge.pack_digest,
            "openimcc_flags": list(bridge.flags),
            "openimcc_notices": (
                list(bridge.notices) + policy_notices + typed_openimcc_notices
            ),
            "openimcc_typed_notices": typed_openimcc_notices,
            "openimcc_policy_notices": policy_notices,
            "openimcc_envelope_status": bridge.envelope_status,
            "openimcc_extrapolated": bool(bridge.extrapolated),
            "openimcc_coverage": dict(bridge.coverage),
            "openimcc_acid_sink_ratio": bridge.acid_sink_ratio,
            "temperature_domain_status": (
                "predict_and_flag_extrapolated"
                if temperature_K > openimcc_bridge._temperature_domain_K()[1]
                else "in_domain"
            ),
        }
    )
    if isinstance(relaxed_projection, Mapping):
        base["openimcc_projection_crmn_relaxed"] = dict(relaxed_projection)

    if projection_notice is not None:
        base.update({
            "fallback": True,
            "authority": "extrapolated",
            "fallback_reason": dict(projection_notice["original_refusal"]),
            "composition_projection_classification": projection_classification,
        })

    max_abs_dex = 0.0
    for oxide in _HIGH_T_FLUX_OXIDES:
        if oxide == "FeO":
            legacy_activity = float(below_cap_fe_activity)
            legacy_basis = below_cap_fe_activity_basis
            legacy_activity_model = legacy_basis
        else:
            legacy = melt_oxide_activity(
                oxide,
                composition_mol,
                temperature_K=temperature_K,
            )
            legacy_activity = None if legacy is None else float(legacy.activity)
            legacy_basis = "constant_gamma" if legacy_activity is not None else None
            legacy_activity_model = (
                legacy.activity_model if legacy is not None else legacy_basis
            )
        has_openimcc_activity = oxide in cleaned.single_cation_activities
        openimcc_activity = (
            float(cleaned.single_cation_activities[oxide])
            if has_openimcc_activity
            else None
        )
        ratio_dex = None
        if (
            legacy_activity is not None
            and legacy_activity > 0.0
            and openimcc_activity is not None
            and openimcc_activity > 0.0
        ):
            ratio_dex = math.log10(openimcc_activity / legacy_activity)
        exclusion = (
            _k2o_authority_exclusion_for_pack_digest(
                bridge.pack_digest,
                bridge.pack_model_id,
                bridge.pack_version,
                activity_step_dex=ratio_dex,
            )
            if oxide == "K2O"
            else _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS.get(oxide)
        )
        selected_activity = openimcc_activity
        selected_activity_basis = "openimcc_single_cation"
        selected_ratio_dex = ratio_dex
        if exclusion is not None and legacy_activity is not None:
            selected_activity = legacy_activity
            selected_activity_basis = legacy_basis or "constant_gamma"
            selected_ratio_dex = 0.0
            base["activities_by_oxide"][oxide] = selected_activity
            base["authority_exclusions"][oxide] = dict(exclusion)
        elif not has_openimcc_activity:
            selected_activity = legacy_activity
            selected_activity_basis = legacy_basis or "constant_gamma"
            exclusion = {
                "authority": selected_activity_basis,
                "code": "openimcc_parent_absent",
                "reason": (
                    f"{oxide} is absent from the cleaned-melt input; "
                    "openimcc has no activity for this parent"
                ),
            }
            if legacy_activity is not None and legacy_activity > 0.0:
                notice = _openimcc_parent_activity_fallback_notice(
                    oxide,
                    missing=True,
                    reason=exclusion["reason"],
                    number_authority=str(
                        legacy_activity_model or selected_activity_basis
                    ),
                )
                exclusion["activity_fallback_code"] = notice["code"]
                base["notices"].append(notice)
            base["authority_exclusions"][oxide] = dict(exclusion)
        # The cleaned bridge refuses nonpositive activity for a present
        # parent; retain a typed fallback for a successful payload that
        # nevertheless carries zero.
        elif (
            openimcc_activity is not None
            and openimcc_activity <= 0.0
            and legacy_activity is not None
            and legacy_activity > 0.0
        ):
            reason = (
                "openimcc returned 0.0 for a parent with positive table "
                "composition; the table activity is used"
            )
            selected_activity = legacy_activity
            selected_activity_basis = legacy_basis or "constant_gamma"
            selected_ratio_dex = 0.0
            notice = _openimcc_parent_activity_fallback_notice(
                oxide,
                missing=False,
                reason=reason,
                number_authority=str(
                    legacy_activity_model or selected_activity_basis
                ),
            )
            base["authority_exclusions"][oxide] = {
                "authority": selected_activity_basis,
                "code": notice["code"],
                "activity_fallback_code": notice["code"],
                "reason": reason,
            }
            base["notices"].append(notice)
        if selected_ratio_dex is not None:
            max_abs_dex = max(max_abs_dex, abs(selected_ratio_dex))
        base["seam"][oxide] = {
            "below_cap_activity": legacy_activity,
            "below_cap_activity_basis": legacy_basis,
            "openimcc_activity": openimcc_activity,
            "ratio_dex_openimcc_over_below_cap": ratio_dex,
            "selected_activity": selected_activity,
            "selected_activity_basis": selected_activity_basis,
            "ratio_dex_selected_over_below_cap": selected_ratio_dex,
            "would_be_openimcc_step_dex": ratio_dex,
            "authority_exclusion": (
                dict(exclusion) if exclusion is not None else None
            ),
        }

    base["seam_max_abs_ratio_dex"] = max_abs_dex
    if vapour_selected and not bridge.extrapolated and projection_notice is None:
        composition = _high_t_composition_vector(composition_mol)
        for parent in cleaned.single_cation_activities:
            if parent in base["authority_exclusions"]:
                continue
            selected = _high_t_activity_for_parent(
                parent, composition_mol, temperature_K=temperature_K, authority=base,
            )
            if selected is None or selected.x_single_cation <= 0.0:
                continue
            gamma_last = float(selected.effective_gamma)
            record: dict[str, Any] = {
                "gamma_last": gamma_last,
                "temperature_K": float(temperature_K),
                "hour": None,
                "window_K": None,
                "composition_single_cation": composition,
                "composition_window_L1": None,
                "coefficient_basis": "bulk_single_cation",
            }
            if gamma_last > 0.0 and math.isfinite(gamma_last):
                record["ln_gamma_last"] = math.log(gamma_last)
            certificates[parent] = record
    return base


def _high_t_activity_for_parent(
    parent_oxide: str,
    composition_mol: Mapping[str, float],
    *,
    temperature_K: float,
    authority: Mapping[str, Any] | None,
) -> Any:
    """Select the table, solved OpenIMCC, or request-local temperature bridge."""

    legacy = melt_oxide_activity(
        parent_oxide,
        composition_mol,
        temperature_K=temperature_K,
    )
    if not authority:
        return legacy
    if parent_oxide not in _HIGH_T_FLUX_OXIDES or legacy is None:
        return legacy
    if parent_oxide in _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS:
        return legacy
    if authority.get("fallback") and authority.get("provider") != "openimcc":
        fallback_reason = dict(authority.get("fallback_reason") or {})
        held = authority.get("held_effective_gamma_by_parent", {}).get(parent_oxide)
        if held is not None:
            gamma = float(held["gamma_applied"])
            method = str(held["method"])
            return replace(
                legacy,
                gamma=gamma,
                effective_gamma=gamma,
                activity=gamma * legacy.x_single_cation,
                activity_model=method,
                citation=(
                    "Same-composition neighboring-temperature OpenIMCC "
                    "activity on the bulk single-cation basis"
                ),
                warning=(
                    f"{method}:"
                    f"{fallback_reason.get('code', 'openimcc_evaluation_refused')}"
                ),
                evidence_tier="PREDICT_AND_FLAG",
                authority_status="openimcc_continuation",
            )
        fallback_warning = (
            "openimcc_refused_constant_gamma_fallback:"
            f"{fallback_reason.get('code', 'openimcc_evaluation_refused')}"
        )
        return replace(
            legacy,
            warning=(
                f"{legacy.warning}; {fallback_warning}"
                if legacy.warning
                else fallback_warning
            ),
            evidence_tier="PREDICT_AND_FLAG",
        )
    if authority.get("provider") != "openimcc":
        return legacy
    activities_by_oxide = authority.get("activities_by_oxide", {}) or {}
    missing = parent_oxide not in activities_by_oxide
    activity = float(activities_by_oxide.get(parent_oxide, 0.0) or 0.0)
    if activity <= 0.0:
        # A missing key is normal for zero-composition parents. The cleaned
        # bridge omits those, and requires positive activity for present ones.
        if legacy.x_single_cation <= 0.0:
            return legacy
        authority_exclusions = authority.get("authority_exclusions", {}) or {}
        exclusion = authority_exclusions.get(parent_oxide, {})
        if missing:
            reason = str(
                exclusion.get("reason")
                or "successful openimcc result omitted this parent activity"
            )
        else:
            reason = str(
                exclusion.get("reason")
                or (
                    "openimcc returned 0.0 for a parent with positive table "
                    "composition; the table activity is used"
                )
            )
        notice = _openimcc_parent_activity_fallback_notice(
            parent_oxide,
            missing=missing,
            reason=reason,
            number_authority=str(
                exclusion.get("authority") or legacy.activity_model
            ),
        )
        for existing_notice in authority.get("notices", ()):
            if (
                isinstance(existing_notice, Mapping)
                and existing_notice.get("parent") == parent_oxide
                and existing_notice.get("code") == notice["code"]
            ):
                notice = dict(existing_notice)
                break
        warning = notice["message"]
        if legacy.warning:
            warning = f"{legacy.warning}; {warning}"
        return replace(
            legacy,
            warning=warning,
            evidence_tier="PREDICT_AND_FLAG",
        )
    x_single_cation = max(float(legacy.x_single_cation), 0.0)
    effective_gamma = activity / x_single_cation if x_single_cation > 0.0 else 1.0
    return replace(
        legacy,
        gamma=effective_gamma,
        activity=activity,
        citation=(
            f"openimcc {authority.get('openimcc_pack_model_id', '')} pack "
            f"{authority.get('openimcc_pack_version', '')} "
            f"digest={authority.get('openimcc_pack_digest', '')}"
        ),
        warning=("projected_composition_solve" if authority.get("projected_composition_solve") else None),
        effective_gamma=effective_gamma,
        activity_model=(
            "projected_composition_solve" if authority.get("projected_composition_solve")
            else "openimcc_single_cation_activity"
        ),
        evidence_tier="PREDICT_AND_FLAG",
        authority_status="openimcc",
    )


def _high_t_fe_activity_selected(authority: Mapping[str, Any] | None) -> bool:
    return bool(authority and (
        authority.get("provider") == "openimcc"
        or "FeO" in authority.get("held_effective_gamma_by_parent", {})
    ))


def _attach_high_t_activity_provenance(
    *,
    authority: Mapping[str, Any] | None,
    metals_data: Mapping[str, Any],
    oxide_vapors_data: Mapping[str, Any],
    vapor_pressure_sources: dict[str, str],
    vapor_pressure_provenance: dict[str, dict[str, Any]],
) -> None:
    """Label each published flux carrier with the C3 activity authority."""

    if not authority:
        return
    provider = str(authority.get("provider") or "constant_gamma")
    fallback_reason = dict(authority.get("fallback_reason") or {})
    for species, provenance in vapor_pressure_provenance.items():
        row = metals_data.get(species) or oxide_vapors_data.get(species) or {}
        parent_oxide = str(row.get("parent_oxide") or "")
        if parent_oxide not in _HIGH_T_FLUX_OXIDES:
            continue
        fallback_applied = bool(authority.get("fallback")) and (
            parent_oxide not in _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS
        )
        provenance["high_t_melt_activity_mode"] = str(
            authority.get("requested") or "openimcc"
        )
        provenance["melt_activity_temperature_K"] = authority.get(
            "temperature_K"
        )
        seam = authority.get("seam", {}).get(parent_oxide, {})
        exclusion = (
            seam.get("authority_exclusion")
            if provider == "openimcc" and isinstance(seam, Mapping)
            else None
        )
        if (
            exclusion is None
            and provider == "openimcc"
            and isinstance(authority.get("authority_exclusions"), Mapping)
        ):
            candidate_exclusion = authority["authority_exclusions"].get(
                parent_oxide
            )
            if (
                isinstance(candidate_exclusion, Mapping)
                and candidate_exclusion.get("activity_fallback_code")
            ):
                exclusion = candidate_exclusion
        if exclusion is None and provider == "openimcc":
            if parent_oxide == "K2O":
                exclusion = _k2o_authority_exclusion_for_pack_digest(
                    authority.get("openimcc_pack_digest"),
                    authority.get("openimcc_pack_model_id"),
                    authority.get("openimcc_pack_version"),
                    activity_step_dex=seam.get(
                        "would_be_openimcc_step_dex"
                    ),
                )
            else:
                exclusion = _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS.get(
                    parent_oxide
                )
        elif authority.get("fallback"):
            exclusion = _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS.get(parent_oxide)
        activity_fallback_code = (
            exclusion.get("activity_fallback_code")
            if isinstance(exclusion, Mapping)
            else None
        )
        fallback_applied = fallback_applied or bool(activity_fallback_code)
        if fallback_applied:
            provenance["melt_activity_parent_oxide"] = parent_oxide
        if exclusion is not None:
            provenance["melt_activity_authority"] = exclusion["authority"]
            exclusion_payload = dict(exclusion)
            if activity_fallback_code:
                exclusion_payload["code"] = activity_fallback_code
            provenance["openimcc_authority_exclusion"] = exclusion_payload
            if exclusion_payload.get("code"):
                provenance["melt_activity_fallback"] = True
                provenance["openimcc_refusal"] = {
                    "code": exclusion_payload["code"],
                    "reason": exclusion_payload.get("reason"),
                }
                if activity_fallback_code:
                    provenance["melt_activity_flag"] = activity_fallback_code
            if parent_oxide == "K2O":
                provenance["openimcc_authority_excluded_K2O"] = {
                    "authority": exclusion["authority"],
                    "ruling": exclusion["ruling"],
                    "certification": exclusion["tracking_id"],
                    **(
                        {"reason": exclusion["reason"]}
                        if exclusion.get("reason")
                        else {}
                    ),
                    "citation": exclusion["citation"],
                }
            if activity_fallback_code:
                token = str(activity_fallback_code)
            else:
                token = (
                    "openimcc_authority_excluded_K2O"
                    if parent_oxide == "K2O"
                    else "openimcc_authority_excluded_parent"
                )
        elif provider == "openimcc":
            provenance["melt_activity_authority"] = provider
            provenance.update(
                {
                    "openimcc_version": authority.get("openimcc_version"),
                    "openimcc_pack_model_id": authority.get(
                        "openimcc_pack_model_id"
                    ),
                    "openimcc_pack_version": authority.get(
                        "openimcc_pack_version"
                    ),
                    "openimcc_pack_digest": authority.get(
                        "openimcc_pack_digest"
                    ),
                    "openimcc_flags": list(
                        authority.get("openimcc_flags", []) or []
                    ),
                    "openimcc_notices": list(
                        authority.get("openimcc_notices", []) or []
                    ),
                    "openimcc_policy_notices": list(
                        authority.get("openimcc_policy_notices", []) or []
                    ),
                    "openimcc_envelope_status": authority.get(
                        "openimcc_envelope_status"
                    ),
                    "openimcc_extrapolated": bool(
                        authority.get("openimcc_extrapolated", False)
                    ),
                    "openimcc_temperature_domain_status": authority.get(
                        "temperature_domain_status"
                    ),
                    "openimcc_seam": dict(
                        authority.get("seam", {}).get(parent_oxide, {})
                    ),
                }
            )
            token = "openimcc"
        else:
            held = authority.get("held_effective_gamma_by_parent", {}).get(parent_oxide)
            method = str(held["method"]) if held else None
            provenance["melt_activity_authority"] = method or provider
            provenance["melt_activity_fallback"] = True
            provenance["openimcc_refusal"] = fallback_reason
            token = method or "openimcc_refused_constant_gamma_fallback"
            if held:
                provenance["hold_last_certified_effective_gamma"] = dict(held)
                if held.get("flag"):
                    provenance["melt_activity_flag"] = held["flag"]
            if fallback_reason.get("code"):
                token += f"_{fallback_reason['code']}"
        projected = authority.get("projected_composition_solve")
        if projected and exclusion is None:
            provenance["projected_composition_solve"] = dict(projected)
            provenance["melt_activity_fallback"] = True
            if provider == "openimcc":
                provenance["melt_activity_authority"] = "projected_composition_solve"
                token = "projected_composition_solve"
        classification = authority.get("composition_projection_classification")
        if classification:
            provenance["composition_projection_classification"] = dict(
                classification
            )
            relaxed_projection = (
                classification.get("openimcc_projection_crmn_relaxed")
                if isinstance(classification, Mapping)
                else None
            )
            if isinstance(relaxed_projection, Mapping):
                provenance["openimcc_projection_crmn_relaxed"] = dict(
                    relaxed_projection
                )
        source = str(vapor_pressure_sources.get(species) or "")
        if source and token not in source.split(":"):
            source = f"{source}:{token}"
            vapor_pressure_sources[species] = source
        provenance["source_label"] = source or provenance.get("source_label", "")


def _gamma_domain_authority(
    parent_oxide: str,
    temperature_K: float,
    oxide_activity: Any,
) -> dict[str, Any] | None:
    """Typed authority status for temperature-anchored gamma table rows."""

    from simulator.chemistry.melt_activity import (
        melt_oxide_gamma_domain_authority,
    )

    return melt_oxide_gamma_domain_authority(
        parent_oxide,
        temperature_K,
        gamma=float(oxide_activity.gamma),
    )


def _is_mapping(value: Any) -> bool:
    return isinstance(value, Mapping)


def _range_tuple(value: Any) -> tuple[float, float] | None:
    if not value or len(value) != 2:
        return None
    try:
        return float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None


def _reconstructed_anchor_pressure_Pa(
    species: str,
    row: Mapping[str, Any] | None,
    anchor: Mapping[str, Any],
) -> float:
    """Resolve one declared reconstructed-segment pressure anchor."""

    if anchor.get("pressure_Pa") is not None:
        pressure_Pa = float(anchor["pressure_Pa"])
    elif anchor.get("pressure_rail") == GAS_RAIL_STANDARD_REACTION_KEY:
        gas_rail = _gas_rail_standard_reaction_block(row)
        antoine = (gas_rail or {}).get("antoine", {}) or {}
        temperature_K = float(anchor["temperature_K"])
        try:
            A, B, C = _read_antoine_coefficients(antoine)
            log10_pressure_Pa = _antoine_log10_pressure(
                A,
                B,
                C,
                temperature_K,
            )
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            raise VaporPressureComputationError(
                "invalid_reconstructed_vapor_pressure_anchor: "
                f"species={species} pressure_rail="
                f"{GAS_RAIL_STANDARD_REACTION_KEY}"
            ) from exc
        pressure_Pa = _pow10_pressure_or_raise(
            log10_pressure_Pa,
            species=species,
            field="reconstructed_segment_anchor_pressure_Pa",
        )
    else:
        raise VaporPressureComputationError(
            "invalid_reconstructed_vapor_pressure_anchor: "
            f"species={species} anchor={dict(anchor)!r}"
        )
    if not math.isfinite(pressure_Pa) or pressure_Pa <= 0.0:
        raise VaporPressureComputationError(
            "invalid_reconstructed_vapor_pressure_anchor: "
            f"species={species} pressure_Pa={pressure_Pa!r}"
        )
    return pressure_Pa


def reconstructed_vapor_pressure_authority_limit(
    species: str,
    row: Mapping[str, Any] | None,
    temperature_K: float,
    *,
    consumer: str,
) -> dict[str, Any] | None:
    """Evaluate a declared, authority-limited reciprocal-T pressure segment."""

    segment = (row or {}).get(RECONSTRUCTED_VAPOR_PRESSURE_SEGMENT_KEY)
    if not _is_mapping(segment):
        return None
    bounds = _range_tuple(segment.get("range_K"))
    if bounds is None:
        raise VaporPressureComputationError(
            "invalid_reconstructed_vapor_pressure_segment: "
            f"species={species} missing range_K"
        )
    T_K = float(temperature_K)
    low, high = bounds
    if not low <= T_K <= high:
        return None
    anchors = segment.get("anchors")
    if not isinstance(anchors, list) or len(anchors) != 2 or not all(
        _is_mapping(anchor) for anchor in anchors
    ):
        raise VaporPressureComputationError(
            "invalid_reconstructed_vapor_pressure_segment: "
            f"species={species} requires two anchors"
        )
    anchor_1, anchor_2 = anchors
    T_1 = float(anchor_1["temperature_K"])
    T_2 = float(anchor_2["temperature_K"])
    P_1 = _reconstructed_anchor_pressure_Pa(species, row, anchor_1)
    P_2 = _reconstructed_anchor_pressure_Pa(species, row, anchor_2)
    inverse_span = (1.0 / T_2) - (1.0 / T_1)
    if not math.isfinite(inverse_span) or inverse_span == 0.0:
        raise VaporPressureComputationError(
            "invalid_reconstructed_vapor_pressure_segment: "
            f"species={species} duplicate anchor temperatures"
        )
    fraction = ((1.0 / T_K) - (1.0 / T_1)) / inverse_span
    log10_pressure_Pa = math.log10(P_1) + fraction * (
        math.log10(P_2) - math.log10(P_1)
    )
    pressure_Pa = _pow10_pressure_or_raise(
        log10_pressure_Pa,
        species=species,
        field="reconstructed_vapor_pressure_segment_Pa",
    )
    return {
        "temperature_K": T_K,
        "segment_range_K": (low, high),
        "species": species,
        "consumer": consumer,
        "authority_status": VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_STATUS,
        "authority_flag": VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG,
        VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG: True,
        "authority_reason": "reconstructed_segment",
        "interpolation": segment.get("interpolation"),
        "interpolation_fraction": fraction,
        "pressure_Pa": pressure_Pa,
        "log10_pressure_Pa": log10_pressure_Pa,
        "anchor_points_Pa_K": ((P_1, T_1), (P_2, T_2)),
        "source_basis": segment.get("provenance"),
    }


def vapor_pressure_authority_diagnostic(
    authority_limits: Mapping[str, Mapping[str, Any]],
    *,
    consumer: str,
) -> dict[str, Any]:
    """Expose reconstructed vapor-pressure use with the Ellingham idiom."""

    reconstructed_limited = bool(authority_limits)
    return {
        "consumer": consumer,
        "status": (
            "authority_limited" if reconstructed_limited else "authoritative"
        ),
        VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG: reconstructed_limited,
        "authority_limits": {
            str(species): dict(data)
            for species, data in authority_limits.items()
        },
    }


# Segment phase words that name the same reservoir phase. Any other
# non-empty token, including condensed_liquid and ideal_gas, stays itself.
# An empty phase is undeclared: callers must not invent one.
_ANTOINE_PHASE_SYNONYMS = {
    "crystal": "cr",
    "cr": "cr",
    "c": "cr",
    "solid": "cr",
    "s": "cr",
    "crystalline": "cr",
    "liquid": "l",
    "l": "l",
    "gas": "g",
    "g": "g",
}


def declared_antoine_segment_phase(block: Mapping[str, Any] | None) -> str | None:
    """Closed phase token declared by an Antoine segment, or None if absent."""

    if not _is_mapping(block):
        return None
    raw = str(block.get("phase") or block.get("fit_source_phase") or "").strip().lower()
    if not raw:
        return None
    return _ANTOINE_PHASE_SYNONYMS.get(raw, raw)


def _phase_boundary_gap(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Marker when the gap between two segments crosses a declared phase."""

    left_phase = declared_antoine_segment_phase(left)
    right_phase = declared_antoine_segment_phase(right)
    if not left_phase or not right_phase or left_phase == right_phase:
        return None
    return {
        "selection_refusal": "antoine-gap-crosses-phase-boundary",
        "left_segment": str(left.get("name") or ""),
        "right_segment": str(right.get("name") or ""),
        "left_phase": left_phase,
        "right_phase": right_phase,
    }


def _segment_antoine_finite(
    segment: Mapping[str, Any], temperature_K: float
) -> bool:
    """True when the flank's pressure at this temperature is finite and positive.

    ``_pure_segment_usable`` only requires a finite log10 pressure at or
    below 308. Exponentiating a large negative log underflows to 0.0,
    and the wall evaluator refuses that. A flank that cannot produce a
    positive pressure is not an available extension.
    """

    for key in ("A", "B", "C"):
        if segment.get(key) is None:
            return False
        try:
            value = float(segment[key])
        except (TypeError, ValueError):
            return False
        if not math.isfinite(value):
            return False
    if not _pure_segment_usable(segment, temperature_K):
        return False
    try:
        pressure = _pow10_pressure_or_raise(
            _antoine_log10_pressure(
                float(segment["A"]),
                float(segment["B"]),
                float(segment["C"]),
                float(temperature_K),
            ),
            species=str(segment.get("name") or "antoine_segment"),
            field="phase_gap_flank_Pa",
        )
    except (VaporPressureComputationError, VaporPressureNumericalOverflowError):
        return False
    return math.isfinite(pressure) and pressure > 0.0


def _declared_join_temperature_K(
    *segments: Mapping[str, Any],
) -> float | None:
    """Shared melting join, or None when the flanks do not agree."""

    found: list[float] = []
    for segment in segments:
        if "join_anchor_K" not in segment:
            continue
        try:
            value = float(segment["join_anchor_K"])
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            found.append(value)
    if not found:
        return None
    if any(abs(value - found[0]) > 1e-9 for value in found[1:]):
        return None
    return found[0]


def _phase_gap_extension(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_low: float,
    left_high: float,
    right_low: float,
    right_high: float,
    temperature_K: float,
) -> dict[str, Any] | None:
    """Extend one finite flank across a declared phase gap, and flag it.

    Premise: a temperature between two certified Antoine segments of
    different phases is out of domain, not a missing fit (CLAUDE.md
    section 4). Predict from the segment on the physical side of a
    declared transition and carry the original reason. Crystal is the
    flank below the transition; liquid is the flank above it.

    Si(cr) ``crystal_janaf`` is certified on [100, 1685] and declares
    ``join_anchor_K`` 1685, the melting join. Si(l) ``liquid_janaf`` is
    certified on [1700, 3500]. The open gap is (1685, 1700). 1688.3 K
    and 1690 K are above 1685 K, so the extension is the liquid
    segment. Limiting case: at 1700 K the request is inside that
    segment, so the value is the segment's own Antoine value and this
    helper does not run. At 1685 K the liquid formula equals the
    crystal formula (``join_step_log10_dex`` is 0), so the extension
    meets the crystal value at the boundary.

    If the gap has no single declared join on its closure, use the
    nearer certified edge and record that. An equal distance takes the
    lower edge. A flank is finite only when its pressure at this
    temperature is representable and positive. An exponent that
    underflows to 0 is not finite: use the other flank and say so.
    If neither flank is finite, return None and the caller keeps the
    coefficient-free refusal.
    """

    gap = _phase_boundary_gap(left, right)
    if gap is None:
        return None
    left_finite = _segment_antoine_finite(left, temperature_K)
    right_finite = _segment_antoine_finite(right, temperature_K)
    if not left_finite and not right_finite:
        return None

    def phase_segment(token: str) -> Mapping[str, Any] | None:
        if gap["left_phase"] == token:
            return left
        if gap["right_phase"] == token:
            return right
        return None

    transition = _declared_join_temperature_K(left, right)
    on_gap = (
        transition is not None
        and left_high - 1e-9 <= transition <= right_low + 1e-9
    )
    crystal = phase_segment("cr")
    liquid = phase_segment("l")
    chosen: Mapping[str, Any] | None = None
    choice = ""
    if on_gap and crystal is not None and liquid is not None:
        preferred = crystal if temperature_K <= transition else liquid
        choice = (
            "crystal_below_declared_transition"
            if preferred is crystal
            else "liquid_above_declared_transition"
        )
        preferred_finite = (
            left_finite if preferred is left else right_finite
        )
        if preferred_finite:
            chosen = preferred
        elif left_finite or right_finite:
            chosen = left if left_finite else right
            choice = "only_finite_flank"
    if chosen is None:
        if left_finite and right_finite:
            distance_left = temperature_K - left_high
            distance_right = right_low - temperature_K
            if distance_right < distance_left:
                chosen = right
                choice = "nearer_edge"
            elif distance_left < distance_right:
                chosen = left
                choice = "nearer_edge"
            else:
                chosen = left
                choice = "nearer_edge_tie_lower"
        elif left_finite or right_finite:
            chosen = left if left_finite else right
            choice = "only_finite_flank"
        else:
            return None

    chosen_low, chosen_high = (
        (left_low, left_high) if chosen is left else (right_low, right_high)
    )
    extended = dict(chosen)
    extended.update(gap)
    extended["authority_level"] = "extrapolated"
    extended["segment_used"] = str(chosen.get("name") or "")
    extended["segment_choice"] = choice
    extended["certified_band_K"] = (float(chosen_low), float(chosen_high))
    extended["gap_band_K"] = (float(left_high), float(right_low))
    extended["left_segment_band_K"] = (float(left_low), float(left_high))
    extended["right_segment_band_K"] = (float(right_low), float(right_high))
    if on_gap and transition is not None:
        extended["transition_temperature_K"] = float(transition)
    return extended


def _selected_temperature_segment(
    block: Mapping[str, Any],
    temperature_K: float | None,
) -> Mapping[str, Any]:
    segments = block.get("segments")
    if not isinstance(segments, list):
        return block
    candidates = [segment for segment in segments if _is_mapping(segment)]
    if not candidates:
        return block
    if temperature_K is None:
        default_name = str(block.get("default_segment", "") or "")
        for segment in candidates:
            if default_name and str(segment.get("name", "")) == default_name:
                return segment
        return block if block.get("A") is not None else candidates[0]

    ranged: list[tuple[float, float, Mapping[str, Any]]] = []
    for segment in candidates:
        valid_range = _range_tuple(
            segment.get("valid_range_K")
            or segment.get("source_certified_range_K")
            or segment.get("source_equation_range_K")
            or segment.get("fit_range_K")
        )
        if valid_range is None:
            continue
        low, high = valid_range
        if low <= temperature_K <= high:
            return segment
        ranged.append((low, high, segment))
    if not ranged:
        return candidates[-1]
    ranged.sort(key=lambda item: item[0])
    if temperature_K < ranged[0][0]:
        return ranged[0][2]
    if temperature_K > ranged[-1][1]:
        return ranged[-1][2]
    previous = ranged[0]
    for low, _high, segment in ranged[1:]:
        if temperature_K < low:
            gap = _phase_boundary_gap(previous[2], segment)
            if gap is not None:
                extension = _phase_gap_extension(
                    previous[2],
                    segment,
                    left_low=previous[0],
                    left_high=previous[1],
                    right_low=low,
                    right_high=_high,
                    temperature_K=temperature_K,
                )
                return extension if extension is not None else gap
            # Same declared phase, or a flank with no phase: today's
            # choice is the last segment, not a nearer edge.
            return ranged[-1][2]
        previous = (low, _high, segment)
    return ranged[-1][2]


def _coefficient_mapping(
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    *,
    temperature_K: float | None = None,
) -> Mapping[str, Any]:
    block = (row or {}).get(coefficient_block or "")
    if not _is_mapping(block):
        return {}
    if coefficient_block == COEFF_BLOCK_PURE_COMPONENT:
        return _selected_temperature_segment(block, temperature_K)
    return block


def _source_text(
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    *,
    temperature_K: float | None = None,
) -> str:
    if coefficient_block:
        block = _coefficient_mapping(
            row,
            coefficient_block,
            temperature_K=temperature_K,
        )
        if _is_mapping(block) and block.get("source"):
            return str(block.get("source"))
    return str((row or {}).get("source", "") or "")


def _is_legacy_or_uncertified_source(source: str) -> bool:
    text = source.lower()
    return any(
        token in text
        for token in (
            "legacy_derivation_value",
            "source_class=legacy_derivation",
            "ungrounded",
            "interval",
            "todo replace",
        )
    )


def _has_grounded_pure_component_source(
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    *,
    temperature_K: float | None = None,
) -> bool:
    if coefficient_block != COEFF_BLOCK_PURE_COMPONENT:
        return False
    if bool((row or {}).get("interval_required")):
        return False
    coeff = (row or {}).get(COEFF_BLOCK_PURE_COMPONENT)
    if not _is_mapping(coeff):
        return False
    source = _source_text(row, coefficient_block, temperature_K=temperature_K)
    return bool(source) and not _is_legacy_or_uncertified_source(source)


def vapor_pressure_antoine_coefficients(
    row: Mapping[str, Any] | None,
    temperature_K: float | None = None,
) -> tuple[Mapping[str, Any], str]:
    """Return the runtime Antoine block and its provenance key."""

    if _fit_target(row) == FIT_TARGET_STANDARD_REACTION:
        antoine = (row or {}).get(COEFF_BLOCK_ANTOINE)
        if _is_mapping(antoine):
            return antoine, COEFF_BLOCK_ANTOINE

    if not bool((row or {}).get("interval_required")):
        pure = (row or {}).get(COEFF_BLOCK_PURE_COMPONENT)
        if _is_mapping(pure):
            selected = _selected_temperature_segment(pure, temperature_K)
            # The selector owns a phase-boundary gap. Falling through to
            # the legacy antoine block would reintroduce the other phase.
            if selected.get("selection_refusal"):
                return selected, COEFF_BLOCK_PURE_COMPONENT
            if not _pure_segment_usable(selected, temperature_K):
                antoine = (row or {}).get(COEFF_BLOCK_ANTOINE)
                if _is_mapping(antoine):
                    return antoine, COEFF_BLOCK_ANTOINE
            return (
                selected,
                COEFF_BLOCK_PURE_COMPONENT,
            )
    antoine = (row or {}).get(COEFF_BLOCK_ANTOINE)
    if _is_mapping(antoine):
        return antoine, COEFF_BLOCK_ANTOINE
    return {}, COEFF_BLOCK_ANTOINE


def _pure_segment_usable(
    selected: Mapping[str, Any],
    temperature_K: float | None,
) -> bool:
    """Shared pole/overflow guard for pure-component segment selection.

    A segment is unusable when its Antoine form diverges at ``temperature_K``
    (pole in the denominator) or projects a nonphysical pressure; callers
    then fall back rather than evaluate a divergent fit (e.g. the Ca
    Hartmann-Schneider fit has a pole at 594.6 K).
    """

    if not selected:
        return False
    try:
        A, B, C = _read_antoine_coefficients(selected)
    except _AntoineCoefficientRefusal as exc:
        # An absent A is an unusable source record and can select the legacy
        # block. A partial block or malformed value must reach the consumer's
        # typed refusal path instead of being hidden by that fallback.
        return not _is_missing_antoine_intercept(exc)
    if temperature_K is None:
        return True
    try:
        denominator = float(temperature_K) + C
        # Antoine's shifted inverse-temperature fit is calibrated on the
        # T + C > 0 branch; crossing its pole is not a physical continuation.
        if denominator <= 0.0:
            return False
        projected_log_pressure = _antoine_log10_pressure(
            A,
            B,
            C,
            float(temperature_K),
        )
    except (TypeError, ValueError, ZeroDivisionError):
        return False
    return math.isfinite(projected_log_pressure) and projected_log_pressure <= 308.0


def wall_condensation_antoine_coefficients(
    row: Mapping[str, Any] | None,
    temperature_K: float | None = None,
) -> tuple[Mapping[str, Any], str]:
    """Return coefficients for local wall ``P_sat`` consumers.

    Melt-source standard-reaction terms are not pure-species saturation
    pressures. Wall saturation uses the independent pure-component sidecar
    even when the melt-source interval requires activities. Its finite Antoine
    flank is predicted outside the fit band and the wall consumer flags that
    extrapolation. Non-standard rows use the runtime selector unchanged.
    """

    if _fit_target(row) != FIT_TARGET_STANDARD_REACTION:
        return vapor_pressure_antoine_coefficients(row, temperature_K)
    pure = (row or {}).get(COEFF_BLOCK_PURE_COMPONENT)
    if _is_mapping(pure):
        selected = _selected_temperature_segment(pure, temperature_K)
        # Same guard as the runtime selector: do not replace the
        # selector's phase-boundary result with an empty block or
        # the other phase. An extension already carries its flank.
        if selected.get("selection_refusal"):
            return selected, COEFF_BLOCK_PURE_COMPONENT
        if _pure_segment_usable(selected, temperature_K):
            return selected, COEFF_BLOCK_PURE_COMPONENT
        # A pole or non-finite pressure still has no physical prediction.
        return {}, COEFF_BLOCK_PURE_COMPONENT
    return {}, COEFF_BLOCK_PURE_COMPONENT


def _raise_invalid_antoine_coefficient(
    refusal: _AntoineCoefficientRefusal,
    *,
    species: str,
    field: str,
) -> None:
    prefix = (
        "vapor_pressure_nonfinite"
        if refusal.invalid_kind == "nonfinite"
        else "invalid_antoine_coefficient"
    )
    raise VaporPressureComputationError(
        f"{prefix}: species={species} field={field} "
        f"coefficient={refusal.coefficient} value={refusal.value!r}"
    ) from refusal


def vapor_pressure_valid_range_K(
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    temperature_K: float | None = None,
) -> Any:
    block = _coefficient_mapping(
        row,
        coefficient_block,
        temperature_K=temperature_K,
    )
    if _is_mapping(block) and block.get("valid_range_K") is not None:
        return block.get("valid_range_K")
    if (
        coefficient_block == COEFF_BLOCK_PURE_COMPONENT
        and _fit_target(row) == FIT_TARGET_PSEUDO_VAPOROCK
    ):
        # The row-level range certifies the fallback pseudo-Antoine fit, not
        # the independently sourced pure-component sidecar selected here.
        return None
    return (row or {}).get("valid_range_K")


def vapor_pressure_source_equation_range_K(
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    temperature_K: float | None = None,
) -> Any:
    block = _coefficient_mapping(
        row,
        coefficient_block,
        temperature_K=temperature_K,
    )
    if _is_mapping(block) and block.get("source_equation_range_K") is not None:
        return block.get("source_equation_range_K")
    if _is_mapping(block) and block.get("source_certified_range_K") is not None:
        return block.get("source_certified_range_K")
    return (row or {}).get("source_equation_range_K") or (row or {}).get(
        "source_certified_range_K"
    )


def _source_range_extrapolation_suffix(
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    *,
    temperature_K: float | None = None,
) -> str:
    block = _coefficient_mapping(
        row,
        coefficient_block,
        temperature_K=temperature_K,
    )
    if _is_mapping(block) and block.get("source_certified_range_K") is not None:
        return "extrapolated_beyond_source_certified_range_K"
    if (row or {}).get("source_certified_range_K") is not None:
        return "extrapolated_beyond_source_certified_range_K"
    return "extrapolated_beyond_source_equation_range_K"


def _is_temperature_in_range(
    temperature_K: float | None,
    valid_range: Any,
) -> bool:
    if temperature_K is None:
        return True
    if not valid_range or len(valid_range) != 2:
        return True
    low = float(valid_range[0])
    high = float(valid_range[1])
    return low <= float(temperature_K) <= high


def _source_base_for_fit_target(base_source: str, fit_target: str) -> str:
    if (
        fit_target == FIT_TARGET_PSEUDO_VAPOROCK
        and base_source in _BUILTIN_VAPOR_SOURCE_CLASSES
    ):
        return PSEUDO_VAPOROCK_CURVE_FIT_SOURCE
    return base_source


def vapor_pressure_source_label(
    base_source: str,
    row: Mapping[str, Any] | None,
    *,
    coefficient_block: str | None = None,
    temperature_K: float | None = None,
    authority_limited_by_ellingham_fit_range: bool = False,
) -> str:
    """Return honest provenance for an Antoine vapor-pressure row."""

    if (
        authority_limited_by_ellingham_fit_range
        and base_source == "builtin_authoritative"
    ):
        base_source = "builtin_extrapolation_limited"

    # Provenance tiers:
    # - source_equation_fit: source-published empirical Antoine/vapor equation,
    #   used as published (unit conversion only), not a local re-fit.
    # - source_tabulated_fit: local fit to source-published tabulated p(T) data.
    # - derived_from_evaluation: coefficients derived from an evaluated thermo
    #   dataset (JANAF/NIST Shomate, or dH_vap + Tb Clausius-Clapeyron anchor).
    # - pure_component_unspecified: grounded sidecar lacking a tier annotation;
    #   deliberately non-overclaiming.
    # - pure_component_first_principles: reserved for genuine derivation from
    #   physical constants/definitions.
    target = _fit_target(row)
    if _has_grounded_pure_component_source(
        row,
        coefficient_block,
        temperature_K=temperature_K,
    ):
        source_range = vapor_pressure_source_equation_range_K(
            row,
            coefficient_block,
            temperature_K=temperature_K,
        )
        if not _is_temperature_in_range(temperature_K, source_range):
            suffix = _source_range_extrapolation_suffix(
                row,
                coefficient_block,
                temperature_K=temperature_K,
            )
            return f"{base_source}:pure_component_extrapolated:{suffix}"
        coeff = _coefficient_mapping(
            row,
            coefficient_block,
            temperature_K=temperature_K,
        )
        provenance_class = str(
            coeff.get("provenance_class")
            or coeff.get("source_certification")
            or ""
        ).lower()
        if provenance_class in {"source_equation_fit", "source-equation-fit"}:
            return f"{base_source}:pure_component_source_equation_fit"
        if provenance_class in {"source_tabulated_fit", "source-table-fit"}:
            return f"{base_source}:pure_component_source_tabulated_fit"
        if provenance_class in {"derived_from_evaluation", "evaluation_fit"}:
            return f"{base_source}:pure_component_derived_from_evaluation"
        if provenance_class in {"pure_component_first_principles", "first_principles"}:
            return f"{base_source}:pure_component_first_principles"
        return f"{base_source}:pure_component_unspecified"
    if coefficient_block == COEFF_BLOCK_PURE_COMPONENT:
        return f"{base_source}:pure_component_legacy_derivation"
    if bool((row or {}).get("interval_required")):
        return f"{base_source}:interval_required_uncertified"
    if target == FIT_TARGET_PURE_COMPONENT:
        return f"{base_source}:legacy_pure_component_estimate"
    if target == FIT_TARGET_PSEUDO_VAPOROCK:
        base_source = _source_base_for_fit_target(base_source, target)
        return f"{base_source}:backsolved_vaporock_curve_fit"
    if target == FIT_TARGET_STANDARD_REACTION:
        return f"{base_source}:standard_reaction_term"
    if target:
        return f"{base_source}:fit_target={target}"
    return base_source


def _runtime_pressure_kind(
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    *,
    effective_scaled: bool,
) -> str:
    if effective_scaled:
        return "effective_equilibrium"
    if (
        _fit_target(row) == FIT_TARGET_PSEUDO_VAPOROCK
        and coefficient_block == COEFF_BLOCK_ANTOINE
    ):
        return "pseudo_vaporock_fit"
    return "pure_reference"


def _metadata_value(row: Mapping[str, Any] | None, field: str) -> str:
    value = (row or {}).get(field)
    if value is None or value == "":
        return "unknown"
    return str(value)


def _is_high_uncertainty(row: Mapping[str, Any] | None) -> bool:
    residual = (row or {}).get("residual_dex")
    try:
        if residual is not None and float(residual) >= 1.0:
            return True
    except (TypeError, ValueError):
        pass
    tier = str((row or {}).get("confidence_tier", "") or "").lower()
    tier = tier.replace("-", "_").replace(" ", "_")
    return tier in {"low", "very_low", "weak", "poor", "experimental"}


def _species_authority_fields(
    row: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Machine-readable authority/bracket labels from YAML (pressure-neutral).

    Mirrors Bug B ``authority_class`` emission: labels ride on diagnostics /
    provenance without changing computed P_eq. Used for interim demotions
    (e.g. Na Alternative B compensating-errors bracket).
    """

    if not _is_mapping(row):
        return {}
    out: dict[str, Any] = {}
    authority = row.get("authority_class")
    if authority is not None and str(authority).strip():
        out["authority_class"] = str(authority).strip()
    if "declared_compensation" in row:
        out["declared_compensation"] = bool(row.get("declared_compensation"))
    note = row.get("declared_compensation_note")
    if note is not None and str(note).strip():
        out["declared_compensation_note"] = str(note).strip()
    bracket = row.get("pressure_bracket")
    if _is_mapping(bracket):
        # Shallow copy; nested scalars only in the declared schema.
        out["pressure_bracket"] = dict(bracket)
        candidates = bracket.get("candidates")
        if _is_mapping(candidates):
            out["pressure_bracket"]["candidates"] = dict(candidates)
    # t-383: coherent_pair + retired shadow_bracket replace declared_compensation
    # for Na; pass through without changing P_eq (pressure-neutral labels).
    coherent = row.get("coherent_pair")
    if _is_mapping(coherent):
        out["coherent_pair"] = dict(coherent)
    shadow = row.get("shadow_bracket")
    if _is_mapping(shadow):
        out["shadow_bracket"] = dict(shadow)
    status = row.get("pseudo_antoine_status")
    if status is not None and str(status).strip():
        out["pseudo_antoine_status"] = str(status).strip()
    return out


def warn_pseudo_vapor_pressure_fallback(
    species: str,
    row: Mapping[str, Any] | None,
    seen_species: set[str],
    *,
    stacklevel: int = 2,
) -> bool:
    """Warn once when a pseudo VapoRock curve-fit row produces pressure."""

    if _fit_target(row) != FIT_TARGET_PSEUDO_VAPOROCK:
        return False

    key = str(species)
    if key in seen_species:
        return False
    seen_species.add(key)

    high_uncertainty = _is_high_uncertainty(row)
    residual = _metadata_value(row, "residual_dex")
    tier = _metadata_value(row, "confidence_tier")
    prefix = "HIGH-UNCERTAINTY WARNING" if high_uncertainty else "WARNING"
    category = (
        HighUncertaintyVaporPressureFallbackWarning
        if high_uncertainty
        else VaporPressureFallbackWarning
    )
    runtime_warnings.warn(
        f"{prefix}: {key} vapor pressure uses a backsolved VapoRock "
        "fallback (curve-fit), NOT first-principles; "
        f"residual_dex={residual}; confidence_tier={tier}; "
        "builtin provider emits a VapoRock-derived curve-fit; "
        "VapoRock runtime is diagnostic-only.",
        category,
        stacklevel=stacklevel,
    )
    return True


def _is_noncertifying_pseudo_vapor_pressure_runtime(
    species: str,
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    *,
    temperature_K: float | None,
) -> bool:
    if (
        coefficient_block != COEFF_BLOCK_ANTOINE
        or _fit_target(row) != FIT_TARGET_PSEUDO_VAPOROCK
        or not _is_high_uncertainty(row)
    ):
        return False
    valid_range = (row or {}).get("valid_range_K")
    if temperature_K is None or not valid_range or len(valid_range) != 2:
        return False
    return float(temperature_K) > float(valid_range[1])


def reject_noncertifying_vapor_pressure_row(
    species: str,
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
) -> None:
    """Fail before uncertified vapor rows can become authoritative pressure."""

    if bool((row or {}).get("interval_required")) and not (row or {}).get(
        "certified_point"
    ):
        raise VaporPressureComputationError(
            "non_certifying_interval_vapor_pressure: "
            f"species={species} interval_required row lacks certified_point"
        )


def require_antoine_source_certified_temperature(
    species: str,
    row: Mapping[str, Any] | None,
    coefficient_block: str | None,
    temperature_K: float,
    *,
    consumer: str,
) -> dict[str, Any] | None:
    """Refuse Antoine evaluation outside an explicit source-certified range."""

    total_bounds = _range_tuple(
        (row or {}).get("total_source_certified_range_K")
    )
    if total_bounds is not None:
        total_low, total_high = total_bounds
        if not total_low <= float(temperature_K) <= total_high:
            raise VaporPressureRangeError(
                "metal_vapor_pressure_out_of_source_certified_range: "
                f"species={species} consumer={consumer} "
                f"temperature_K={float(temperature_K):.3f} "
                "source_certified_range_K="
                f"[{total_low:g}, {total_high:g}]"
            )

    reconstructed_limit = reconstructed_vapor_pressure_authority_limit(
        species,
        row,
        temperature_K,
        consumer=consumer,
    )
    if reconstructed_limit is not None:
        return reconstructed_limit

    block = _coefficient_mapping(
        row,
        coefficient_block,
        temperature_K=temperature_K,
    )
    certified_range = None
    if _is_mapping(block):
        certified_range = block.get("source_certified_range_K")
        extrapolation_policy = block.get("extrapolation_policy")
    else:
        extrapolation_policy = None
    if certified_range is None:
        certified_range = (row or {}).get("source_certified_range_K")
    if extrapolation_policy is None:
        extrapolation_policy = (row or {}).get("extrapolation_policy")
    policy = str(extrapolation_policy or "").strip().lower()
    if policy != "refuse":
        return None
    bounds = _range_tuple(certified_range)
    if bounds is None:
        return None
    low, high = bounds
    if low <= float(temperature_K) <= high:
        return None
    raise VaporPressureRangeError(
        "metal_vapor_pressure_out_of_source_certified_range: "
        f"species={species} consumer={consumer} "
        f"temperature_K={float(temperature_K):.3f} "
        f"source_certified_range_K=[{low:g}, {high:g}]"
    )


def _antoine_source_temperature_notice(species, row, coefficient_block, temperature_K, *, consumer):
    """Retain the strict source-band diagnostic while allowing finite fits."""
    try:
        require_antoine_source_certified_temperature(
            species, row, coefficient_block, temperature_K, consumer=consumer,
        )
    except VaporPressureRangeError as exc:
        band = (
            vapor_pressure_source_equation_range_K(row, coefficient_block, temperature_K=temperature_K)
            or vapor_pressure_valid_range_K(row, coefficient_block, temperature_K=temperature_K)
            or row["total_source_certified_range_K"]
        )
        return _vapor_pressure_temperature_extrapolation_notice(
            temperature_K=temperature_K,
            valid_range_K=band,
            reason=str(exc),
        )
    return None


def _require_finite_vapor_value(
    value: float,
    *,
    species: str,
    field: str,
) -> float:
    try:
        checked = float(value)
    except (TypeError, ValueError) as exc:
        raise VaporPressureComputationError(
            f"vapor_pressure_nonfinite: species={species} field={field} "
            f"value={value!r}"
        ) from exc
    if not math.isfinite(checked):
        raise VaporPressureComputationError(
            f"vapor_pressure_nonfinite: species={species} field={field} "
            f"value={value!r}"
        )
    return checked


def _ellingham_authority_limit(
    temperature_K: float,
    *,
    species: str,
) -> dict[str, object] | None:
    return ellingham_authority_limit(
        temperature_K,
        species=species,
        consumer="builtin-vapor-pressure",
    )


def _pow10_pressure_or_raise(
    log_pressure: float,
    *,
    species: str,
    field: str,
) -> float:
    try:
        pressure = 10.0 ** float(log_pressure)
    except OverflowError as exc:
        raise VaporPressureNumericalOverflowError(
            f"vapor_pressure_numerical_overflow: species={species} field={field} "
            f"log_pressure={log_pressure!r}"
        ) from exc
    return _require_finite_vapor_value(
        pressure,
        species=species,
        field=field,
    )


class BuiltinVaporPressureProvider(ChemistryProvider):
    """Authoritative ``VAPOR_PRESSURE`` provider (Antoine + Ellingham).

    See module docstring. The provider declares VAPOR_PRESSURE in
    :attr:`CapabilityProfile.is_authoritative_for` and owns the pressure
    surface consumed by evaporation. ``vapor_pressure_data`` is the parsed
    ``data/vapor_pressures.yaml`` payload (keys: ``metals``,
    ``oxide_vapors``).
    """

    name = "builtin-vapor-pressure"

    DECLARED_ACCOUNT = "process.cleaned_melt"

    def __init__(
        self,
        vapor_pressure_data: Mapping[str, Any],
    ) -> None:
        from simulator.vapour_rail.catalog import (
            compile_vapour_rail_catalog,
            vapor_pressure_legacy_view,
        )

        compatibility_payload = getattr(vapor_pressure_data, "catalog_payload", None)
        catalog_payload = (
            vapor_pressure_data
            if vapor_pressure_data.get("schema_version") == 2
            else compatibility_payload
        )
        self._vapour_rail_catalog = (
            compile_vapour_rail_catalog(catalog_payload)
            if isinstance(catalog_payload, Mapping)
            and catalog_payload.get("schema_version") == 2
            else None
        )
        self._vapor_pressure_data = vapor_pressure_legacy_view(vapor_pressure_data)
        self._pseudo_vapor_pressure_warning_seen: set[str] = set()

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id="builtin-vapor-pressure",
            intents=frozenset({ChemistryIntent.VAPOR_PRESSURE}),
            is_authoritative_for=frozenset({ChemistryIntent.VAPOR_PRESSURE}),
            declared_accounts=frozenset({self.DECLARED_ACCOUNT}),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        # Lazy import: simulator.state pulls in simulator/__init__ which
        # re-enters this module during package init -- see
        # engines/builtin/__init__.py for the cycle description.
        from simulator.state import GAS_CONSTANT
        from simulator.vapour_rail.channels import (
            REACTION_PLANE_MELT_INTERFACE,
            REACTION_PLANE_TRANSPORT_HEADSPACE,
            channel_linear_mass_action_factor,
            o2_potential_from_pO2_bar,
        )

        wrong_intent = reject_wrong_intent(request, ChemistryIntent.VAPOR_PRESSURE)
        if wrong_intent is not None:
            return wrong_intent

        # The Antoine + Ellingham math runs verbatim against the request's
        # T/P/fO2 with no independent feedback. Audit reports applied ==
        # requested with the diagnostic-only note documented in
        # diagnostic_control_audit.
        control_audit = diagnostic_control_audit(request)

        T_C = request.temperature_C
        T_K = T_C + 273.15
        if T_K < BUILTIN_VAPOR_BELOW_400K_LIMIT_K:
            # Mirrors _internal_analytical_equilibrium: below 400 K, no significant
            # evaporation. Return an empty vapor-pressure dict with an
            # 'ok' status -- this is a converged outcome, not a failure.
            # The reason and notice are the typed case. A status=ok empty map
            # without them is still an unsourced payload.
            return IntentResult(
                intent=ChemistryIntent.VAPOR_PRESSURE,
                status="ok",
                control_audit=control_audit,
                diagnostic={
                    "vapor_pressures_Pa": {},
                    "activities": {},
                    # Below 400 K nothing is evaluated, so the omission map is empty.
                    "below_reporting_threshold_omissions": {},
                    "vapor_pressure_zero_reason": (
                        BUILTIN_VAPOR_BELOW_400K_ZERO_REASON
                    ),
                    "vapor_pressure_authority_notice": {
                        "kind": "vapor_pressure_authority_notice",
                        "reason": BUILTIN_VAPOR_BELOW_400K_ZERO_REASON,
                        "authority": self.name,
                        "band": {
                            "temperature_K": [
                                0.0,
                                BUILTIN_VAPOR_BELOW_400K_LIMIT_K,
                            ],
                        },
                    },
                },
            )

        vacuum_floor_bar = resolve_request_vacuum_floor_bar(request)
        transport_pO2_bar = self._resolve_transport_pO2_bar(request)
        controls = request.control_inputs or {}
        intrinsic_fO2_log_supplied = (
            'intrinsic_fO2_log' in controls
            and controls.get('intrinsic_fO2_log') is not None
        )
        # External callers that omit the explicit intrinsic-melt channel
        # keep the legacy FeO wt-fraction activity path.
        intrinsic_fO2_log = (
            self._resolve_intrinsic_melt_fO2_log(request)
            if intrinsic_fO2_log_supplied
            else None
        )
        # The shared surface pO2 is resolved after melt activities exist.
        comp_wt = composition_wt_pct_from_account_view(
            request.account_view, self.DECLARED_ACCOUNT
        )
        from simulator.chemistry.structural_activity import (
            structural_activity_diagnostic,
        )

        structural_activity_reference = structural_activity_diagnostic(
            request.account_view.accounts.get(self.DECLARED_ACCOUNT, {}),
            temperature_K=T_K,
        )
        warnings: list[str] = []
        antoine_skip_notice_keys: set[tuple[str, str, str]] = set()
        melt_account_mol = dict(
            request.account_view.accounts.get(self.DECLARED_ACCOUNT, {}) or {}
        )
        feo_activity_pressure_bar = vacuum_floor_bar
        if intrinsic_fO2_log is not None:
            from simulator.fe_redox import (
                kress91_ferrous_feo_activity,
                kress91_furnace_activity_pressure_bar,
                liquid_feo_domain_from_controls,
            )

            liquid_domain = liquid_feo_domain_from_controls(controls)
            feo_activity_pressure_bar = kress91_furnace_activity_pressure_bar(
                floor_bar=vacuum_floor_bar,
            )
            below_cap_fe_activity = kress91_ferrous_feo_activity(
                comp_wt=comp_wt,
                fO2_log=intrinsic_fO2_log,
                T_K=T_K,
                pressure_bar=feo_activity_pressure_bar,
                floor_bar=vacuum_floor_bar,
                liquid_domain=liquid_domain,
            )
            below_cap_fe_activity_basis = "kress91_ferrous"
        else:
            below_cap_fe_activity = comp_wt.get("FeO", 0.0) / 100.0
            below_cap_fe_activity_basis = "feo_weight_fraction"
        high_t_activity_authority = _build_high_t_melt_activity_authority(
            composition_mol=melt_account_mol,
            temperature_K=T_K,
            controls=controls,
            below_cap_fe_activity=below_cap_fe_activity,
            below_cap_fe_activity_basis=below_cap_fe_activity_basis,
        )
        vapour_activity_authority = (
            high_t_activity_authority
            if openimcc_binding_selected_by_inputs(
                temperature_K=T_K, controls=controls, quantity_class="vapour",
            ) else None
        )
        # An openimcc activity can move a valid carrier below the numerical
        # output floor; preserve the carrier so predict-and-flag never drops it.
        retain_high_t_openimcc_carriers = bool(
            vapour_activity_authority
            and (
                vapour_activity_authority.get("provider") == "openimcc"
                or vapour_activity_authority.get("held_effective_gamma_by_parent")
            )
        )
        if high_t_activity_authority:
            for notice in high_t_activity_authority.get("notices", ()):
                warnings.append(
                    f"{notice.get('code', 'high_t_melt_activity_notice')}: "
                    f"{notice.get('message', '')}"
                )
        feo_activity_diagnostic = None
        floor_activities: dict[str, float] | None = None
        if intrinsic_fO2_log is not None:
            from simulator.fe_redox import (
                calphad_ferrous_feo_activity_diagnostic,
            )

            feo_activity_diagnostic = calphad_ferrous_feo_activity_diagnostic(
                comp_wt=comp_wt,
                fO2_log=intrinsic_fO2_log,
                T_K=T_K,
                pressure_bar=feo_activity_pressure_bar,
                floor_bar=vacuum_floor_bar,
                liquid_domain=liquid_domain,
            )
            # a_FeO above was evaluated at the unfloored log. Flooring first
            # would hide a collapsed shuttle state inside Kress. The common
            # surface owner applies the saturation floor only after these
            # liquid-standard activities have been resolved.
            floor_activities = activities_for_metal_saturation_floor(
                melt_account_mol,
                T_K,
                a_feo_stoich=float(
                    feo_activity_diagnostic.get(
                        "a_FeO_authoritative", 0.0
                    ) or 0.0
                ),
            )

        (
            dissociation_fO2_log,
            melt_dissociation_pO2_bar,
            melt_dissociation_pO2_clamped,
            metal_saturation_floor_notice,
        ) = _solve_surface_pO2_bar(
            intrinsic_fO2_log,
            T_K,
            floor_activities,
            fallback_pO2_bar=transport_pO2_bar,
            apply_metal_saturation_floor=(
                controls.get("dissociation_at_printed_fO2") is not True
            ),
        )
        if metal_saturation_floor_notice is not None:
            warnings.append(
                f"{metal_saturation_floor_notice['kind']}: "
                f"metal={metal_saturation_floor_notice['metal']} "
                f"T_K={float(metal_saturation_floor_notice['temperature_K']):.6g} "
                "floor_log10_fO2_bar="
                f"{float(metal_saturation_floor_notice['floor_log10_fO2_bar']):.6g} "
                "unfloored_log10_fO2_bar="
                f"{float(metal_saturation_floor_notice['unfloored_log10_fO2_bar']):.6g}"
            )

        vapor_pressures: dict[str, float] = {}
        vapor_pressure_sources: dict[str, str] = {}
        vapor_pressure_provenance: dict[str, dict[str, Any]] = {}
        below_reporting_threshold_omissions: dict[str, dict[str, Any]] = {}
        activities: dict[str, float] = {}
        metal_extrapolations: dict[str, dict[str, object]] = {}
        oxide_vapor_extrapolations: dict[str, dict[str, object]] = {}
        ellingham_extrapolations: dict[str, dict[str, object]] = {}
        vapor_pressure_authority_limits: dict[str, dict[str, Any]] = {}
        activity_standard_state_flags: dict[str, dict[str, Any]] = {}
        surface_pO2_inputs_bar: dict[str, float] = {}

        def _surface_pO2_for_channel(channel: str) -> float:
            surface_pO2_inputs_bar[channel] = melt_dissociation_pO2_bar
            return melt_dissociation_pO2_bar

        def _standard_state_caveat(
            *,
            channel: str,
            K_reference_phase: str,
            activity_reference_phase: str,
            reason: str,
            activity_exponent: float | None = None,
        ) -> dict[str, Any]:
            from simulator.equilibrium import _engine_model_standard_state_caveat

            flag = _engine_model_standard_state_caveat(
                K_reference_phase=K_reference_phase,
                activity_reference_phase=activity_reference_phase,
                temperature_K=T_K,
                reason=reason,
            )
            flag["species"] = channel
            if activity_exponent is not None:
                flag["oxide_formula_unit_exponent"] = float(activity_exponent)
            activity_standard_state_flags[channel] = flag
            return flag

        def _liquid_standard_log10_factor(
            *,
            channel: str,
            oxide: str,
            K_reference_phase: str,
            activity_exponent: float,
            activity_reference_phase: str | None = None,
        ) -> float | None:
            """Return the K shift per liquid oxide formula unit or flag it."""

            from simulator.equilibrium import (
                _oxide_liquid_standard_log10_factor_per_oxide,
            )
            from simulator.reference_data.janaf import (
                JanafMissingFusionPairError,
                JanafOutOfRangeError,
            )

            try:
                return _oxide_liquid_standard_log10_factor_per_oxide(
                    oxide, T_K
                )
            except (
                FileNotFoundError,
                JanafMissingFusionPairError,
                JanafOutOfRangeError,
            ) as exc:
                _standard_state_caveat(
                    channel=channel,
                    K_reference_phase=K_reference_phase,
                    activity_reference_phase=(activity_reference_phase or (
                        f"{oxide}(l), raoultian pure-liquid melt activity"
                    )),
                    reason=(
                        "JANAF crystal/liquid Gibbs data are unavailable or "
                        "outside their tabulated range; the "
                        f"{K_reference_phase} K is "
                        "retained with the liquid-standard activity and the "
                        f"prediction is unchanged: {exc}"
                    ),
                    activity_exponent=activity_exponent,
                )
                return None

        def _liquid_standard_multiplier(
            *,
            channel: str,
            oxide: str,
            K_reference_phase: str,
            activity_exponent: float,
        ) -> float:
            per_formula_log10 = _liquid_standard_log10_factor(
                channel=channel,
                oxide=oxide,
                K_reference_phase=K_reference_phase,
                activity_exponent=activity_exponent,
            )
            if per_formula_log10 is None:
                return 1.0
            total_log10 = float(activity_exponent) * per_formula_log10
            return 10.0 ** total_log10

        def _liquid_standard_formula_unit_exponent(
            source_basis: Mapping[str, Any], parent_oxide: str
        ) -> float:
            """Express a source activity power in JANAF parent-oxide units.

            JANAF fusion rows are per parent-oxide formula unit. When a source
            reaction declares single-cation activity, c cation units make one
            parent formula, so the conversion uses ``activity_exponent / c``
            just as the fallback compiled rail does.
            """

            exponent = float(source_basis["activity_exponent"])
            if exponent == 0.0:
                return exponent
            from simulator.vapour_rail.catalog import _strip_phase_suffix

            component = _strip_phase_suffix(
                str(source_basis.get("activity_component_id") or "")
            )
            if component == parent_oxide:
                return exponent
            if component == single_cation_component_formula(parent_oxide):
                cations = float(
                    MELT_OXIDE_CATIONS_PER_FORMULA.get(parent_oxide, 1.0)
                )
                return exponent / cations
            raise VaporPressureComputationError(
                f"source activity component {component!r} does not match "
                f"parent oxide {parent_oxide!r} or its single-cation basis"
            )

        surface_floor_standard_state_caveat = None
        if isinstance(metal_saturation_floor_notice, Mapping):
            floor_caveat = metal_saturation_floor_notice.get(
                "engine_model_caveat"
            )
            if isinstance(floor_caveat, Mapping):
                surface_floor_standard_state_caveat = dict(floor_caveat)

        transport_o2 = o2_potential_from_pO2_bar(
            pO2_bar=transport_pO2_bar,
            temperature_K=T_K,
            reaction_plane=REACTION_PLANE_TRANSPORT_HEADSPACE,
        )
        transport_notice = transport_o2.observation_or_setpoint_receipt.get(
            "extrapolation_notice"
        )
        if transport_notice is not None:
            warnings.append(
                f"{transport_notice['reason']}: "
                f"pO2_bar={transport_notice['pO2_bar_used']!r} "
                f"certified_band={transport_notice['certified_band']!r} "
                "authority_level=extrapolated"
            )
        if melt_dissociation_pO2_clamped and intrinsic_fO2_log is not None:
            # Visible, non-authoritative: redox returned a non-physical fO2;
            # mass action uses the physical envelope edge so oxygen-dependent
            # carriers (AlO2, CrO2, CrO3, …) cannot invent multi-GPa vapor
            # from a float clamp (b-148).
            warnings.append(
                "melt_dissociation_pO2_clamped_to_physical_envelope: "
                f"fO2_log={float(dissociation_fO2_log):.6g} "
                f"pO2_bar={melt_dissociation_pO2_bar:g} "
                f"envelope_bar=[{MELT_DISSOCIATION_PO2_MIN_BAR:g}, "
                f"{MELT_DISSOCIATION_PO2_MAX_BAR:g}]"
            )

        metals_data = self._vapor_pressure_data.get('metals', {}) or {}
        for species in _ELLINGHAM_THERMO:
            n_M, n_ox = ellingham_stoichiometry(species)
            sp_data = metals_data.get(species, {}) or {}
            if not sp_data:
                continue
            if str(sp_data.get('consumer_status', '')).lower() == 'inactive':
                continue

            parent_oxide = sp_data.get('parent_oxide', '')
            if not parent_oxide:
                continue
            metal_source_basis = None
            if self._vapour_rail_catalog is not None:
                compiled_metal_species = self._vapour_rail_catalog.species.get(
                    species
                )
                if compiled_metal_species is not None:
                    metal_source_basis = _compiled_source_reaction_basis(
                        self._vapour_rail_catalog,
                        compiled_metal_species,
                    )
            # A fit range has no diagnostic meaning when its parent oxide is
            # absent; gate presence before selecting or warning about the fit.
            if float(comp_wt.get(parent_oxide, 0.0) or 0.0) <= 0.0:
                continue

            fit_target = _fit_target(sp_data)
            metal_phase_kind = ellingham_metal_phase_kind(species, T_K)
            gas_standard_rail = (
                fit_target != FIT_TARGET_STANDARD_REACTION
                and metal_phase_kind == ELLINGHAM_METAL_PHASE_GAS
            )
            gas_rail_rxn_early = _gas_rail_standard_reaction_block(sp_data)
            liquid_rxn_early = _liquid_oxide_standard_reaction_block(sp_data)
            # Oxide-coupled liquid-standard rows (Al/Ti/Cr/Mn) do not use the
            # pure-component Antoine block for runtime P; that sidecar is NBP-
            # only. Skip condensed-rail loading so pure-range refuse does not
            # block the liquid-oxide standard path.
            coefficient_block: str | None = None
            P_reference_Pa: float | None = None
            reconstructed_vapor_limit: dict[str, Any] | None = None
            compiled_reference_evaluator = None
            if not gas_standard_rail and liquid_rxn_early is None:
                compiled_reference_Pa: float | None = None
                antoine, coefficient_block = vapor_pressure_antoine_coefficients(
                    sp_data,
                    temperature_K=T_K,
                )
                if (
                    fit_target == FIT_TARGET_STANDARD_REACTION
                    and self._vapour_rail_catalog is not None
                    and (
                        not antoine
                        or bool(
                            sp_data.get("prefer_compiled_reference_pressure_model")
                        )
                    )
                ):
                    evaluator = self._vapour_rail_catalog.evaluator_for_hot_train(
                        species,
                        process_phase=controls.get("process_phase"),
                    )
                    compiled_reference_evaluator = evaluator
                    # This is the declared standard-reaction reference point,
                    # not a live melt evaluation. Make both neutral inputs
                    # explicit so activity/fO2 can never default silently.
                    compiled_reference_Pa = evaluator.evaluate(
                        T_K,
                        source_activity=1.0,
                        pO2_bar=evaluator.pO2_reference_bar,
                    ).pressure_pa
                    coefficient_block = "compiled_reference_pressure_model"
                if _is_noncertifying_pseudo_vapor_pressure_runtime(
                    species,
                    sp_data,
                    coefficient_block,
                    temperature_K=T_K,
                ):
                    warnings.append(
                        "non_certifying_vapor_pressure_fallback_omitted: "
                        f"species={species} "
                        f"fit_target={FIT_TARGET_PSEUDO_VAPOROCK} "
                        f"residual_dex={_metadata_value(sp_data, 'residual_dex')} "
                        f"confidence_tier={_metadata_value(sp_data, 'confidence_tier')}"
                    )
                    continue
                if bool(sp_data.get("interval_required")):
                    reject_noncertifying_vapor_pressure_row(
                        species,
                        sp_data,
                        coefficient_block,
                    )
                if compiled_reference_Pa is None:
                    try:
                        A, B, C = _read_antoine_coefficients(antoine)
                    except _AntoineCoefficientRefusal as exc:
                        if not _is_missing_antoine_intercept(exc):
                            _raise_invalid_antoine_coefficient(
                                exc,
                                species=species,
                                field="P_reference_Antoine_Pa",
                            )
                        _append_antoine_skip_notice(
                            warnings,
                            antoine_skip_notice_keys,
                            antoine,
                            species=species,
                            site="builtin_vapor_pressure.metal_antoine",
                            temperature_K=T_K,
                            reason=_antoine_skip_reason_for_refusal(exc),
                        )
                        continue
                    if T_K <= 300.0:
                        continue
                reconstructed_segment = sp_data.get(
                    RECONSTRUCTED_VAPOR_PRESSURE_SEGMENT_KEY
                )
                reconstructed_bounds = (
                    _range_tuple(reconstructed_segment.get("range_K"))
                    if _is_mapping(reconstructed_segment)
                    else None
                )
                if (
                    reconstructed_bounds is not None
                    and T_K >= reconstructed_bounds[0]
                ):
                    reconstructed_vapor_limit = (
                        require_antoine_source_certified_temperature(
                            species,
                            sp_data,
                            coefficient_block,
                            T_K,
                            consumer="builtin_condensed_rail",
                        )
                    )
                    if reconstructed_vapor_limit is not None:
                        vapor_pressure_authority_limits[species] = (
                            reconstructed_vapor_limit
                        )
                if reconstructed_vapor_limit is None:
                    source_notice = _antoine_source_temperature_notice(
                        species, sp_data, coefficient_block, T_K,
                        consumer="builtin_condensed_rail",
                    )
                    if source_notice is not None:
                        metal_extrapolations[species] = source_notice
                        warnings.append(source_notice["reason"])
                    valid_range = (
                        compiled_reference_evaluator.valid_temperature_K
                        if compiled_reference_evaluator is not None
                        else vapor_pressure_valid_range_K(
                            sp_data,
                            coefficient_block,
                            temperature_K=T_K,
                        )
                    )
                    if valid_range and len(valid_range) == 2:
                        valid_low = float(valid_range[0])
                        valid_high = float(valid_range[1])
                        if T_K < valid_low or T_K > valid_high:
                            metal_extrapolations.setdefault(species,
                                _vapor_pressure_temperature_extrapolation_notice(
                                    temperature_K=T_K,
                                    valid_range_K=(valid_low, valid_high),
                                    reason="metal_vapor_pressure_out_of_validated_range",
                                )
                            )
                            warnings.append(
                                f"{species} metal Antoine fit extrapolated beyond "
                                f"valid_range_K [{valid_low:g}, {valid_high:g}] at "
                                f"{T_K:.3f} K"
                            )
                    if compiled_reference_Pa is not None:
                        P_reference_Pa = compiled_reference_Pa
                    else:
                        log_P = _antoine_log10_pressure(A, B, C, T_K)
                        P_reference_Pa = _pow10_pressure_or_raise(
                            log_P,
                            species=species,
                            field="P_reference_Pa",
                        )
                else:
                    P_reference_Pa = float(
                        reconstructed_vapor_limit["pressure_Pa"]
                    )

            if _fit_target(sp_data) == FIT_TARGET_STANDARD_REACTION:
                assert P_reference_Pa is not None
                retain_analytical_channel = bool(
                    sp_data.get("retain_analytical_pressure_channel", False)
                    or metal_source_basis is not None
                )
                oxide_activity = _high_t_activity_for_parent(
                    parent_oxide,
                    melt_account_mol,
                    temperature_K=T_K,
                    authority=vapour_activity_authority,
                )
                if oxide_activity is None or oxide_activity.activity <= 0.0 or (
                    not retain_analytical_channel
                    and oxide_activity.activity <= 1e-10
                ):
                    continue
                if oxide_activity.warning:
                    warnings.append(oxide_activity.warning)
                declared_component = (
                    metal_source_basis.get("activity_component_id")
                    if metal_source_basis is not None
                    else None
                )
                reported_activity = (
                    _liquid_melt_activity_for_component(
                        oxide_activity, declared_component
                    )
                    if declared_component is not None
                    else oxide_activity.activity
                )
                activities[species] = reported_activity

                # provenance: liquid_oxide_standard_reaction
                # K: Lamoreaux & Hildenbrand 1984 Tables 2/4 liquid KO0.5.
                # Al/Ti/Cr/Mn: TE liquid oxide mu0 + JANAF metal(g) (2026-07-20
                # pairing fix). Solid-oxide Ellingham is not used here.
                activity_exponent = (
                    float(metal_source_basis["activity_exponent"])
                    if metal_source_basis is not None
                    else float(
                        sp_data.get("oxide_activity_exponent", 1.0) or 1.0
                    )
                )
                pO2_exponent = (
                    float(metal_source_basis["pO2_exponent"])
                    if metal_source_basis is not None
                    else float(sp_data.get("pO2_exponent", 0.0) or 0.0)
                )
                pO2_reference_bar = max(
                    1e-30,
                    float(sp_data.get("pO2_reference_bar", 1.0) or 1.0),
                )
                # t-571: O2 enters through channel #1 (owner-gated,
                # envelope-clamped, receipted) — bit-identical linear form.
                o2_term, o2_potential = _o2_channel_term_and_potential(
                    pO2_exponent=pO2_exponent,
                    pO2_bar=_surface_pO2_for_channel(species),
                    pO2_reference_bar=pO2_reference_bar,
                    temperature_K=T_K,
                    reaction_plane=REACTION_PLANE_MELT_INTERFACE,
                )
                P_eq_raw, activity_factor, pO2_scaled = (
                    _standard_reaction_pressure_Pa(
                        P_reference_Pa=P_reference_Pa,
                        oxide_activity_value=reported_activity,
                        activity_exponent=activity_exponent,
                        o2_term=o2_term,
                        o2_potential=o2_potential,
                    )
                )
                P_eq_Pa = _require_finite_vapor_value(
                    P_eq_raw,
                    species=species,
                    field="P_eq_standard_reaction",
                )
                compiled_metal_standard_state_audit = None
                if metal_source_basis is not None:
                    K_phase = metal_source_basis.get("K_reference_phase")
                    K_formula_unit = metal_source_basis.get(
                        "K_reference_formula_unit"
                    )
                    # The legacy Al/Ti/Cr/Mn blocks carry an explicit liquid
                    # standard reaction even when the selected catalog
                    # reaction omits phase tags on its participant formulas.
                    if K_phase is None and isinstance(liquid_rxn_early, Mapping):
                        liquid_formula = str(
                            liquid_rxn_early.get("formula") or ""
                        )
                        component = str(
                            metal_source_basis.get("activity_component_id")
                            or ""
                        )
                        if component and f"{component}(l)" in liquid_formula:
                            K_phase = "liquid"
                            K_formula_unit = f"{component}(l)"

                    activity_reference = (
                        metal_source_basis.get("activity_reference") or {}
                    )
                    declared_phase = str(
                        activity_reference.get("phase") or ""
                    )
                    formula_unit_exponent = (
                        _liquid_standard_formula_unit_exponent(
                            metal_source_basis, parent_oxide
                        )
                    )
                    conversion_applied = False
                    conversion_grounded = False
                    if K_phase == "crystalline":
                        # JANAF gives ΔG_fus° for one oxide formula unit.
                        # The reaction consumes q units, so multiply K by
                        # 10**(q ΔG_fus°/(R T ln 10)); the shift is positive
                        # below Tm and zero at the JANAF crystal/liquid
                        # crossing. This reuses the fallback's checked pair.
                        caveat_before = activity_standard_state_flags.get(
                            species
                        )
                        multiplier = _liquid_standard_multiplier(
                            channel=species,
                            oxide=parent_oxide,
                            K_reference_phase=(
                                f"{K_formula_unit}; crystalline source K"
                            ),
                            activity_exponent=formula_unit_exponent,
                        )
                        conversion_applied = (
                            activity_standard_state_flags.get(species)
                            is caveat_before
                        )
                        conversion_grounded = conversion_applied
                        P_reference_Pa = _require_finite_vapor_value(
                            P_reference_Pa * multiplier,
                            species=species,
                            field="P_reference_liquid_standard_state",
                        )
                        P_eq_Pa = _require_finite_vapor_value(
                            P_eq_Pa * multiplier,
                            species=species,
                            field="P_eq_liquid_standard_state",
                        )
                    elif K_phase == "liquid" and declared_phase == "liquid":
                        conversion_grounded = True
                    elif K_phase is None:
                        _standard_state_caveat(
                            channel=species,
                            K_reference_phase=(
                                f"unresolved source reaction for "
                                f"{K_formula_unit or parent_oxide}"
                            ),
                            activity_reference_phase=(
                                f"{declared_phase or 'undeclared'} activity "
                                f"for {metal_source_basis['activity_component_id']}"
                            ),
                            reason=(
                                "The selected source reaction does not ground "
                                "the condensed K phase; its estimate is kept "
                                "with an engine-model caveat."
                            ),
                            activity_exponent=formula_unit_exponent,
                        )
                    else:
                        _standard_state_caveat(
                            channel=species,
                            K_reference_phase=(
                                f"{K_phase} source K on "
                                f"{K_formula_unit or parent_oxide}"
                            ),
                            activity_reference_phase=(
                                f"{declared_phase or 'undeclared'} activity "
                                f"for {metal_source_basis['activity_component_id']}"
                            ),
                            reason=(
                                "The source K reference does not match the "
                                "provider liquid activity; the estimate is "
                                "kept with an engine-model caveat."
                            ),
                            activity_exponent=formula_unit_exponent,
                        )
                    compiled_metal_standard_state_audit = {
                        "source_reaction_id": metal_source_basis[
                            "reaction"
                        ].get("id"),
                        "K_reference_phase": K_phase,
                        "K_formula_unit": K_formula_unit,
                        "K_formula_unit_stoichiometry": metal_source_basis[
                            "activity_stoichiometry"
                        ],
                        "activity_reference": dict(activity_reference),
                        "provider_activity_reference": (
                            "liquid Raoultian melt activity on "
                            f"{metal_source_basis['activity_component_id']}"
                        ),
                        "activity_exponent": activity_exponent,
                        "pO2_exponent": pO2_exponent,
                        "consistent_after_conversion": conversion_grounded,
                        "conversion_applied": conversion_applied,
                    }
                gamma_auth = _gamma_domain_authority(
                    parent_oxide, T_K, oxide_activity
                )
                if (
                    gamma_auth is not None
                    and gamma_auth["authority_status"] == "out_of_gamma_domain"
                ):
                    warnings.append(
                        f"{species} melt-oxide gamma out of declared domain "
                        f"gamma_domain_K=[{gamma_auth['gamma_domain_K'][0]:g}, "
                        f"{gamma_auth['gamma_domain_K'][1]:g}] at "
                        f"{T_K:.2f} K (regular-solution continuation "
                        "UNCERTIFIED)"
                    )
                if _publishes_vapor_pressure(
                    P_eq_Pa,
                    retain_subthreshold=(
                        retain_analytical_channel
                        or retain_high_t_openimcc_carriers
                    ),
                ):
                    vapor_pressures[species] = P_eq_Pa
                    source_label = vapor_pressure_source_label(
                        "builtin_authoritative",
                        sp_data,
                        coefficient_block=coefficient_block,
                        temperature_K=T_K,
                    )
                    if species in metal_extrapolations:
                        source_label = (
                            f"{source_label}:"
                            "extrapolated_beyond_valid_range_K"
                        )
                    if (
                        gamma_auth is not None
                        and gamma_auth["authority_status"]
                        == "out_of_gamma_domain"
                    ):
                        source_label = (
                            f"{source_label}:out_of_gamma_domain"
                        )
                    vapor_pressure_sources[species] = source_label
                    vapor_pressure_provenance[species] = {
                        "pressure_kind": _runtime_pressure_kind(
                            sp_data,
                            coefficient_block,
                            effective_scaled=(
                                activity_factor != 1.0 or pO2_scaled
                            ),
                        ),
                        "pressure_rail": "liquid_oxide_standard_reaction",
                        "P_reference_Antoine_Pa": P_reference_Pa,
                        "P_eq_Pa": P_eq_Pa,
                        "pO2_bar": _surface_pO2_for_channel(species),
                        "activity_factor": activity_factor,
                        "oxide_activity_exponent": activity_exponent,
                        "pO2_exponent": pO2_exponent,
                        "source_label": source_label,
                    }
                    if compiled_metal_standard_state_audit is not None:
                        vapor_pressure_provenance[species][
                            "compiled_standard_state_audit"
                        ] = dict(compiled_metal_standard_state_audit)
                    vapor_pressure_provenance[species].update(
                        oxide_activity.provenance()
                    )
                    if gamma_auth is not None:
                        vapor_pressure_provenance[species][
                            "gamma_domain_authority"
                        ] = gamma_auth
                else:
                    _record_reporting_threshold_omission(
                        below_reporting_threshold_omissions,
                        species,
                        P_eq_Pa,
                        field="P_eq_standard_reaction",
                        pressure_rail="liquid_oxide_standard_reaction",
                    )
                continue

            # Al/Ti/Cr/Mn: liquid-oxide standard reaction for oxide-coupled P
            # at all T; pure-component Antoine is NBP-only (not used here).
            liquid_rxn = _liquid_oxide_standard_reaction_block(sp_data)
            if liquid_rxn is not None and fit_target != FIT_TARGET_STANDARD_REACTION:
                antoine_liq = liquid_rxn.get("antoine", {}) or {}
                try:
                    A_l, B_l, C_l = _read_antoine_coefficients(antoine_liq)
                except _AntoineCoefficientRefusal as exc:
                    if not _is_missing_antoine_intercept(exc):
                        _raise_invalid_antoine_coefficient(
                            exc,
                            species=species,
                            field=(
                                "P_reference_liquid_oxide_standard_reaction_Pa"
                            ),
                        )
                    _append_antoine_skip_notice(
                        warnings,
                        antoine_skip_notice_keys,
                        antoine_liq,
                        species=species,
                        site="builtin_vapor_pressure.liquid_oxide_antoine",
                        temperature_K=T_K,
                        reason=_antoine_skip_reason_for_refusal(exc),
                    )
                    continue
                if T_K <= 300.0:
                    continue
                valid_liq = _range_tuple(liquid_rxn.get("valid_range_K"))
                if valid_liq is not None:
                    vlo, vhi = valid_liq
                    if T_K < vlo or T_K > vhi:
                        metal_extrapolations[species] = (
                            _vapor_pressure_temperature_extrapolation_notice(
                                temperature_K=T_K,
                                valid_range_K=(vlo, vhi),
                                reason="metal_vapor_pressure_out_of_validated_range",
                            )
                        )
                        metal_extrapolations[species]["rail"] = (
                            "liquid_oxide_standard_reaction"
                        )
                        warnings.append(
                            f"{species} liquid-oxide standard reaction "
                            f"extrapolated beyond valid_range_K "
                            f"[{vlo:g}, {vhi:g}] at {T_K:.3f} K"
                        )
                log_P_liq = _antoine_log10_pressure(A_l, B_l, C_l, T_K)
                P_reference_Pa = _pow10_pressure_or_raise(
                    log_P_liq,
                    species=species,
                    field="P_reference_liquid_oxide_standard_reaction_Pa",
                )
                oxide_activity = _high_t_activity_for_parent(
                    parent_oxide,
                    melt_account_mol,
                    temperature_K=T_K,
                    authority=vapour_activity_authority,
                )
                if oxide_activity is None or oxide_activity.activity <= 1e-10:
                    continue
                if oxide_activity.warning:
                    warnings.append(oxide_activity.warning)
                declared_component = (
                    metal_source_basis.get("activity_component_id")
                    if metal_source_basis is not None
                    else None
                )
                reported_activity = (
                    _liquid_melt_activity_for_component(
                        oxide_activity, declared_component
                    )
                    if declared_component is not None
                    else oxide_activity.activity
                )
                activities[species] = reported_activity
                activity_exponent = (
                    float(metal_source_basis["activity_exponent"])
                    if metal_source_basis is not None
                    else float(
                        liquid_rxn.get("oxide_activity_exponent", 1.0) or 1.0
                    )
                )
                pO2_exponent = (
                    float(metal_source_basis["pO2_exponent"])
                    if metal_source_basis is not None
                    else float(liquid_rxn.get("pO2_exponent", 0.0) or 0.0)
                )
                pO2_reference_bar = max(
                    1e-30,
                    float(liquid_rxn.get("pO2_reference_bar", 1.0) or 1.0),
                )
                # t-571: O2 enters through channel #1 (owner-gated,
                # envelope-clamped, receipted) — bit-identical linear form.
                o2_term, o2_potential = _o2_channel_term_and_potential(
                    pO2_exponent=pO2_exponent,
                    pO2_bar=_surface_pO2_for_channel(species),
                    pO2_reference_bar=pO2_reference_bar,
                    temperature_K=T_K,
                    reaction_plane=REACTION_PLANE_MELT_INTERFACE,
                )
                P_eq_raw, activity_factor, pO2_scaled = (
                    _standard_reaction_pressure_Pa(
                        P_reference_Pa=P_reference_Pa,
                        oxide_activity_value=reported_activity,
                        activity_exponent=activity_exponent,
                        o2_term=o2_term,
                        o2_potential=o2_potential,
                    )
                )
                P_eq_Pa = _require_finite_vapor_value(
                    P_eq_raw,
                    species=species,
                    field="P_eq_liquid_oxide_standard_reaction",
                )
                if _publishes_vapor_pressure(
                    P_eq_Pa,
                    retain_subthreshold=(
                        retain_high_t_openimcc_carriers
                        or metal_source_basis is not None
                    ),
                ):
                    vapor_pressures[species] = P_eq_Pa
                    source_label = (
                        "builtin_authoritative:"
                        "liquid_oxide_standard_reaction"
                    )
                    if species in metal_extrapolations:
                        source_label = (
                            f"{source_label}:"
                            "extrapolated_beyond_valid_range_K"
                        )
                    vapor_pressure_sources[species] = source_label
                    vapor_pressure_provenance[species] = {
                        "pressure_kind": _runtime_pressure_kind(
                            sp_data,
                            COEFF_BLOCK_ANTOINE,
                            effective_scaled=(
                                activity_factor != 1.0 or pO2_scaled
                            ),
                        ),
                        "pressure_rail": "liquid_oxide_standard_reaction",
                        "oxide_standard_state": "liquid",
                        "P_reference_Antoine_Pa": P_reference_Pa,
                        "P_eq_Pa": P_eq_Pa,
                        "pO2_bar": _surface_pO2_for_channel(species),
                        "activity_factor": activity_factor,
                        "oxide_activity_exponent": activity_exponent,
                        "pO2_exponent": pO2_exponent,
                        "source_label": source_label,
                    }
                    vapor_pressure_provenance[species].update(
                        oxide_activity.provenance()
                    )
                else:
                    _record_reporting_threshold_omission(
                        below_reporting_threshold_omissions,
                        species,
                        P_eq_Pa,
                        field="P_eq_liquid_oxide_standard_reaction",
                        pressure_rail="liquid_oxide_standard_reaction",
                    )
                continue

            # Ca/Mg gas rail: liquid-oxide standard reaction replaces solid
            # Ellingham gas fugacity while condensed pure-component rail stays.
            gas_rail_rxn = gas_rail_rxn_early
            if gas_standard_rail and gas_rail_rxn is not None:
                antoine_gas = gas_rail_rxn.get("antoine", {}) or {}
                try:
                    A_g, B_g, C_g = _read_antoine_coefficients(antoine_gas)
                except _AntoineCoefficientRefusal as exc:
                    if not _is_missing_antoine_intercept(exc):
                        _raise_invalid_antoine_coefficient(
                            exc,
                            species=species,
                            field=(
                                "P_reference_gas_rail_standard_reaction_Pa"
                            ),
                        )
                    _append_antoine_skip_notice(
                        warnings,
                        antoine_skip_notice_keys,
                        antoine_gas,
                        species=species,
                        site="builtin_vapor_pressure.gas_rail_antoine",
                        temperature_K=T_K,
                        reason=_antoine_skip_reason_for_refusal(exc),
                    )
                    continue
                if T_K <= 300.0:
                    continue
                if _is_mapping(
                    sp_data.get(RECONSTRUCTED_VAPOR_PRESSURE_SEGMENT_KEY)
                ):
                    reconstructed_vapor_limit = (
                        require_antoine_source_certified_temperature(
                            species,
                            sp_data,
                            GAS_RAIL_STANDARD_REACTION_KEY,
                            T_K,
                            consumer="builtin_gas_rail",
                        )
                    )
                    if reconstructed_vapor_limit is not None:
                        vapor_pressure_authority_limits[species] = (
                            reconstructed_vapor_limit
                        )
                if reconstructed_vapor_limit is None:
                    valid_gas = _range_tuple(gas_rail_rxn.get("valid_range_K"))
                    if valid_gas is not None:
                        vlo, vhi = valid_gas
                        if T_K < vlo or T_K > vhi:
                            metal_extrapolations[species] = (
                                _vapor_pressure_temperature_extrapolation_notice(
                                    temperature_K=T_K,
                                    valid_range_K=(vlo, vhi),
                                    reason="metal_vapor_pressure_out_of_validated_range",
                                )
                            )
                            warnings.append(
                                f"{species} gas-rail liquid-oxide standard reaction "
                                f"extrapolated beyond valid_range_K "
                                f"[{vlo:g}, {vhi:g}] at {T_K:.3f} K"
                            )
                            metal_extrapolations[species]["rail"] = (
                                "gas_rail_standard_reaction"
                            )
                    log_P_gas = _antoine_log10_pressure(A_g, B_g, C_g, T_K)
                    P_reference_Pa = _pow10_pressure_or_raise(
                        log_P_gas,
                        species=species,
                        field="P_reference_gas_rail_standard_reaction_Pa",
                    )
                else:
                    P_reference_Pa = float(
                        reconstructed_vapor_limit["pressure_Pa"]
                    )
                oxide_activity = _high_t_activity_for_parent(
                    parent_oxide,
                    melt_account_mol,
                    temperature_K=T_K,
                    authority=vapour_activity_authority,
                )
                if oxide_activity is None or oxide_activity.activity <= 1e-10:
                    continue
                if oxide_activity.warning:
                    warnings.append(oxide_activity.warning)
                declared_component = (
                    metal_source_basis.get("activity_component_id")
                    if metal_source_basis is not None
                    else None
                )
                reported_activity = (
                    _liquid_melt_activity_for_component(
                        oxide_activity, declared_component
                    )
                    if declared_component is not None
                    else oxide_activity.activity
                )
                activities[species] = reported_activity
                activity_exponent = (
                    float(metal_source_basis["activity_exponent"])
                    if metal_source_basis is not None
                    else float(
                        gas_rail_rxn.get("oxide_activity_exponent", 1.0) or 1.0
                    )
                )
                pO2_exponent = (
                    float(metal_source_basis["pO2_exponent"])
                    if metal_source_basis is not None
                    else float(gas_rail_rxn.get("pO2_exponent", 0.0) or 0.0)
                )
                pO2_reference_bar = max(
                    1e-30,
                    float(gas_rail_rxn.get("pO2_reference_bar", 1.0) or 1.0),
                )
                # t-571: O2 enters through channel #1 (owner-gated,
                # envelope-clamped, receipted) — bit-identical linear form.
                o2_term, o2_potential = _o2_channel_term_and_potential(
                    pO2_exponent=pO2_exponent,
                    pO2_bar=_surface_pO2_for_channel(species),
                    pO2_reference_bar=pO2_reference_bar,
                    temperature_K=T_K,
                    reaction_plane=REACTION_PLANE_MELT_INTERFACE,
                )
                # Premise: gas-rail P_ref is liquid-oxide standard reaction at
                # a=1, fO2=1 bar. Algebra: P = P_ref * a * fO2^n with the
                # melt dissociation pO2 channel (not transport-only). Unit Pa.
                # Sanity: residual collapses to regenerated TE+JANAF grid.
                P_eq_raw, activity_factor, pO2_scaled = (
                    _standard_reaction_pressure_Pa(
                        P_reference_Pa=P_reference_Pa,
                        oxide_activity_value=reported_activity,
                        activity_exponent=activity_exponent,
                        o2_term=o2_term,
                        o2_potential=o2_potential,
                    )
                )
                P_eq_Pa = _require_finite_vapor_value(
                    P_eq_raw,
                    species=species,
                    field="P_eq_gas_rail_standard_reaction",
                )
                if _publishes_vapor_pressure(
                    P_eq_Pa,
                    retain_subthreshold=retain_high_t_openimcc_carriers,
                ):
                    vapor_pressures[species] = P_eq_Pa
                    source_label = (
                        "builtin_authority_limited:"
                        "gas_rail_liquid_oxide_standard_reaction:"
                        "reconstructed_vapor_pressure_segment"
                        if reconstructed_vapor_limit is not None
                        else (
                            "builtin_authoritative:"
                            "gas_rail_liquid_oxide_standard_reaction"
                        )
                    )
                    if species in metal_extrapolations:
                        source_label = (
                            f"{source_label}:"
                            "extrapolated_beyond_valid_range_K"
                        )
                    vapor_pressure_sources[species] = source_label
                    vapor_pressure_provenance[species] = {
                        "pressure_kind": _runtime_pressure_kind(
                            sp_data,
                            COEFF_BLOCK_ANTOINE,
                            effective_scaled=(
                                activity_factor != 1.0 or pO2_scaled
                            ),
                        ),
                        "pressure_rail": "gas_rail_liquid_oxide_standard_reaction",
                        "metal_standard_state": ELLINGHAM_METAL_PHASE_GAS,
                        "oxide_standard_state": "liquid",
                        "P_standard_Pa": ELLINGHAM_STANDARD_PRESSURE_PA,
                        "P_reference_Antoine_Pa": P_reference_Pa,
                        "P_eq_Pa": P_eq_Pa,
                        "pO2_bar": _surface_pO2_for_channel(species),
                        "activity_factor": activity_factor,
                        "oxide_activity_exponent": activity_exponent,
                        "pO2_exponent": pO2_exponent,
                        "source_label": source_label,
                    }
                    if reconstructed_vapor_limit is not None:
                        vapor_pressure_provenance[species].update(
                            {
                                "vapor_pressure_authority_status": (
                                    VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_STATUS
                                ),
                                VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG: True,
                            }
                        )
                    vapor_pressure_provenance[species].update(
                        oxide_activity.provenance()
                    )
                else:
                    _record_reporting_threshold_omission(
                        below_reporting_threshold_omissions,
                        species,
                        P_eq_Pa,
                        field="P_eq_gas_rail_standard_reaction",
                        pressure_rail="gas_rail_liquid_oxide_standard_reaction",
                    )
                continue

            fe_degraded_activity_basis = None
            fe_activity_basis = None
            if parent_oxide == 'FeO':
                candidate_activity = _high_t_activity_for_parent(
                    parent_oxide,
                    melt_account_mol,
                    temperature_K=T_K,
                    authority=vapour_activity_authority,
                )
                if (
                    _high_t_fe_activity_selected(vapour_activity_authority)
                    and candidate_activity is not None
                ):
                    oxide_activity = candidate_activity
                    a_oxide = oxide_activity.activity
                    fe_activity_basis = (
                        candidate_activity.activity_model
                        if candidate_activity.activity_model in {
                            "nearest_converged_temperature_neighbor",
                            "interpolated_converged_temperature_neighbors",
                        }
                        else "openimcc_single_cation"
                    )
                elif intrinsic_fO2_log is not None:
                    oxide_activity = None
                    a_oxide = below_cap_fe_activity
                    fe_activity_basis = "kress91_ferrous"
                else:
                    oxide_activity = None
                    # Documented degraded pre-existing public-caller path:
                    # without an explicit intrinsic melt fO2 channel, Fe uses
                    # FeO wt%/100 as a stand-in activity. Typed — never silent
                    # as if it were Kress91 or a VapoRock state activity.
                    # Matrix lock: do NOT splice VapoRock IW FeO activities.
                    a_oxide = comp_wt.get(parent_oxide, 0.0) / 100.0
                    fe_degraded_activity_basis = "feo_weight_fraction"
                    fe_activity_basis = fe_degraded_activity_basis
                    warnings.append(
                        "Fe degraded_activity_basis=feo_weight_fraction: "
                        "intrinsic_fO2_log absent; using FeO wt%/100 "
                        "(documented degraded public-caller path, uncertified)"
                    )
            else:
                oxide_activity = _high_t_activity_for_parent(
                    parent_oxide,
                    melt_account_mol,
                    temperature_K=T_K,
                    authority=vapour_activity_authority,
                )
                if oxide_activity is None:
                    continue
                # provenance: gamma_alkali_melt_activity
                # Sossi & Fegley 2018 Eq.25 is linear in single-cation
                # a_MOx = gamma_MOx * X_MOx. The JANAF Ellingham row here is
                # still written on the parent oxide (Na2O, Al2O3, Cr2O3), so
                # feed an equivalent parent activity whose legacy exponent
                # produces the single-cation activity.
                a_oxide = oxide_activity.equivalent_parent_activity(n_ox / n_M)
                if oxide_activity.warning:
                    warnings.append(oxide_activity.warning)
            if (
                oxide_activity is None
                and a_oxide <= 1e-10
            ) or (
                oxide_activity is not None
                and oxide_activity.activity <= 1e-10
            ):
                continue

            ellingham_extrapolation = _ellingham_authority_limit(
                T_K,
                species=species,
            )
            if ellingham_extrapolation is not None:
                ellingham_extrapolations[species] = ellingham_extrapolation
                if ellingham_extrapolation["authority_status"] == "extrapolation_limited":
                    valid_low, valid_high = ellingham_fit_range_K(species)
                    warnings.append(
                        f"{species} Ellingham JANAF high-T fit extrapolated beyond "
                        f"fit_range_K [{valid_low:g}, {valid_high:g}] at "
                        f"{T_K:.2f} K"
                    )

            activities[species] = (
                a_oxide if oxide_activity is None else oxide_activity.activity
            )

            # Ellingham: dG_f(T) = dH_f - T * dS_f (kJ/mol O2)
            dG_f_kJ = ellingham_delta_g_kj_per_mol_o2(species, T_K)
            # K_decomp = exp(dG_f * 1000 / (R * T))
            try:
                K_decomp = math.exp(dG_f_kJ * 1000.0 / (GAS_CONSTANT * T_K))
            except OverflowError as exc:
                raise VaporPressureComputationError(
                    "vapor_pressure_nonfinite: "
                    f"species={species} field=K_decomp value=overflow"
                ) from exc
            K_decomp = _require_finite_vapor_value(
                K_decomp,
                species=species,
                field="K_decomp",
            )
            segment = ellingham_segment_for_temperature(species, T_K)
            phase_reference = (
                _ellingham_oxide_activity_reference(species, segment)
                if species in {"Cr", "Ti", "Mn", "Ni"}
                else None
            )
            # Ca, Fe, and Mg segments name their crystalline oxide directly;
            # Cr, Ti, and Mn use the same selected-segment owner as the
            # fallback and metal-saturation floor.
            crystalline_parent_markers = (
                f"{parent_oxide}(s)",
                f"{parent_oxide}(cr)",
            )
            K_uses_crystalline_oxide = bool(
                phase_reference.source_phase_active
                if phase_reference is not None
                else parent_oxide
                and any(
                    marker in segment.phase_basis
                    for marker in crystalline_parent_markers
                )
            )
            if parent_oxide == "FeO" and fe_degraded_activity_basis is not None:
                # This legacy no-intrinsic-fO2 path uses FeO wt%/100 rather
                # than a liquid-standard thermodynamic activity. Retain its
                # estimate, but do not claim JANAF converts that proxy.
                _standard_state_caveat(
                    channel=species,
                    K_reference_phase=(
                        f"{segment.phase_basis}, {segment.janaf_anchor}"
                    ),
                    activity_reference_phase=(
                        "FeO wt%/100 degraded public-caller activity proxy"
                    ),
                    reason=(
                        "The FeO wt%/100 degraded activity is not a liquid-"
                        "standard thermodynamic activity; the best available "
                        "Fe Ellingham prediction is retained without a JANAF "
                        "standard-state conversion."
                    ),
                )
            elif (
                phase_reference is not None
                and phase_reference.reconstructed_upper_mn
                and phase_reference.source_phase_active
            ):
                _standard_state_caveat(
                    channel=species,
                    K_reference_phase=(
                        f"{segment.phase_basis}, {segment.janaf_anchor}"
                    ),
                    activity_reference_phase=(
                        f"{parent_oxide}(l), liquid-standard melt activity"
                    ),
                    reason=(
                        "The reconstructed upper MnO liquid-range segment reuses "
                        "crystalline coefficients and has no grounded liquid "
                        "MnO Gibbs correction; the prediction is retained."
                    ),
                    activity_exponent=n_ox,
                )
            elif K_uses_crystalline_oxide:
                # Premise: the Ellingham K consumes n_ox crystalline oxide
                # formula units while this provider supplies a liquid-standard
                # activity. Algebra: log10(K_liquid/K_crystal) per formula is
                # ΔG_fus°/(R T ln 10), so K gains n_ox times that shift before
                # the 1/n_M metal root. Units: n_ox and the logarithmic shift
                # are dimensionless. Sanity: the JANAF shift is positive below
                # the crystal/liquid crossing and zero at that crossing.
                K_decomp *= _liquid_standard_multiplier(
                    channel=species,
                    oxide=(
                        phase_reference.fusion_pair_key
                        if phase_reference is not None
                        else parent_oxide
                    ),
                    K_reference_phase=(
                        f"{segment.phase_basis}, {segment.janaf_anchor}"
                    ),
                    activity_exponent=n_ox,
                )
            dissociation_pO2_bar = _surface_pO2_for_channel(species)
            dissociation_pO2_bar = o2_potential_from_pO2_bar(
                pO2_bar=dissociation_pO2_bar,
                temperature_K=T_K,
                reaction_plane=REACTION_PLANE_MELT_INTERFACE,
                pO2_reference_bar=1.0,
            ).legacy_pO2_bar
            # Premise: this value is the melt-supported metal source pressure,
            # not the later surface-flux boundary condition. For MgO(l) ->
            # Mg(g) + 1/2 O2, K1=(f_Mg/p0)*(fO2/p0)^1/2/a_MgO. The JANAF row
            # is normalized per mol O2, so K2=K1**2 and
            # K2=(f_Mg/p0)**2*(fO2/p0)/a_MgO**2. Therefore the generic solve is
            # root=(K2*a_oxide**n_ox/fO2_bar)**(1/n_M), n_ox=n_M=2.
            # Unit check: K, activities, and fugacity/standard-pressure ratios
            # are dimensionless; the selected rail supplies Pa only afterward.
            # Sanity/limit: lowering melt fO2 raises Mg as fO2**-1/2, while
            # fO2 -> infinity suppresses release. The separately dispatched
            # evaporation flux still subtracts overhead metal backpressure,
            # preserving the surface metal-transport path. Pure-MgO congruent
            # co-evolution is a separate reaction-basis validation, not a
            # runtime boundary condition solved by that subtraction.
            # FeO's Kress91 activity and every other carrier share the same
            # surface pO2 denominator; transport pO2 is not a second surface.
            numerator = _require_finite_vapor_value(
                K_decomp * (a_oxide ** n_ox) / dissociation_pO2_bar,
                species=species,
                field="metal_activity_numerator",
            )
            if numerator <= 0:
                continue

            metal_activity_root = numerator ** (1.0 / n_M)
            metal_activity_root = _require_finite_vapor_value(
                metal_activity_root,
                species=species,
                field="metal_activity",
            )
            if metal_phase_kind == ELLINGHAM_METAL_PHASE_GAS:
                # Gas-standard rows solve for f_M/p0, so P_M = root * p0.
                # Pairing this root with condensed Antoine P_sat would count
                # vaporization twice: P_wrong/P_right = P_sat/p0.
                activity_factor = metal_activity_root
                pressure_reference_Pa = ELLINGHAM_STANDARD_PRESSURE_PA
                pressure_rail = "gas_fugacity"
            else:
                # Condensed-standard rows solve a Raoultian metal activity.
                # Only this rail is capped at pure condensed metal and paired
                # with Antoine P_sat: P_M = min(root, 1) * P_sat.
                activity_factor = min(metal_activity_root, 1.0)
                assert P_reference_Pa is not None
                pressure_reference_Pa = P_reference_Pa
                pressure_rail = "condensed_raoult_psat"
            P_eq_Pa = _require_finite_vapor_value(
                activity_factor * pressure_reference_Pa,
                species=species,
                field="P_eq_Pa",
            )
            if species in metal_extrapolations:
                metal_extrapolations[species]["computed_pressure_Pa"] = P_eq_Pa
            if _publishes_vapor_pressure(
                P_eq_Pa,
                retain_subthreshold=retain_high_t_openimcc_carriers,
            ):
                vapor_pressures[species] = P_eq_Pa
                ellingham_limit = ellingham_extrapolations.get(species)
                fit_extrapolated = (
                    ellingham_limit is not None
                    and ellingham_limit["authority_status"] == "extrapolation_limited"
                )
                reconstructed_limited = (
                    ellingham_limit is not None
                    and ellingham_limit["authority_status"] == "reconstructed_limited"
                )
                if gas_standard_rail:
                    base_source = (
                        "builtin_extrapolation_limited"
                        if fit_extrapolated
                        else (
                            "builtin_authority_limited"
                            if reconstructed_limited
                            else "builtin_authoritative"
                        )
                    )
                    source_label = f"{base_source}:gas_standard_fugacity"
                else:
                    source_label = vapor_pressure_source_label(
                        "builtin_authoritative",
                        sp_data,
                        coefficient_block=coefficient_block,
                        temperature_K=T_K,
                        authority_limited_by_ellingham_fit_range=(
                            fit_extrapolated
                        ),
                    )
                    if reconstructed_limited:
                        source_label = source_label.replace(
                            "builtin_authoritative",
                            "builtin_authority_limited",
                            1,
                        )
                if species in metal_extrapolations:
                    source_label = (
                        f"{source_label}:"
                        "extrapolated_beyond_valid_range_K"
                    )
                if fit_extrapolated:
                    source_label = (
                        f"{source_label}:"
                        "extrapolated_beyond_ellingham_fit_range_K"
                    )
                elif reconstructed_limited:
                    source_label = f"{source_label}:reconstructed_ellingham_segment"
                if reconstructed_vapor_limit is not None:
                    source_label = source_label.replace(
                        "builtin_authoritative",
                        "builtin_authority_limited",
                        1,
                    )
                    source_label = (
                        f"{source_label}:reconstructed_vapor_pressure_segment"
                    )
                vapor_pressure_sources[species] = source_label
                provenance: dict[str, Any] = {
                    "pressure_kind": _runtime_pressure_kind(
                        sp_data,
                        coefficient_block,
                        effective_scaled=(activity_factor != 1.0),
                    ),
                    "pressure_rail": pressure_rail,
                    "metal_standard_state": metal_phase_kind,
                    "P_standard_Pa": ELLINGHAM_STANDARD_PRESSURE_PA,
                    "P_eq_Pa": P_eq_Pa,
                    "pO2_bar": dissociation_pO2_bar,
                    "activity_factor": activity_factor,
                    "raw_metal_activity_root": metal_activity_root,
                    "source_label": source_label,
                }
                if species in metal_extrapolations:
                    provenance["extrapolation_notice"] = dict(
                        metal_extrapolations[species]
                    )
                if P_reference_Pa is not None:
                    provenance["P_reference_Antoine_Pa"] = P_reference_Pa
                if reconstructed_vapor_limit is not None:
                    provenance.update(
                        {
                            "vapor_pressure_authority_status": (
                                VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_STATUS
                            ),
                            VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG: True,
                        }
                    )
                if parent_oxide == "FeO":
                    provenance["activity_used_for_pressure"] = a_oxide
                    if fe_degraded_activity_basis is not None:
                        provenance["activity_basis"] = fe_degraded_activity_basis
                        provenance["degraded_activity_basis"] = (
                            fe_degraded_activity_basis
                        )
                    else:
                        provenance["activity_basis"] = fe_activity_basis
                        provenance["degraded_activity_basis"] = None
                vapor_pressure_provenance[species] = provenance
                if oxide_activity is not None:
                    vapor_pressure_provenance[species].update(
                        oxide_activity.provenance()
                    )
                    vapor_pressure_provenance[species][
                        "equivalent_parent_oxide_activity"
                    ] = a_oxide
                if coefficient_block == COEFF_BLOCK_ANTOINE:
                    warn_pseudo_vapor_pressure_fallback(
                        species,
                        sp_data,
                        self._pseudo_vapor_pressure_warning_seen,
                        stacklevel=2,
                    )
            else:
                _record_reporting_threshold_omission(
                    below_reporting_threshold_omissions,
                    species,
                    P_eq_Pa,
                    field="P_eq_Pa",
                    pressure_rail=pressure_rail,
                )

        oxide_vapors_data = self._vapor_pressure_data.get('oxide_vapors', {}) or {}
        from simulator.vapour_rail.catalog import CatalogCompileError

        for name, data in oxide_vapors_data.items():
            if self._vapour_rail_catalog is not None:
                try:
                    self._vapour_rail_catalog.assert_hot_train_applicable(
                        name,
                        process_phase=controls.get("process_phase"),
                    )
                except CatalogCompileError:
                    continue
            if bool((data or {}).get("interval_required")):
                reject_noncertifying_vapor_pressure_row(
                    name,
                    data,
                    COEFF_BLOCK_ANTOINE,
                )
            antoine = (data or {}).get('antoine', {}) or {}
            coefficients = None
            coefficient_refusal = None
            try:
                coefficients = _read_antoine_coefficients(antoine)
            except _AntoineCoefficientRefusal as exc:
                coefficient_refusal = exc
            if (
                coefficient_refusal is not None
                and not _is_missing_antoine_intercept(coefficient_refusal)
                and not (
                    coefficient_refusal.input_category == "missing_input"
                    and coefficient_refusal.coefficient == "C"
                )
            ):
                _raise_invalid_antoine_coefficient(
                    coefficient_refusal,
                    species=name,
                    field="P_reference_Antoine_Pa",
                )
            valid = data.get('valid_range_K', [0, 9999])
            compiled_evaluator = None
            compiled_species = None
            if self._vapour_rail_catalog is not None:
                try:
                    compiled_species = self._vapour_rail_catalog.species[name]
                except KeyError:
                    pass
            if (
                (coefficient_refusal is not None
                 or (coefficients is not None and coefficients[0] <= 0.0))
                and self._vapour_rail_catalog is not None
                and compiled_species is not None
            ):
                try:
                    # b-189-exempt: applicability gated at loop top
                    compiled_evaluator = self._vapour_rail_catalog.evaluator_for(
                        name
                    )
                except (KeyError, ValueError):
                    pass
            if coefficient_refusal is not None and compiled_evaluator is None:
                _append_antoine_skip_notice(
                    warnings,
                    antoine_skip_notice_keys,
                    antoine,
                    species=name,
                    site="builtin_vapor_pressure.oxide_vapor_antoine",
                    temperature_K=T_K,
                    reason=_antoine_skip_reason_for_refusal(
                        coefficient_refusal
                    ),
                )
                continue
            if coefficients is not None:
                A, B, C = coefficients
            coefficient_block = (
                "compiled_reference_pressure_model"
                if compiled_evaluator is not None
                else COEFF_BLOCK_ANTOINE
            )
            compiled_source_basis = (
                _compiled_source_reaction_basis(
                    self._vapour_rail_catalog, compiled_species
                )
                if self._vapour_rail_catalog is not None
                and compiled_species is not None
                else None
            )

            parent_oxide = data.get('parent_oxide', '')
            if (
                name == "FeO_association_gas"
                and float(melt_account_mol.get("FeO", 0.0) or 0.0) <= 0.0
            ):
                # This is association at pure-Fe saturation, but it is an
                # available carrier only when the source FeO component exists.
                continue
            activity_factor = 1.0
            activity_exponent = 0.0
            oxide_activity = None
            if (
                compiled_source_basis is not None
                and compiled_source_basis["activity_exponent"] > 0.0
                and not parent_oxide
            ):
                raise VaporPressureComputationError(
                    f"{name}: source reaction declares a melt activity without a parent oxide"
                )
            if parent_oxide:
                retain_analytical_channel = (
                    compiled_evaluator is not None
                    or compiled_source_basis is not None
                    or bool(data.get("retain_analytical_pressure_channel", False))
                )
                activity_exponent_value = data.get('oxide_activity_exponent')
                if compiled_source_basis is not None:
                    activity_exponent = float(
                        compiled_source_basis["activity_exponent"]
                    )
                elif activity_exponent_value is None:
                    activity_exponent = (
                        0.0 if name == "FeO_association_gas" else 1.0
                    )
                else:
                    activity_exponent = float(activity_exponent_value)
                oxide_activity = _high_t_activity_for_parent(
                    parent_oxide,
                    melt_account_mol,
                    temperature_K=T_K,
                    authority=vapour_activity_authority,
                )
                if oxide_activity is None:
                    continue
                declared_activity_component = (
                    compiled_source_basis.get("activity_component_id")
                    if compiled_source_basis is not None
                    else None
                )
                if declared_activity_component is not None:
                    try:
                        reported_activity = _liquid_melt_activity_for_component(
                            oxide_activity,
                            declared_activity_component,
                        )
                    except VaporPressureComputationError as exc:
                        raise VaporPressureComputationError(
                            f"{name}: {exc}"
                        ) from exc
                    a_ox = reported_activity
                elif data.get("source_activity_basis") == "parent_oxide":
                    a_ox = oxide_activity.thermodynamic_parent_activity()
                    reported_activity = a_ox
                else:
                    # These rows declare activity on the single-cation
                    # formula unit used by their source reaction. If that
                    # reaction consumes n such units, mass action is
                    # a_single**n; converting to a^(1/n) and raising it back
                    # would erase the reaction stoichiometry.
                    reported_activity = oxide_activity.activity
                    a_ox = reported_activity
                if oxide_activity.activity <= 0.0 or (
                    not retain_analytical_channel
                    and oxide_activity.activity <= 1e-10
                ):
                    continue
                if oxide_activity.warning:
                    warnings.append(oxide_activity.warning)
                activities[name] = reported_activity
                activity_factor = max(reported_activity, 0.0) ** activity_exponent

            valid_range = _range_tuple(valid)
            if compiled_evaluator is None and valid_range is not None:
                valid_low, valid_high = valid_range
                if T_K < valid_low or T_K > valid_high:
                    oxide_vapor_extrapolations[name] = _vapor_pressure_temperature_extrapolation_notice(
                        temperature_K=T_K, valid_range_K=(valid_low, valid_high),
                        reason="oxide_vapor_pressure_out_of_validated_range",
                    )
                    warnings.append(
                        f"{name} oxide-vapor Antoine fit extrapolated beyond "
                        f"valid_range_K [{valid_low:g}, {valid_high:g}] at {T_K:.2f} K"
                    )
            source_activity_floor_notice = None
            surface_oxygen_notice = None
            if compiled_evaluator is not None:
                assert compiled_species is not None
                if (
                    parent_oxide
                    and reported_activity < COMPILED_SOURCE_ACTIVITY_FLOOR
                ):
                    source_activity_floor_notice = {
                        "authority_level": "extrapolated",
                        "reason": COMPILED_SOURCE_ACTIVITY_FLOOR_REASON,
                        "certified_band": {
                            "source_activity": (
                                COMPILED_SOURCE_ACTIVITY_FLOOR,
                                1.0,
                            )
                        },
                        "source_activity_used": float(reported_activity),
                    }
                try:
                    domain_transition = declared_domain_transition(
                        compiled_species, T_K
                    )
                except DomainPolicyError as exc:
                    raise VaporPressureComputationError(
                        f"{name}: {exc}"
                    ) from exc
                if domain_transition.detail:
                    oxide_vapor_extrapolations[name] = {
                        "reason": "outside_declared_evaluator_domain",
                        "notice": domain_transition.detail,
                    }
                    warnings.append(domain_transition.detail)
                # Explicit unit/reference inputs here are the declared standard
                # reaction reference, not evaluator defaults. The live point
                # below uses the physical activity and the evaluator's named
                # oxygen channel.
                reference_evaluation = compiled_evaluator.evaluate(
                    T_K,
                    source_activity=1.0,
                    pO2_bar=compiled_evaluator.pO2_reference_bar,
                )
                evaluator_pO2_bar = _surface_pO2_for_channel(name)
                activity_for_pressure = (
                    max(reported_activity, COMPILED_SOURCE_ACTIVITY_FLOOR)
                    if parent_oxide
                    else 1.0
                )
                P_reference_Pa = reference_evaluation.pressure_pa
                pO2_exponent = (
                    float(compiled_source_basis["pO2_exponent"])
                    if compiled_source_basis is not None
                    else float(compiled_evaluator.pO2_exponent)
                )
                pO2_reference_bar = max(
                    1e-30, float(compiled_evaluator.pO2_reference_bar)
                )
                evaluation = compiled_evaluator.evaluate(
                    T_K,
                    source_activity=activity_for_pressure,
                    pO2_bar=evaluator_pO2_bar,
                )
                surface_oxygen_notice = evaluation.extrapolation_notice
                # Retain the evaluator's reference-pressure arithmetic. If a
                # compatibility exponent differs from source stoichiometry,
                # multiply only by the ratio between the reaction-derived and
                # compiled powers at this same surface state.
                activity_delta_exponent = (
                    activity_exponent - compiled_evaluator.activity_exponent
                )
                pO2_delta_exponent = (
                    pO2_exponent - compiled_evaluator.pO2_exponent
                )
                P_eq_Pa = evaluation.pressure_pa
                if activity_delta_exponent:
                    P_eq_Pa *= activity_for_pressure ** activity_delta_exponent
                if pO2_delta_exponent and not (
                    name == "SiO" and pO2_exponent == -0.5
                ):
                    correction_term, correction_potential = (
                        _o2_channel_term_and_potential(
                            pO2_exponent=pO2_delta_exponent,
                            pO2_bar=evaluator_pO2_bar,
                            pO2_reference_bar=pO2_reference_bar,
                            temperature_K=T_K,
                            reaction_plane=REACTION_PLANE_MELT_INTERFACE,
                        )
                    )
                    if correction_potential is not None and surface_oxygen_notice is None:
                        notice = correction_potential.observation_or_setpoint_receipt.get(
                            "extrapolation_notice"
                        )
                        if isinstance(notice, Mapping):
                            surface_oxygen_notice = dict(notice)
                    P_eq_Pa *= channel_linear_mass_action_factor(
                        correction_term, correction_potential
                    )
                activity_factor = (
                    activity_for_pressure ** activity_exponent
                )
                pO2_scaled = bool(pO2_exponent)
                P_eq_Pa = _require_finite_vapor_value(
                    P_eq_Pa,
                    species=name,
                    field="P_eq_compiled_source_reaction",
                )
                if evaluation.out_of_range:
                    existing_notice = oxide_vapor_extrapolations.get(name)
                    existing_reason = (
                        existing_notice.get("reason")
                        if isinstance(existing_notice, dict)
                        else None
                    )
                    oxide_vapor_extrapolations[name] = (
                        _vapor_pressure_temperature_extrapolation_notice(
                            temperature_K=T_K,
                            valid_range_K=compiled_evaluator.valid_temperature_K,
                            reason=(
                                existing_reason
                                or "oxide_vapor_pressure_out_of_validated_range"
                            ),
                        )
                    )
                    oxide_vapor_extrapolations[name]["status"] = (
                        evaluation.status
                    )
                    oxide_vapor_extrapolations[name]["acquisition_flag"] = (
                        evaluation.acquisition_flag
                    )
                    warnings.append(str(evaluation.status))
                    # Premise: the compiled evaluator's consequence-aware
                    # continuation is its best available point estimate; refusing
                    # to publish it would assert zero carrier outside the source
                    # window and create a discontinuity at every grid floor.
                    # Algebra: P_eq = 10**log10(P_cont),
                    # with activity and fO2 powers already applied exactly once
                    # by this source K plus reaction-derived powers. Units:
                    # P_eq remains Pa. Sanity: only the two status and
                    # acquisition metadata change at the boundary;
                    # the pressure remains continuous for every status-bearing
                    # compiled carrier.
            else:
                assert coefficients is not None
                # Premise: above-band SiO retains its source reaction fit.
                # Algebra: log10(P_reference/Pa) = A - B/(T_K+C), unchanged;
                # B and T_K+C carry K, so the exponent is dimensionless.
                # At the certified edge the same expression is continuous.
                # This preserves the trend, not a certified error bound.
                log_P = _antoine_log10_pressure(A, B, C, T_K)
                P_reference_Pa = _pow10_pressure_or_raise(
                    log_P,
                    species=name,
                    field="P_reference_Antoine_Pa",
                )
                P_eq_Pa = P_reference_Pa
                pO2_scaled = False
                if parent_oxide:
                    P_eq_Pa = _require_finite_vapor_value(
                        P_eq_Pa * activity_factor,
                        species=name,
                        field="P_eq_activity",
                    )

                pO2_exponent_value = data.get('pO2_exponent')
                if compiled_source_basis is not None:
                    pO2_exponent = float(
                        compiled_source_basis["pO2_exponent"]
                    )
                elif pO2_exponent_value is None:
                    pO2_exponent = (
                        0.5 if name == "FeO_association_gas" else 0.0
                    )
                else:
                    pO2_exponent = float(pO2_exponent_value)
            if compiled_evaluator is None and pO2_exponent:
                pO2_reference_bar = max(
                    1e-30, float(data.get('pO2_reference_bar', 1.0) or 1.0)
                )
                # Legacy reaction rows consume the same surface pO2 as the
                # compiled and Ellingham channels.
                o2_term, o2_potential = _o2_channel_term_and_potential(
                    pO2_exponent=pO2_exponent,
                    pO2_bar=_surface_pO2_for_channel(name),
                    pO2_reference_bar=pO2_reference_bar,
                    temperature_K=T_K,
                    reaction_plane=REACTION_PLANE_MELT_INTERFACE,
                )
                if o2_potential is not None:
                    notice = o2_potential.observation_or_setpoint_receipt.get(
                        "extrapolation_notice"
                    )
                    if isinstance(notice, Mapping):
                        surface_oxygen_notice = dict(notice)
                P_eq_Pa = _require_finite_vapor_value(
                    P_eq_Pa
                    * channel_linear_mass_action_factor(o2_term, o2_potential),
                    species=name,
                    field="P_eq_pO2",
                )
                pO2_scaled = True

            # SiO mass-action by the shared surface pO2:
            # p(SiO) scales as 1/sqrt(pO2).
            # Premise: the fitted SiO Antoine row is the standard-reaction
            # term at declared pO2_reference_bar (1e-9 bar), not at the body
            # vacuum floor. Algebra for SiO2(l)->SiO(g)+0.5 O2(g):
            #   P = P_ref * a_SiO2 * sqrt(p_ref / pO2)
            # applied once on BOTH sides of p_ref (boost below ref, suppress
            # above). Unit check: bar/bar is dimensionless. Sanity: at
            # pO2=p_ref the factor is 1; at the legal lunar floor 1.3e-12 bar
            # the factor is sqrt(1e-9/1.3e-12)≈27.735 — a silent clip to
            # unity below p_ref was an under-extraction bug. The shared
            # surface owner supplies physical melt pO2; the transport
            # headspace value does not alter the equilibrium pressure.
            if name == 'SiO' and not pO2_exponent:
                sio_reference_bar = max(
                    1e-30,
                    float(
                        data.get('pO2_reference_bar', vacuum_floor_bar)
                        or vacuum_floor_bar
                    ),
                )
                # The sqrt mass action consumes the shared surface potential.
                sio_o2_potential = o2_potential_from_pO2_bar(
                    pO2_bar=_surface_pO2_for_channel(name),
                    temperature_K=T_K,
                    reaction_plane=REACTION_PLANE_MELT_INTERFACE,
                    pO2_reference_bar=sio_reference_bar,
                )
                notice = sio_o2_potential.observation_or_setpoint_receipt.get(
                    "extrapolation_notice"
                )
                if isinstance(notice, Mapping):
                    surface_oxygen_notice = dict(notice)
                pO2_scaled = True

            reaction = data.get('reaction')
            reaction_formula = (
                reaction.get('formula', '')
                if isinstance(reaction, Mapping)
                else ''
            )
            compiled_standard_state_audit = None
            if compiled_source_basis is not None and activity_exponent > 0.0:
                from simulator.vapour_rail.catalog import _strip_phase_suffix

                K_phase = compiled_source_basis.get("K_reference_phase")
                activity_reference = (
                    compiled_source_basis.get("activity_reference") or {}
                )
                declared_phase = str(activity_reference.get("phase") or "")
                K_reference_formula_unit = (
                    compiled_source_basis.get("K_reference_formula_unit")
                    or compiled_source_basis.get("activity_component_id")
                )
                actual_activity_basis = (
                    "liquid Raoultian parent-formula melt activity"
                    if oxide_activity is not None
                    and _strip_phase_suffix(
                        str(
                            compiled_source_basis.get(
                                "activity_component_id"
                            )
                            or ""
                        )
                    )
                    == oxide_activity.parent_oxide
                    else "liquid Raoultian single-cation melt activity"
                )
                conversion_applied = False
                conversion_grounded = False
                formula_unit_exponent = (
                    _liquid_standard_formula_unit_exponent(
                        compiled_source_basis, parent_oxide
                    )
                )
                if K_phase == "crystalline":
                    # For q condensed units, JANAF contributes
                    # Δlog10(K)=q ΔG_fus°/(R T ln 10). The shared fallback
                    # helper supplies the per-unit term; it is positive below
                    # Tm and zero at the crystal/liquid table crossing.
                    fusion_oxide = parent_oxide
                    if str(K_reference_formula_unit or "").endswith("(II)"):
                        fusion_oxide = f"{parent_oxide}(II)"
                    multiplier = _liquid_standard_multiplier(
                        channel=name,
                        oxide=fusion_oxide,
                        K_reference_phase=(
                            f"{K_reference_formula_unit}; crystalline source K"
                        ),
                        activity_exponent=formula_unit_exponent,
                    )
                    conversion_applied = (
                        f"{name}" not in activity_standard_state_flags
                    )
                    conversion_grounded = conversion_applied
                    P_reference_Pa = _require_finite_vapor_value(
                        P_reference_Pa * multiplier,
                        species=name,
                        field="P_reference_liquid_standard_state",
                    )
                    P_eq_Pa = _require_finite_vapor_value(
                        P_eq_Pa * multiplier,
                        species=name,
                        field="P_eq_liquid_standard_state",
                    )
                elif K_phase == "liquid" and declared_phase == "liquid":
                    conversion_grounded = True
                elif K_phase == "liquid":
                    _standard_state_caveat(
                        channel=name,
                        K_reference_phase=(
                            f"liquid source K on {K_reference_formula_unit}"
                        ),
                        activity_reference_phase=(
                            f"{declared_phase or 'undeclared'} activity reference "
                            f"for {compiled_source_basis['activity_component_id']}"
                        ),
                        reason=(
                            "The selected source reaction declares an activity "
                            "reference that differs from the liquid melt activity "
                            "used by its K; the estimate is retained with an "
                            "engine-model caveat."
                        ),
                        activity_exponent=formula_unit_exponent,
                    )
                elif K_phase is None:
                    _standard_state_caveat(
                        channel=name,
                        K_reference_phase=(
                            f"unresolved source reaction for "
                            f"{K_reference_formula_unit}"
                        ),
                        activity_reference_phase=actual_activity_basis,
                        reason=(
                            "The selected source reaction does not ground the "
                            "condensed K phase; its estimate is retained without "
                            "a standard-state conversion."
                        ),
                        activity_exponent=formula_unit_exponent,
                    )
                else:
                    _standard_state_caveat(
                        channel=name,
                        K_reference_phase=(
                            f"{K_phase} source K on "
                            f"{K_reference_formula_unit}"
                        ),
                        activity_reference_phase=actual_activity_basis,
                        reason=(
                            "The selected K phase does not match the liquid "
                            "melt activity supplied by the provider, and no "
                            "grounded JANAF conversion applies; the estimate "
                            "is retained."
                        ),
                        activity_exponent=formula_unit_exponent,
                    )
                compiled_standard_state_audit = {
                    "source_reaction_id": compiled_species.source_reaction_id,
                    "K_reference_phase": K_phase,
                    "K_formula_unit": K_reference_formula_unit,
                    "K_formula_unit_stoichiometry": (
                        compiled_source_basis["activity_stoichiometry"]
                    ),
                    "activity_reference": dict(activity_reference),
                    "provider_activity_reference": actual_activity_basis,
                    "activity_exponent": activity_exponent,
                    "pO2_exponent": pO2_exponent,
                    "consistent_after_conversion": conversion_grounded,
                    "conversion_applied": conversion_applied,
                }
            elif parent_oxide and (
                f"{parent_oxide}(cr)" in reaction_formula
                or f"{parent_oxide}(s)" in reaction_formula
            ):
                # The source K consumes the displayed crystalline parent
                # formula unit, but the provider reports a liquid-standard
                # activity. For q parent units, Δlog10(K)=q ΔG_fus°/(RT ln10).
                # Units: q and the log shift are dimensionless. Sanity: the
                # shift is positive below Tm and zero at the JANAF crossing.
                activity_exponent_for_standard_state = (
                    float(activity_exponent)
                )
                if activity_exponent_for_standard_state > 0.0:
                    multiplier = _liquid_standard_multiplier(
                        channel=name,
                        oxide=parent_oxide,
                        K_reference_phase=(
                            f"{reaction_formula}; crystalline {parent_oxide}"
                        ),
                        activity_exponent=activity_exponent_for_standard_state,
                    )
                    P_reference_Pa = _require_finite_vapor_value(
                        P_reference_Pa * multiplier,
                        species=name,
                        field="P_reference_liquid_standard_state",
                    )
                    P_eq_Pa = _require_finite_vapor_value(
                        P_eq_Pa * multiplier,
                        species=name,
                        field="P_eq_liquid_standard_state",
                    )

            if name == "SiO":
                from simulator.chemistry.ellingham_graph import (
                    _sio_oxygen_pressure_factor,
                )

                sio_reference_bar = max(
                    1e-30,
                    float(
                        data.get("pO2_reference_bar", vacuum_floor_bar)
                        or vacuum_floor_bar
                    ),
                )
                P_eq_Pa = P_reference_Pa * activity_factor
                P_eq_Pa *= _sio_oxygen_pressure_factor(
                    _surface_pO2_for_channel(name), sio_reference_bar
                )
                pO2_scaled = True

            retain_analytical_channel = (
                compiled_evaluator is not None
                or compiled_source_basis is not None
                or bool(data.get("retain_analytical_pressure_channel", False))
            )
            if _publishes_vapor_pressure(
                P_eq_Pa,
                retain_subthreshold=(
                    retain_analytical_channel
                    or retain_high_t_openimcc_carriers
                ),
            ):
                vapor_pressures[name] = P_eq_Pa
                # Above-band predictions remain diagnostic-limited, including
                # the SiO continuation without a second certified interval.
                oxide_extrapolated = name in oxide_vapor_extrapolations
                source_label = vapor_pressure_source_label(
                    (
                        "builtin_extrapolation_limited"
                        if oxide_extrapolated
                        else "builtin_authoritative"
                    ),
                    data,
                    coefficient_block=coefficient_block,
                    temperature_K=T_K,
                    authority_limited_by_ellingham_fit_range=(
                        name in ellingham_extrapolations
                    ),
                )
                if oxide_extrapolated:
                    source_label = (
                        f"{source_label}:"
                        "extrapolated_beyond_valid_range_K"
                    )
                if source_activity_floor_notice is not None:
                    source_label = (
                        f"{source_label}:{COMPILED_SOURCE_ACTIVITY_FLOOR_REASON}"
                    )
                vapor_pressure_sources[name] = source_label
                vapor_pressure_provenance[name] = {
                    "pressure_kind": _runtime_pressure_kind(
                        data,
                        coefficient_block,
                        effective_scaled=(
                            activity_factor != 1.0 or pO2_scaled
                        ),
                    ),
                    "P_reference_Antoine_Pa": P_reference_Pa,
                    "P_eq_Pa": P_eq_Pa,
                    "pO2_bar": _surface_pO2_for_channel(name),
                    "pO2_exponent": (
                        -0.5
                        if compiled_evaluator is None
                        and name == "SiO"
                        and not pO2_exponent
                        else pO2_exponent
                    ),
                    "activity_factor": activity_factor,
                    "oxide_activity_exponent": activity_exponent,
                    "source_label": source_label,
                }
                oxygen_notice = surface_oxygen_notice
                if name == "SiO":
                    surface_pO2_bar = _surface_pO2_for_channel(name)
                    certified_band = (
                        MELT_DISSOCIATION_PO2_MASS_ACTION_CERTIFIED_MIN_BAR,
                        MELT_DISSOCIATION_PO2_MAX_BAR,
                    )
                    if not certified_band[0] <= surface_pO2_bar <= certified_band[1]:
                        oxygen_notice = dict(oxygen_notice or {})
                        oxygen_notice.update(
                            {
                                "reason": "pO2_outside_evaluator_band",
                                "authority_level": "extrapolated",
                                "certified_band": {
                                    "pO2_bar": certified_band
                                },
                                "pO2_bar_used": surface_pO2_bar,
                                "was_clamped": False,
                            }
                        )
                        warnings.append(
                            "pO2_outside_evaluator_band: species=SiO "
                            f"pO2_bar={surface_pO2_bar!r} "
                            f"certified_band={certified_band!r} "
                            "authority_level=extrapolated"
                        )
                if oxygen_notice is not None:
                    vapor_pressure_provenance[name].setdefault(
                        "extrapolation_notice", dict(oxygen_notice)
                    )
                if source_activity_floor_notice is not None:
                    vapor_pressure_provenance[name][
                        "source_activity_floor_notice"
                    ] = dict(source_activity_floor_notice)
                    vapor_pressure_provenance[name].setdefault(
                        "extrapolation_notice",
                        dict(source_activity_floor_notice),
                    )
                if compiled_evaluator is not None:
                    vapor_pressure_provenance[name][
                        "P_reference_model_Pa"
                    ] = P_reference_Pa
                if compiled_standard_state_audit is not None:
                    vapor_pressure_provenance[name][
                        "compiled_standard_state_audit"
                    ] = dict(compiled_standard_state_audit)
                if compiled_evaluator is not None and parent_oxide == "P2O5":
                    vapor_pressure_provenance[name][
                        "oxygen_fugacity_channel"
                    ] = compiled_evaluator.oxygen_fugacity_channel
                if oxide_activity is not None:
                    vapor_pressure_provenance[name].update(
                        oxide_activity.provenance()
                    )
                    vapor_pressure_provenance[name][
                        "equivalent_parent_oxide_activity"
                    ] = a_ox
                warn_pseudo_vapor_pressure_fallback(
                    name,
                    data,
                    self._pseudo_vapor_pressure_warning_seen,
                    stacklevel=2,
                )
            else:
                _record_reporting_threshold_omission(
                    below_reporting_threshold_omissions,
                    name,
                    P_eq_Pa,
                    field="P_eq_Pa",
                    pressure_rail="oxide_vapor",
                )

        # The carrier adapter copies this field into its public extra. Keep its
        # notice aligned with the temperature-extrapolation diagnostic.
        for extrapolations, reason in (
            (
                metal_extrapolations,
                "metal_vapor_pressure_out_of_validated_range",
            ),
            (
                oxide_vapor_extrapolations,
                "oxide_vapor_pressure_out_of_validated_range",
            ),
        ):
            for species, notice in extrapolations.items():
                notice.setdefault("authority_level", "extrapolated")
                notice.setdefault("reason", reason)
                provenance = vapor_pressure_provenance.get(species)
                if provenance is not None:
                    provenance["extrapolation_notice"] = dict(notice)

        # YAML authority/bracket labels (pressure-neutral; Bug B pattern).
        species_authority: dict[str, dict[str, Any]] = {}
        for species, provenance in vapor_pressure_provenance.items():
            row = metals_data.get(species) or oxide_vapors_data.get(species)
            authority_fields = _species_authority_fields(row)
            if not authority_fields:
                continue
            provenance.update(authority_fields)
            species_authority[species] = {
                key: authority_fields[key]
                for key in (
                    "authority_class",
                    "declared_compensation",
                    "pressure_bracket",
                    "coherent_pair",
                    "shadow_bracket",
                    "pseudo_antoine_status",
                )
                if key in authority_fields
            }

        _attach_high_t_activity_provenance(
            authority=vapour_activity_authority,
            metals_data=metals_data,
            oxide_vapors_data=oxide_vapors_data,
            vapor_pressure_sources=vapor_pressure_sources,
            vapor_pressure_provenance=vapor_pressure_provenance,
        )

        if surface_floor_standard_state_caveat is not None:
            for species, provenance in vapor_pressure_provenance.items():
                channel_caveat = dict(surface_floor_standard_state_caveat)
                channel_caveat["species"] = species
                existing_caveat = activity_standard_state_flags.get(species)
                if existing_caveat is not None:
                    combined_caveat = dict(existing_caveat)
                    combined_caveat[
                        "surface_metal_saturation_floor_caveat"
                    ] = channel_caveat
                else:
                    combined_caveat = channel_caveat
                activity_standard_state_flags[species] = combined_caveat
                provenance["engine_model_caveat"] = combined_caveat
                provenance[
                    "surface_metal_saturation_floor_caveat"
                ] = channel_caveat

        floor_inversion_notices = _attach_pO2_floor_inversion_notices(
            vapor_pressures=vapor_pressures,
            vapor_pressure_sources=vapor_pressure_sources,
            vapor_pressure_provenance=vapor_pressure_provenance,
            fO2_log=(
                float(intrinsic_fO2_log)
                if intrinsic_fO2_log is not None
                else None
            ),
            was_clamped=melt_dissociation_pO2_clamped,
        )
        if floor_inversion_notices:
            flagged = ",".join(sorted(floor_inversion_notices))
            warnings.append(
                f"{MELT_DISSOCIATION_PO2_FLOOR_INVERSION_REASON}: "
                f"species={flagged} "
                f"pO2_bar={MELT_DISSOCIATION_PO2_MIN_BAR:g} "
                "authority_level=extrapolated "
                "certified_band_pO2_bar=["
                f"{MELT_DISSOCIATION_PO2_MASS_ACTION_CERTIFIED_MIN_BAR:g}, "
                f"{MELT_DISSOCIATION_PO2_MAX_BAR:g}]"
            )

        diagnostic = {
            "vapor_pressures_Pa": vapor_pressures,
            "vapor_pressures_source": vapor_pressure_sources,
            "vapor_pressure_numerator_provenance": vapor_pressure_provenance,
            "below_reporting_threshold_omissions": (
                below_reporting_threshold_omissions
            ),
            "activities": activities,
            "activities_provider": "BuiltinVaporPressureProvider",
            "activities_standard_state": {
                "convention": "raoultian_pure_endmember",
                "phase": "liquid",
                "reference_pressure_bar": 1.0,
                "reference_temperature_K": None,
                "component_basis": "raoultian_pure_endmember",
            },
            # Exact intrinsic-melt oxygen channel used above for metal-source
            # dissociation. Catalog activity evaluation must consume this solve
            # input, never reconstruct it from a later EquilibriumResult or
            # substitute transport/headspace pO2.
            "source_reaction_fO2_bar": (
                melt_dissociation_pO2_bar
                if intrinsic_fO2_log_supplied
                else None
            ),
            # Exact pre-clamp redox input for the t-568 typed Fe shadow. The
            # existing bar-valued field above stays the live evaluator channel.
            "source_reaction_fO2_log10": (
                float(intrinsic_fO2_log)
                if intrinsic_fO2_log_supplied
                else None
            ),
            "source_reaction_activity_pressure_bar": float(vacuum_floor_bar),
            "source_reaction_redox_model_id": "REF-001-kress-carmichael-1991",
            "source_reaction_composition_wt_pct": dict(comp_wt),
            "melt_dissociation_pO2_clamped_to_physical_envelope": (
                melt_dissociation_pO2_clamped
            ),
            "surface_oxygen_potential_bar": melt_dissociation_pO2_bar,
            "surface_oxygen_potential_inputs_bar": dict(
                surface_pO2_inputs_bar
            ),
            "activity_standard_state_flags": activity_standard_state_flags,
            "pO2_floor_inversion_notices_by_species": floor_inversion_notices,
            "pO2_bar": transport_pO2_bar,
            "vacuum_floor_bar": vacuum_floor_bar,
            "extrapolated_beyond_valid_range_K": {
                **metal_extrapolations,
                **oxide_vapor_extrapolations,
            },
            "ellingham_extrapolated_beyond_fit_range_K": (
                {
                    species: data
                    for species, data in ellingham_extrapolations.items()
                    if data.get("authority_status") == "extrapolation_limited"
                }
            ),
            "ellingham_authority": ellingham_authority_diagnostic(
                ellingham_extrapolations,
                consumer="builtin-vapor-pressure",
            ),
            "vapor_pressure_authority": vapor_pressure_authority_diagnostic(
                vapor_pressure_authority_limits,
                consumer="builtin-vapor-pressure",
            ),
            "structural_activity_reference": structural_activity_reference,
            "melt_oxide_activity_model": {
                "basis": "single-cation mole fraction",
                "tier": MELT_OXIDE_ACTIVITY_TIER,
                "limitation": MELT_OXIDE_ACTIVITY_LIMITATION,
                "alphamelts_cross_check_status": ALPHAMELTS_CROSS_CHECK_STATUS,
            },
            "species_authority": species_authority,
        }
        if high_t_activity_authority is not None:
            selected_parent_activities = {}
            selected_parent_provenance = {}
            for parent in melt_account_mol:
                selected = _high_t_activity_for_parent(
                    parent, melt_account_mol, temperature_K=T_K,
                    authority=high_t_activity_authority,
                )
                if selected is not None:
                    analytical_fe = (
                        parent == "FeO"
                        and not _high_t_fe_activity_selected(high_t_activity_authority)
                    )
                    selected_parent_activities[parent] = (
                        below_cap_fe_activity
                        if analytical_fe else selected.thermodynamic_parent_activity()
                    )
                    from_openimcc = selected.authority_status in {
                        "openimcc", "openimcc_continuation",
                    }
                    reason = selected.warning or selected.authority_status
                    if analytical_fe:
                        reason = (
                            (high_t_activity_authority.get("fallback_reason") or {}).get("code")
                            or "openimcc_fe_activity_unavailable"
                        )
                    elif parent in _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS:
                        reason = "openimcc_authority_excluded"
                    elif parent not in _HIGH_T_FLUX_OXIDES:
                        reason = "outside_openimcc_activity_coverage"
                    selected_parent_provenance[parent] = {
                        "provider": "openimcc" if from_openimcc else "internal-analytical",
                        "authority": (
                            below_cap_fe_activity_basis if analytical_fe
                            else selected.activity_model
                        ),
                        "reason": reason,
                        "activity": selected_parent_activities[parent],
                        "component_basis": "parent_oxide_formula",
                    }
            high_t_activity_authority["selected_parent_activities"] = selected_parent_activities
            high_t_activity_authority["selected_parent_activity_provenance"] = selected_parent_provenance
            providers = {row["provider"] for row in selected_parent_provenance.values()}
            high_t_activity_authority["selected_parent_activities_provider"] = (
                "mixed" if len(providers) > 1 else next(iter(providers), None)
            )
            high_t_activity_authority["selected_parent_activities_standard_state"] = {
                **diagnostic["activities_standard_state"],
                "component_basis": "parent_oxide_formula",
            }
            diagnostic["high_t_melt_activity"] = dict(
                high_t_activity_authority
            )
        if feo_activity_diagnostic is not None:
            diagnostic["a_FeO_calphad"] = feo_activity_diagnostic
        if metal_saturation_floor_notice is not None:
            diagnostic["melt_metal_saturation_floor_notice"] = (
                metal_saturation_floor_notice
            )

        return IntentResult(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            status="ok",
            transition=None,
            control_audit=control_audit,
            diagnostic=diagnostic,
            warnings=tuple(
                _antoine_skip_notices_for_omitted_species(
                    warnings,
                    vapor_pressures,
                )
            ),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_transport_pO2_bar(self, request: IntentRequest) -> float:
        """Pick up the transport/overhead pO2 (bar) from the caller.

        The simulator computes the commanded overhead pO2 in
        :meth:`EquilibriumMixin._commanded_pO2_bar` and passes it through
        ``control_inputs['pO2_bar']`` to keep parity with the legacy
        ``_internal_analytical_equilibrium``. If that explicit transport channel is
        absent, preserve the old fallback to the standard ``fO2_log``
        channel; if neither is supplied, fall back to the
        numerical vacuum floor.
        """

        return resolve_transport_pO2_bar(request)

    def _resolve_intrinsic_melt_fO2_log(
        self,
        request: IntentRequest,
        *,
        default_transport_pO2_bar: float | None = None,
    ) -> float:
        """Resolve the intrinsic-melt redox fO2 channel independently.

        ``control_inputs['intrinsic_fO2_log']`` is the explicit redox
        channel used by melt diagnostics. ``control_inputs['pO2_bar']``
        remains the transport/overhead channel and must not override an
        explicit or request-level melt fO2 value.
        """

        controls = request.control_inputs or {}
        intrinsic_fO2_log = controls.get('intrinsic_fO2_log')
        if intrinsic_fO2_log is not None:
            return float(intrinsic_fO2_log)
        if request.fO2_log is not None:
            return float(request.fO2_log)
        transport_pO2_bar = (
            float(default_transport_pO2_bar)
            if default_transport_pO2_bar is not None
            else self._resolve_transport_pO2_bar(request)
        )
        return math.log10(max(transport_pO2_bar, 1e-30))
