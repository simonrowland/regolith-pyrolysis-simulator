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
  request's ``temperature_C``. Non-FeO metal release reads the independently
  supplied intrinsic-melt fO2; overhead ``pO2_bar`` remains the gas-side
  transport/backpressure channel (and the explicit SiO lever). Only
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
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from engines.antoine import (
    _AntoineCoefficientRefusal,
    _is_missing_antoine_intercept,
    _antoine_skip_notices_for_omitted_species,
    _append_antoine_skip_notice,
    _antoine_log10_pressure,
    _antoine_skip_reason_for_refusal,
    _read_antoine_coefficients,
)
from simulator.chemistry.vapor_pressure_common import (
    VaporPressureComputationError,
    VaporPressureNumericalOverflowError,
    _pow10_pressure_or_raise,
    _range_tuple,
    _require_finite_vapor_value,
)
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
    ellingham_authority_diagnostic,
    ellingham_authority_limit,
    ellingham_delta_g_kj_per_mol_o2,
    ellingham_fit_range_K,
    ellingham_metal_phase_kind,
    ellingham_stoichiometry,
)
from simulator.chemistry.melt_activity import (  # noqa: E402
    ALPHAMELTS_CROSS_CHECK_STATUS,
    MELT_OXIDE_ACTIVITY_LIMITATION,
    MELT_OXIDE_ACTIVITY_TIER,
    melt_oxide_activity,
    normalize_high_t_melt_activity,
    single_cation_component_formula,
    single_cation_mole_fractions,
    vapour_compiled_source_activity,
    vapour_legacy_oxide_activity,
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
    Transport-channel species (Fe, SiO) keep overhead pO2 and are skipped
    when that pO2 is not the floor.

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
    """Single choke: flag published metal P that used the pO2 floor."""

    from simulator.vapour_rail.instrumentation import public_carrier_notices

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
        # Preserve existing singular or plural extrapolation notices.
        if not public_carrier_notices(provenance).get("extrapolation_notice"):
            provenance["extrapolation_notice"] = notice
        vapor_pressure_provenance[str(species)] = provenance
        source = str(vapor_pressure_sources.get(species) or "")
        if source and token not in source.split(":"):
            vapor_pressure_sources[species] = f"{source}:{token}"
    return notices


def _direct_continuation_band(
    notice: Mapping[str, Any],
) -> tuple[float, float] | None:
    """Certified temperature band on a direct continuation notice, if it has one."""

    raw = notice.get("valid_range_K")
    if not (
        isinstance(raw, (list, tuple))
        and not isinstance(raw, (str, bytes))
        and len(raw) == 2
    ):
        certified = notice.get("certified_band")
        raw = certified.get("temperature_K") if isinstance(certified, Mapping) else None
    if not (
        isinstance(raw, (list, tuple))
        and not isinstance(raw, (str, bytes))
        and len(raw) == 2
    ):
        return None
    try:
        return (float(raw[0]), float(raw[1]))
    except (TypeError, ValueError):
        return None


# Every map this provider publishes to say a vapour pressure was
# extrapolated. The registrar below is the only reader. A new map is a new
# row here; the generative test enumerates the rows and fails while the map
# is undisclosed. ``temperature_band`` is copied onto carrier notices before
# publication. ``ellingham_fit_band`` is not: its record is
# ``authority_status="extrapolation_limited"``, and a compiled neighbour's
# disclosure does not name that Ellingham law.
PUBLISHED_EXTRAPOLATION_CLASSES: tuple[tuple[str, str], ...] = (
    ("temperature_band", "extrapolated_beyond_valid_range_K"),
    ("ellingham_fit_band", "ellingham_extrapolated_beyond_fit_range_K"),
)


def _register_direct_flagged_continuations(
    *,
    vapor_pressures: Mapping[str, float],
    vapor_pressure_provenance: Mapping[str, Mapping[str, Any]],
    disclosure_before: Sequence[Mapping[str, Any]],
    published_extrapolation_maps: Mapping[str, Mapping[str, Any]],
    executed_compiled_laws: Mapping[str, Any],
) -> None:
    """Register every published continuation evaluate() did not already record.

    Invariant: a published vapour pressure whose publication map says the
    producing law was extrapolated is in the run disclosure under that law.
    The family is the evaluator that ran. ``authority_level`` does not select
    Antoine. ``executed_compiled_laws`` names each compiled evaluator this
    dispatch executed; a direct coefficient continuation is Antoine only when
    that map has no entry. The maps are ``PUBLISHED_EXTRAPOLATION_CLASSES``.
    Compiled laws also register inside ``CompiledPressureEvaluator.evaluate``.
    This is the one other call of ``register_executed_law``. A continuation
    already registered by evaluate() for that species is not registered again.
    An Ellingham fit-band continuation is a different law (``species:ellingham``)
    and is registered even when a compiled carrier already disclosed the species.
    """

    from simulator.vapour_rail.instrumentation import public_carrier_notices
    from simulator.vapour_rail.run_disclosure import (
        active_snapshot,
        disclosure_delta,
        register_executed_law,
    )

    delta = disclosure_delta(disclosure_before, active_snapshot())
    registered_law_ids = {
        str(item.get("law_id") or "")
        for item in delta
        if item.get("law_id")
    }
    executions: list[tuple[Any, Any]] = []
    for class_name, diagnostic_key in PUBLISHED_EXTRAPOLATION_CLASSES:
        records = published_extrapolation_maps[diagnostic_key]
        if class_name == "temperature_band":
            executions.extend(
                _temperature_band_executions(
                    vapor_pressures=vapor_pressures,
                    vapor_pressure_provenance=vapor_pressure_provenance,
                    temperature_records=records,
                    registered_law_ids=registered_law_ids,
                    executed_compiled_laws=executed_compiled_laws,
                    public_carrier_notices=public_carrier_notices,
                )
            )
        elif class_name == "ellingham_fit_band":
            executions.extend(
                _ellingham_fit_band_executions(
                    vapor_pressures=vapor_pressures,
                    vapor_pressure_provenance=vapor_pressure_provenance,
                    ellingham_records=records,
                    registered_law_ids=registered_law_ids,
                )
            )
        else:
            raise RuntimeError(
                f"unpublished extrapolation class {class_name}"
            )
    for evaluator, evaluation in executions:
        register_executed_law(evaluator, evaluation)


def _continuation_reasons(notices: Sequence[Mapping[str, Any]]) -> str:
    """Distinct notice reasons, in publication order, as one status."""

    reasons: list[str] = []
    for notice in notices:
        reason = str(notice.get("reason") or "").strip()
        if reason and reason not in reasons:
            reasons.append(reason)
    return "; ".join(reasons) if reasons else "extrapolated"


def _antoine_continuation_execution(
    species: str,
    *,
    notices: Sequence[Mapping[str, Any]],
):
    """One direct Antoine continuation. The expression is log10(P/Pa) = A - B/(T+C)."""

    from types import SimpleNamespace

    banded = [
        notice
        for notice in notices
        if _direct_continuation_band(notice) is not None
    ]
    chosen = banded[0] if banded else notices[0]
    evaluator = SimpleNamespace(
        species_id=str(species),
        evaluator_family="antoine",
        valid_temperature_K=_direct_continuation_band(chosen),
        diagnostic_admission_notice=None,
    )
    evaluation = SimpleNamespace(
        out_of_range=True,
        status=_continuation_reasons(notices),
    )
    return evaluator, evaluation


def _compiled_continuation_execution(
    evaluator: Any,
    *,
    notices: Sequence[Mapping[str, Any]],
):
    """The compiled law that produced the pressure, not an Antoine stand-in.

    ``authority_level == "extrapolated"`` is the disclosure flag. The family
    and certified temperature band come from the evaluator this dispatch
    executed. A source-activity floor on nasa_cea_9 stays ``species:nasa_cea_9``.
    """

    from types import SimpleNamespace

    evaluation = SimpleNamespace(
        out_of_range=True,
        status=_continuation_reasons(notices),
    )
    return evaluator, evaluation


def _continuation_execution(
    species: str,
    notices: Sequence[Mapping[str, Any]],
    executed_compiled_laws: Mapping[str, Any],
):
    """Disclose the law that produced this published pressure.

    Invariant: an extrapolated notice does not select ``antoine``. Antoine
    is only the direct coefficient continuation, and only when this dispatch
    did not execute a compiled evaluator for the species.
    """

    evaluator = executed_compiled_laws.get(str(species))
    if evaluator is not None:
        return _compiled_continuation_execution(evaluator, notices=notices)
    return _antoine_continuation_execution(str(species), notices=notices)


def _temperature_band_executions(
    *,
    vapor_pressures: Mapping[str, float],
    vapor_pressure_provenance: Mapping[str, Mapping[str, Any]],
    temperature_records: Mapping[str, Any],
    registered_law_ids: set[str],
    executed_compiled_laws: Mapping[str, Any],
    public_carrier_notices,
) -> list[tuple[Any, Any]]:
    """Carrier notices, including the temperature map copied onto provenance."""

    from simulator.vapour_rail.run_disclosure import resolve_law_id

    executions: list[tuple[Any, Any]] = []
    covered: set[str] = set()

    def already_registered(species: str) -> bool:
        evaluator = executed_compiled_laws.get(species)
        if evaluator is None:
            law_id = resolve_law_id(species_id=species, family="antoine")
        else:
            law_id = resolve_law_id(evaluator)
        return law_id in registered_law_ids

    for species in vapor_pressures:
        if already_registered(str(species)):
            continue
        provenance = vapor_pressure_provenance.get(species) or {}
        extrapolated = [
            notice
            for items in public_carrier_notices(provenance).values()
            for notice in items
            if notice.get("authority_level") == "extrapolated"
        ]
        if not extrapolated:
            continue
        executions.append(
            _continuation_execution(
                str(species),
                extrapolated,
                executed_compiled_laws,
            )
        )
        covered.add(str(species))
    for species, notice in temperature_records.items():
        if species not in vapor_pressures or already_registered(str(species)):
            continue
        if species in covered or not isinstance(notice, Mapping):
            continue
        executions.append(
            _continuation_execution(
                str(species),
                (notice,),
                executed_compiled_laws,
            )
        )
    return executions


def _ellingham_fit_band_executions(
    *,
    vapor_pressures: Mapping[str, float],
    vapor_pressure_provenance: Mapping[str, Mapping[str, Any]],
    ellingham_records: Mapping[str, Any],
    registered_law_ids: set[str],
) -> list[tuple[Any, Any]]:
    """Published pressures whose Ellingham fit was used outside its band.

    The record's ``authority_status`` is ``extrapolation_limited``. That is
    not a carrier notice, so the temperature reader does not see it. The law
    is ``species:ellingham``, whether the rail is gas fugacity or condensed
    Raoult. A compiled disclosure of the same species is a different law.
    """

    from types import SimpleNamespace
    from simulator.vapour_rail.run_disclosure import resolve_law_id

    executions: list[tuple[Any, Any]] = []
    for species, record in ellingham_records.items():
        if species not in vapor_pressures or not isinstance(record, Mapping):
            continue
        if record.get("authority_status") != "extrapolation_limited":
            continue
        law_id = resolve_law_id(species_id=str(species), family="ellingham")
        if law_id in registered_law_ids:
            continue
        fit = record.get("fit_range_K")
        band = None
        if (
            isinstance(fit, (list, tuple))
            and not isinstance(fit, (str, bytes))
            and len(fit) == 2
        ):
            try:
                band = (float(fit[0]), float(fit[1]))
            except (TypeError, ValueError):
                band = None
        rail = str(
            (vapor_pressure_provenance.get(species) or {}).get("pressure_rail")
            or ""
        ).strip()
        status = "extrapolation_limited"
        if rail:
            status = f"{status}; {rail}"
        evaluator = SimpleNamespace(
            species_id=str(species),
            evaluator_family="ellingham",
            valid_temperature_K=band,
            diagnostic_admission_notice=None,
        )
        evaluation = SimpleNamespace(out_of_range=True, status=status)
        executions.append((evaluator, evaluation))
    return executions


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


class VaporPressureRangeError(VaporPressureComputationError):
    """A requested Antoine pressure lies outside its certified source range."""

    terminal_refusal = True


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
# 2.19e-6 / 1.13e-5 and published-core is 3.5e-9 / 2.4e-8 at 1473 / 1673 K.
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
    "0879f5a8e94dfd844ed5cfcd900677b496a89e717a85f320b3e0b374ebcdc3b0": {
        "pack_alias": "default",
        "model_id": "IMCC-SF04-D066",
        "pack_version": "1.0.6-d066-v4",
        "gamma_ko0_5_by_temperature_K": {
            1473.15: "2.19e-6",
            1673.15: "1.13e-5",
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
BUILTIN_VAPOR_BELOW_400K_LIMIT_K = 400.0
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

    producer = None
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
            identity = (cleaned.bridge.pack_version, cleaned.bridge.pack_digest)
            if producer is None:
                producer = identity
            elif producer != identity:
                continue  # Never interpolate between different melt packs.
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
        "producer": producer,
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
                "standard": "pack_native",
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
        if held:
            base["openimcc_pack_version"], base["openimcc_pack_digest"] = bridge_result["producer"]
        base["held_effective_gamma_by_parent"] = held
        return base

    bridge = cleaned.bridge
    policy_notices: list[dict[str, Any]] = []
    if cleaned.policy.get("notice"):
        policy_notices.append(dict(cleaned.policy["notice"]))
    if cleaned.policy.get("fe2o3_fold"):
        policy_notices.append(dict(cleaned.policy["fe2o3_fold"]))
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
    base["notices"].extend(openimcc_bridge.unavailable_trace_notices(bridge.notices))
    base.update(
        {
            "activities_by_oxide": dict(cleaned.single_cation_activities),
            "openimcc_activity_standard": "pack_native",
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
        if (vapour_selected and openimcc_activity is not None and openimcc_activity > 0
                and oxide not in _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS):
            openimcc_activity = _vapour_value(base, oxide, openimcc_activity)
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
            "openimcc_activity_standard": base.get("vapour_liquid_standard", {}).get(
                oxide, "pack_native"
            ),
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
                "standard": "pack_native",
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


def _vapour_value(authority: dict[str, Any], parent: str, native: float) -> float:
    """Translate a native single-cation activity or gamma at the use temperature."""
    from simulator.melt_backend.liquid_reference import vapour_factor

    factor, standard, notice = vapour_factor(
        parent, authority["temperature_K"], authority["openimcc_pack_version"],
        authority["openimcc_pack_digest"],
    )
    authority.setdefault("vapour_liquid_standard", {})[parent] = standard
    if notice:
        code, message = notice
        authority["notices"].append({
            "code": code, "type": "typed_notice", "authority": "extrapolated",
            "parent": parent, "message": message,
        })
    return native * factor


def _vapour_liquid_authority(authority):
    if not authority:
        return authority
    # Keep the diagnostic activities and certificates native. Interpolate
    # native gammas first, then shift at the target T, once per parent.
    held = authority.get("held_effective_gamma_by_parent")
    if held:
        translated = {}
        for parent, record in held.items():
            gamma = _vapour_value(authority, parent, record["gamma_applied"])
            translated[parent] = {
                **record, "standard": authority["vapour_liquid_standard"][parent],
                "gamma_applied": gamma,
            }
        return {**authority, "held_effective_gamma_by_parent": translated}
    activities = dict(authority["activities_by_oxide"])
    for parent in authority.get("vapour_liquid_standard", {}):
        activities[parent] = authority["seam"][parent]["selected_activity"]
    return {**authority, "activities_by_oxide": activities}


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
        if parent_oxide in authority.get("vapour_liquid_standard", {}):
            provenance["melt_activity_standard"] = authority["vapour_liquid_standard"][parent_oxide]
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


def _ellingham_metal_root(
    species: str, K_decomp: float, a_oxide: float, n_ox: float, n_M: float,
    dissociation_pO2_bar: float,
) -> float | None:
    # Per mol O2, K = root**n_M * (pO2/bar) / a_oxide**n_ox.
    # All terms are dimensionless. For MgO both powers are two, so
    # doubling oxide activity doubles the uncapped metal root.
    numerator = _require_finite_vapor_value(
        K_decomp * (a_oxide ** n_ox) / dissociation_pO2_bar,
        species=species,
        field="metal_activity_numerator",
    )
    if numerator <= 0:
        return None
    return _require_finite_vapor_value(
        numerator ** (1.0 / n_M), species=species, field="metal_activity"
    )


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


def _record_activity_swap_reference(
    activity_swap_map: Any,
    catalog: Any,
    species: str,
) -> tuple[Mapping[str, Any], str, Mapping[str, Any]] | None:
    """Keep the selected raw reaction beside its per-call diagnostic map."""

    if activity_swap_map is None or catalog is None:
        return None
    existing = activity_swap_map._row_references.get(species)
    if existing is not None:
        return existing
    compiled_species = catalog.species.get(species)
    reaction_id = getattr(compiled_species, "source_reaction_id", None)
    if not isinstance(reaction_id, str):
        return None
    catalog_payload = getattr(catalog, "_catalog_payload", None)
    families = (
        catalog_payload.get("families")
        if isinstance(catalog_payload, Mapping)
        else None
    )
    family = (
        families.get(getattr(compiled_species, "family_id", ""))
        if isinstance(families, Mapping)
        else None
    )
    physical = (
        family.get("physical_properties")
        if isinstance(family, Mapping)
        else None
    )
    species_rows = physical.get("species") if isinstance(physical, Mapping) else None
    row = species_rows.get(species) if isinstance(species_rows, Mapping) else None
    if not isinstance(row, Mapping):
        return None
    reactions = row.get("source_reactions")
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
        return None
    pressure_models = row.get("pressure_models")
    selected_model = next(
        (
            model
            for model in pressure_models
            if isinstance(model, Mapping)
            and model.get("source_reaction_id") == reaction_id
        ),
        {},
    ) if isinstance(pressure_models, list) else {}
    source_basis = selected_model.get(
        "source_activity_basis", row.get("source_activity_basis")
    )
    basis = "parent" if source_basis == "parent_oxide" else "single_cation"
    reference = (matches[0], basis, selected_model)
    activity_swap_map._set_row_reference(species, *reference)
    return reference


def _record_builtin_activity_swap_exclusion(
    activity_swap_map: Any,
    parent_oxide: str,
    reference: tuple[Mapping[str, Any], str, Mapping[str, Any]] | None,
) -> None:
    if (
        activity_swap_map is None
        or parent_oxide not in _HIGH_T_ACTIVITY_AUTHORITY_EXCLUSIONS
        or reference is None
    ):
        return
    activity_input = reference[0].get("activity_input")
    component_id = (
        activity_input.get("component_id")
        if isinstance(activity_input, Mapping)
        else None
    )
    if not isinstance(component_id, str):
        return

    from simulator.chemistry.activity_swap import ActivitySwapFlag

    activity_swap_map.policy_exclusions[component_id] = (
        ActivitySwapFlag.SKIPPED_BUILTIN_EXCLUSION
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
        from simulator.chemistry.openvapour import (
            _legacy_reference_pressure_Pa,
            evaluate_gas_row_Pa,
            gas_row_activity_exponent,
            gas_row_range_warning,
            gas_row_valid_range_K,
        )
        from simulator.vapour_rail.channels import (
            REACTION_PLANE_MELT_INTERFACE,
            REACTION_PLANE_TRANSPORT_HEADSPACE,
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

        from simulator.vapour_rail.run_disclosure import active_snapshot

        # Laws evaluate() registers during this dispatch. Direct Antoine
        # continuations are registered against this snapshot at publication.
        disclosure_before = active_snapshot()

        vacuum_floor_bar = resolve_request_vacuum_floor_bar(request)
        transport_pO2_bar = self._resolve_transport_pO2_bar(request)
        controls = request.control_inputs or {}
        activity_swap_map = controls.get("_activity_swap_map")
        if activity_swap_map is not None:
            from simulator.chemistry.activity_swap import ActivitySwapMap

            if not isinstance(activity_swap_map, ActivitySwapMap):
                raise TypeError("_activity_swap_map must be an ActivitySwapMap")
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
        melt_dissociation_pO2_bar = transport_pO2_bar
        melt_dissociation_pO2_clamped = False
        if intrinsic_fO2_log is not None:
            melt_dissociation_pO2_bar, melt_dissociation_pO2_clamped = (
                physical_melt_dissociation_pO2_bar(float(intrinsic_fO2_log))
            )
        oxygen_channels_bar = {
            "intrinsic_melt": melt_dissociation_pO2_bar,
            "transport_headspace": transport_pO2_bar,
            "pO2": transport_pO2_bar,
        }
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
            _vapour_liquid_authority(high_t_activity_authority)
            if openimcc_binding_selected_by_inputs(
                temperature_K=T_K, controls=controls, quantity_class="vapour",
            ) else None
        )
        if activity_swap_map is not None:
            # The bridge may have a melt pack before vapour switches off constant gamma.
            activity_swap_map._openimcc_pack_digest = (
                (high_t_activity_authority or {}).get("openimcc_pack_digest")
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

        vapor_pressures: dict[str, float] = {}
        vapor_pressure_sources: dict[str, str] = {}
        vapor_pressure_provenance: dict[str, dict[str, Any]] = {}
        below_reporting_threshold_omissions: dict[str, dict[str, Any]] = {}
        activities: dict[str, float] = {}
        metal_extrapolations: dict[str, dict[str, object]] = {}
        oxide_vapor_extrapolations: dict[str, dict[str, object]] = {}
        ellingham_extrapolations: dict[str, dict[str, object]] = {}
        vapor_pressure_authority_limits: dict[str, dict[str, Any]] = {}
        transport_o2 = o2_potential_from_pO2_bar(
            pO2_bar=transport_pO2_bar,
            temperature_K=T_K,
            reaction_plane=REACTION_PLANE_TRANSPORT_HEADSPACE,
        )
        from simulator.vapour_rail.instrumentation import public_carrier_notices

        transport_notices = public_carrier_notices(
            transport_o2.observation_or_setpoint_receipt
        )
        # The warning text quotes the oxygen-band notice. The collector
        # already holds every *_notice on the receipt; this selects the
        # legacy warning body and does not publish the carrier.
        transport_items = transport_notices.get("extrapolation_notice") or ()
        if transport_items:
            transport_notice = transport_items[0]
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
                f"fO2_log={float(intrinsic_fO2_log):.6g} "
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
            antoine: Mapping[str, Any] | None = None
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
                        _read_antoine_coefficients(antoine)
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
                                gas_row_range_warning(
                                    species, "metal Antoine fit",
                                    valid_low, valid_high, T_K,
                                )
                            )
                    if compiled_reference_Pa is not None:
                        P_reference_Pa = compiled_reference_Pa
                    else:
                        P_reference_Pa = None
                else:
                    P_reference_Pa = float(
                        reconstructed_vapor_limit["pressure_Pa"]
                    )
                if P_reference_Pa is None:
                    # The base shared setup resolves the condensed metal
                    # reference before any branch-specific activity skip.
                    P_reference_Pa = _legacy_reference_pressure_Pa(
                        sp_data,
                        T_K,
                        reference_pressure_Pa=None,
                        reference_antoine=antoine,
                        reference_pressure_policy="finite_float",
                        species=species,
                        reference_pressure_field="P_reference_Pa",
                    )

            if _fit_target(sp_data) == FIT_TARGET_STANDARD_REACTION:
                assert P_reference_Pa is not None or antoine is not None
                if P_reference_Pa is None:
                    P_reference_Pa = _legacy_reference_pressure_Pa(
                        sp_data,
                        T_K,
                        reference_pressure_Pa=None,
                        reference_antoine=antoine,
                        reference_pressure_policy="finite_float",
                        species=species,
                        reference_pressure_field="P_reference_Pa",
                    )
                retain_analytical_channel = bool(
                    sp_data.get("retain_analytical_pressure_channel", False)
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
                activities[species] = oxide_activity.activity

                # provenance: liquid_oxide_standard_reaction
                # K: Lamoreaux & Hildenbrand 1984 Tables 2/4 liquid KO0.5.
                # Al/Ti/Cr/Mn: TE liquid oxide mu0 + JANAF metal(g) (2026-07-20
                # pairing fix). Solid-oxide Ellingham is not used here.
                if activity_swap_map is not None:
                    activity_swap_reference = _record_activity_swap_reference(
                        activity_swap_map, self._vapour_rail_catalog, species
                    )
                    if vapour_activity_authority is not None:
                        _record_builtin_activity_swap_exclusion(
                            activity_swap_map,
                            parent_oxide,
                            activity_swap_reference,
                        )
                gas_evaluation = evaluate_gas_row_Pa(
                    sp_data,
                    T_K,
                    activity_callback=lambda: oxide_activity.activity,
                    oxygen_channels_bar=oxygen_channels_bar,
                    reference_pressure_kind="antoine",
                    reference_pressure_Pa=P_reference_Pa,
                    oxygen_channel="intrinsic_melt",
                    reference_antoine=antoine,
                    reference_pressure_field="P_reference_Pa",
                    species=species,
                    nonfinite_field="P_eq_standard_reaction",
                    activity_map=activity_swap_map,
                )
                P_reference_Pa = gas_evaluation.reference_pressure_Pa
                activity_exponent = gas_evaluation.activity_exponent
                pO2_exponent = gas_evaluation.pO2_exponent
                P_eq_raw = gas_evaluation.pressure_Pa
                activity_factor = gas_evaluation.activity_factor
                pO2_scaled = gas_evaluation.pO2_scaled
                P_eq_Pa = P_eq_raw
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
                        "pO2_bar": melt_dissociation_pO2_bar,
                        "activity_factor": activity_factor,
                        "oxide_activity_exponent": activity_exponent,
                        "pO2_exponent": pO2_exponent,
                        "source_label": source_label,
                    }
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
                    _read_antoine_coefficients(antoine_liq)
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
                valid_liq = gas_row_valid_range_K(liquid_rxn, None)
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
                            gas_row_range_warning(
                                species, "liquid-oxide standard reaction",
                                vlo, vhi, T_K,
                            )
                        )
                P_reference_Pa = None
                # The base resolved this Antoine reference before checking the
                # activity cutoff; retain its typed overflow and field order.
                P_reference_Pa = _legacy_reference_pressure_Pa(
                    liquid_rxn,
                    T_K,
                    reference_pressure_Pa=P_reference_Pa,
                    reference_antoine=antoine_liq,
                    reference_pressure_policy="finite_float",
                    species=species,
                    reference_pressure_field=(
                        "P_reference_liquid_oxide_standard_reaction_Pa"
                    ),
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
                activities[species] = oxide_activity.activity
                if activity_swap_map is not None:
                    _record_activity_swap_reference(
                        activity_swap_map, self._vapour_rail_catalog, species
                    )
                gas_evaluation = evaluate_gas_row_Pa(
                    liquid_rxn,
                    T_K,
                    activity_callback=lambda: oxide_activity.activity,
                    oxygen_channels_bar=oxygen_channels_bar,
                    reference_pressure_kind="antoine",
                    reference_pressure_Pa=P_reference_Pa,
                    oxygen_channel="intrinsic_melt",
                    reference_antoine=antoine_liq,
                    reference_pressure_field=(
                        "P_reference_liquid_oxide_standard_reaction_Pa"
                    ),
                    species=species,
                    nonfinite_field="P_eq_liquid_oxide_standard_reaction",
                    activity_map=activity_swap_map,
                )
                P_reference_Pa = gas_evaluation.reference_pressure_Pa
                activity_exponent = gas_evaluation.activity_exponent
                pO2_exponent = gas_evaluation.pO2_exponent
                P_eq_raw = gas_evaluation.pressure_Pa
                activity_factor = gas_evaluation.activity_factor
                pO2_scaled = gas_evaluation.pO2_scaled
                P_eq_Pa = P_eq_raw
                if _publishes_vapor_pressure(
                    P_eq_Pa,
                    retain_subthreshold=retain_high_t_openimcc_carriers,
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
                        "pO2_bar": melt_dissociation_pO2_bar,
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
                    _read_antoine_coefficients(antoine_gas)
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
                    valid_gas = gas_row_valid_range_K(gas_rail_rxn, None)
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
                                gas_row_range_warning(
                                    species, "gas-rail liquid-oxide standard reaction",
                                    vlo, vhi, T_K,
                                )
                            )
                            metal_extrapolations[species]["rail"] = (
                                "gas_rail_standard_reaction"
                            )
                    P_reference_Pa = None
                else:
                    P_reference_Pa = float(
                        reconstructed_vapor_limit["pressure_Pa"]
                    )
                if P_reference_Pa is None:
                    # The base gas rail resolved P_ref before its activity skip.
                    P_reference_Pa = _legacy_reference_pressure_Pa(
                        gas_rail_rxn,
                        T_K,
                        reference_pressure_Pa=None,
                        reference_antoine=antoine_gas,
                        reference_pressure_policy="finite_float",
                        species=species,
                        reference_pressure_field=(
                            "P_reference_gas_rail_standard_reaction_Pa"
                        ),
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
                activities[species] = oxide_activity.activity
                if activity_swap_map is not None:
                    _record_activity_swap_reference(
                        activity_swap_map, self._vapour_rail_catalog, species
                    )
                gas_evaluation = evaluate_gas_row_Pa(
                    gas_rail_rxn,
                    T_K,
                    activity_callback=lambda: oxide_activity.activity,
                    oxygen_channels_bar=oxygen_channels_bar,
                    reference_pressure_kind="antoine",
                    reference_pressure_Pa=P_reference_Pa,
                    oxygen_channel="intrinsic_melt",
                    reference_antoine=antoine_gas,
                    reference_pressure_field=(
                        "P_reference_gas_rail_standard_reaction_Pa"
                    ),
                    species=species,
                    nonfinite_field="P_eq_gas_rail_standard_reaction",
                    activity_map=activity_swap_map,
                )
                P_reference_Pa = gas_evaluation.reference_pressure_Pa
                activity_exponent = gas_evaluation.activity_exponent
                pO2_exponent = gas_evaluation.pO2_exponent
                P_eq_raw = gas_evaluation.pressure_Pa
                activity_factor = gas_evaluation.activity_factor
                pO2_scaled = gas_evaluation.pO2_scaled
                P_eq_Pa = P_eq_raw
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
                        **(
                            {"P_reference_Antoine_Pa": P_reference_Pa}
                            if gas_evaluation.reference_pressure_kind == "antoine"
                            else {}
                        ),
                        "P_eq_Pa": P_eq_Pa,
                        "pO2_bar": melt_dissociation_pO2_bar,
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
            fit_notice = None
            if ellingham_extrapolation is not None:
                ellingham_extrapolations[species] = ellingham_extrapolation
                if ellingham_extrapolation["authority_status"] == "extrapolation_limited":
                    fit_notice = ellingham_extrapolation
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
            dissociation_pO2_bar = (
                transport_pO2_bar
                if parent_oxide == 'FeO'
                else melt_dissociation_pO2_bar
            )
            if parent_oxide != 'FeO':
                # t-571: the Ellingham O2 denominator is sourced from the
                # owner-gated O2 channel potential (melt_interface plane).
                # The potential retains the actual oxygen, including a domain
                # notice beyond the evaluator band. FeO retains its transport
                # denominator (Kress91 activity already carries melt redox).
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
            # FeO already carries melt redox through its Kress91 activity and
            # intentionally retains the legacy transport denominator here.
            metal_activity_root = _ellingham_metal_root(
                species, K_decomp, a_oxide, n_ox, n_M, dissociation_pO2_bar
            )
            if metal_activity_root is None:
                continue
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
                assert P_reference_Pa is not None or antoine is not None
                pressure_reference_Pa = P_reference_Pa
                pressure_rail = "condensed_raoult_psat"
            gas_evaluation = evaluate_gas_row_Pa(
                sp_data,
                T_K,
                activity_callback=lambda: activity_factor,
                oxygen_channels_bar=oxygen_channels_bar,
                reference_pressure_Pa=pressure_reference_Pa,
                reference_antoine=antoine,
                reference_pressure_kind=(
                    "standard_pressure"
                    if metal_phase_kind == ELLINGHAM_METAL_PHASE_GAS
                    else "antoine"
                ),
                reference_pressure_field="P_reference_Pa",
                activity_exponent=1.0,
                pO2_exponent=0.0,
                species=species,
                nonfinite_field="P_eq_Pa",
            )
            if (
                P_reference_Pa is None
                and gas_evaluation.reference_pressure_kind == "antoine"
            ):
                P_reference_Pa = gas_evaluation.reference_pressure_Pa
            P_eq_Pa = gas_evaluation.pressure_Pa
            if activity_swap_map is not None:
                activity_swap_reference = _record_activity_swap_reference(
                    activity_swap_map, self._vapour_rail_catalog, species
                )
                from simulator.chemistry.activity_swap import (
                    ActivitySwapFlag,
                    evaluate_alternate,
                    record_activity_swap,
                    resolve_activity_swap,
                )

                source_activity = activities[species]
                # Premise: the Ellingham rail consumes a(oxide) before K and
                # fO2. Algebra: P is proportional to a^(n_ox/n_M) and
                # pO2^(-1/n_M). Units: activities and fugacity ratios are
                # dimensionless. Sanity: MgO has n_ox=n_M=2, so its input is
                # unchanged and the actual oxygen exponent is -1/2.
                activity_swap_resolution = resolve_activity_swap(
                    sp_data,
                    species=species,
                    built_in_activity=source_activity,
                    activity_map=activity_swap_map,
                    temperature_K=T_K,
                    oxygen_channel=(
                        "transport_headspace"
                        if parent_oxide == "FeO"
                        else "intrinsic_melt"
                    ),
                    pO2_exponent=-1.0 / n_M,
                    activity_exponent=n_ox / n_M,
                )

                # The catalog's gas reaction describes a fugacity ratio
                # times standard pressure. No declaration covers a capped
                # condensed activity times Antoine saturation.
                reaction, basis, model = activity_swap_reference or ({}, None, {})
                components = {parent_oxide, single_cation_component_formula(parent_oxide)}
                executed_rail_matches = (
                    metal_phase_kind == ELLINGHAM_METAL_PHASE_GAS
                    and gas_evaluation.reference_pressure_kind == "standard_pressure"
                    and gas_evaluation.reference_pressure_Pa == ELLINGHAM_STANDARD_PRESSURE_PA
                    and oxide_activity is not None
                    and _fit_target(model) == FIT_TARGET_STANDARD_REACTION
                    and activity_swap_resolution.reaction_id is not None
                    and activity_swap_resolution.reaction_id == reaction.get("id")
                    and reaction.get("id") == model.get("source_reaction_id")
                    and reaction.get("activity_input", {}).get("component_id") in components
                    and any(
                        item.get("formula") in components
                        for item in reaction.get("reactants", ())
                    )
                    and any(
                        item.get("formula") == species
                        for item in reaction.get("products", ())
                    )
                )
                if not executed_rail_matches:
                    activity_swap_resolution = replace(
                        activity_swap_resolution,
                        activity=source_activity,
                        reaction_id=None,
                        disposition=ActivitySwapFlag.SKIPPED_EXECUTED_RAIL_UNSUPPORTED,
                        detail=f"no matching Ellingham reaction for {metal_phase_kind} {pressure_rail}",
                    )

                def evaluate_oxide(activity: float):
                    # The rail takes parent activity to n_ox/n_M. Invert
                    # that power for single-cation inputs (dimensionless,
                    # and the identity for MgO where n_M = n_ox = 2).
                    oxide_input = (
                        activity if basis == "parent" else activity ** (n_M / n_ox)
                    )
                    root = _ellingham_metal_root(
                        species, K_decomp, oxide_input, n_ox, n_M, dissociation_pO2_bar
                    )
                    if root is None:
                        raise ValueError("non-positive Ellingham numerator")
                    return evaluate_gas_row_Pa(
                        sp_data, T_K,
                        activity_callback=lambda: root,
                        oxygen_channels_bar=oxygen_channels_bar,
                        reference_pressure_Pa=pressure_reference_Pa,
                        reference_pressure_kind=gas_evaluation.reference_pressure_kind,
                        activity_exponent=1.0,
                        pO2_exponent=0.0,
                        species=species,
                    )

                activity_swap_resolution, alternate = evaluate_alternate(
                    activity_swap_resolution, evaluate_oxide
                )
                notice = fit_notice or metal_extrapolations.get(species)
                record_activity_swap(
                    activity_swap_map,
                    activity_swap_resolution,
                    species=species,
                    temperature_K=T_K,
                    oxygen_channels_bar=oxygen_channels_bar,
                    baseline_pressure_Pa=P_eq_Pa,
                    swap_pressure_Pa=alternate.pressure_Pa if alternate is not None else None,
                    row_disposition="out_of_range" if notice is not None else "in_range",
                    exposure={"extrapolation_notice": notice},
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
                # Per mole O2, K = (p_M)^n_M pO2 / a^n_ox, so p_M goes with
                # pO2^(-1/n_M): -1/2 for FeO -> Fe, -1/4 for Na2O -> Na.
                try:
                    order = -1.0 / float(ellingham_stoichiometry(species)[0])
                except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
                    raise VaporPressureComputationError(
                        f"missing oxygen order for {species}"
                    ) from exc
                provenance: dict[str, Any] = {
                    "pO2_exponent": order,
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
        # Compiled evaluators this dispatch actually executed. The registrar
        # reads this map so an extrapolated notice keeps that law. Antoine is
        # not inferred from authority_level. The map is not published.
        executed_compiled_laws: dict[str, Any] = {}
        from simulator.vapour_rail.catalog import CatalogCompileError
        from simulator.vapour_rail.instrumentation import (
            apply_public_carrier_notices,
            explicit_singular_notice,
            merge_public_notice,
        )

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
            compiled_evaluator = None
            compiled_species = None
            if (
                (coefficient_refusal is not None
                 or (coefficients is not None and coefficients[0] <= 0.0))
                and self._vapour_rail_catalog is not None
            ):
                try:
                    compiled_species = self._vapour_rail_catalog.species[name]
                    # b-189-exempt: applicability gated at loop top
                    compiled_evaluator = self._vapour_rail_catalog.evaluator_for(
                        name
                    )
                except (KeyError, ValueError):
                    pass
            activity_swap_reference = (
                _record_activity_swap_reference(
                    activity_swap_map, self._vapour_rail_catalog, name
                )
                if activity_swap_map is not None
                else None
            )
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
            coefficient_block = (
                "compiled_reference_pressure_model"
                if compiled_evaluator is not None
                else COEFF_BLOCK_ANTOINE
            )

            parent_oxide = data.get('parent_oxide', '')
            activity_factor = 1.0
            activity_exponent = gas_row_activity_exponent(
                data, 0.0, policy="oxide_vapor"
            )
            source_activity_for_pressure = 1.0
            P_reference_Pa: float | None = None
            oxide_activity = None
            if parent_oxide:
                retain_analytical_channel = compiled_evaluator is not None or bool(
                    data.get("retain_analytical_pressure_channel", False)
                )
                activity_exponent = gas_row_activity_exponent(
                    data, policy="oxide_vapor"
                )
                oxide_activity = _high_t_activity_for_parent(
                    parent_oxide,
                    melt_account_mol,
                    temperature_K=T_K,
                    authority=vapour_activity_authority,
                )
                if oxide_activity is None:
                    continue
                # Same source activity the oxide-activity bridge passes.
                # Parent-oxide rows use a_single**cations. Every other row
                # passes the single-cation activity and the compiled
                # evaluator applies its exponent once.
                reported_activity = vapour_compiled_source_activity(
                    oxide_activity, data
                )
                a_ox = vapour_legacy_oxide_activity(
                    oxide_activity, data, activity_exponent
                )
                if oxide_activity.activity <= 0.0 or (
                    not retain_analytical_channel
                    and oxide_activity.activity <= 1e-10
                ):
                    continue
                if oxide_activity.warning:
                    warnings.append(oxide_activity.warning)
                activities[name] = reported_activity
                if (
                    activity_swap_map is not None
                    and vapour_activity_authority is not None
                ):
                    _record_builtin_activity_swap_exclusion(
                        activity_swap_map,
                        parent_oxide,
                        activity_swap_reference,
                    )
                if compiled_evaluator is not None:
                    # The compiled source reaction owns its declared activity
                    # power.  Premise: for q A_cond -> nu V + ..., mass action
                    # gives p_V proportional to a_A^(q/nu).  The melt provider
                    # reports the declared source basis, so pass that activity
                    # itself and let the evaluator apply q/nu once.
                    # Unit check: activity and its power are dimensionless.
                    # Sanity: q/nu=1 matches legacy rows; Al2O's q/nu=2 must
                    # quarter pressure when activity halves.  Calling
                    # equivalent_parent_activity(2) here would take sqrt(a)
                    # and silently flatten that physical square to a.
                    source_activity_for_pressure = max(
                        reported_activity,
                        COMPILED_SOURCE_ACTIVITY_FLOOR,
                    )
                else:
                    source_activity_for_pressure = a_ox

            valid_range = gas_row_valid_range_K(
                data, None, default_range_K=(0.0, 9999.0)
            )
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
                evaluator_pO2_bar = transport_pO2_bar
                if compiled_evaluator.oxygen_fugacity_channel == "intrinsic_melt":
                    evaluator_pO2_bar = melt_dissociation_pO2_bar
                P_reference_Pa = reference_evaluation.pressure_pa
                pO2_exponent = compiled_evaluator.pO2_exponent
                evaluation = evaluate_gas_row_Pa(
                    compiled_evaluator,
                    T_K,
                    activity_callback=lambda: source_activity_for_pressure,
                    oxygen_channels_bar=oxygen_channels_bar,
                    reference_pressure_kind="compiled_catalog",
                    activity_factor_activity=(
                        reported_activity if parent_oxide else 1.0
                    ),
                    species=name,
                    nonfinite_field="P_eq_Pa",
                    activity_map=activity_swap_map,
                )
                P_eq_Pa = evaluation.pressure_Pa
                activity_factor = evaluation.activity_factor
                pO2_scaled = evaluation.pO2_scaled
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
                    oxide_vapor_extrapolations[name]["status"] = evaluation.status
                    oxide_vapor_extrapolations[name]["acquisition_flag"] = (
                        evaluation.acquisition_flag
                    )
                    if evaluation.status is not None:
                        warnings.append(str(evaluation.status))
                    # Premise: the compiled evaluator's consequence-aware
                    # continuation is its best available point estimate; refusing
                    # to publish it would assert zero carrier outside the source
                    # window and create a discontinuity at every grid floor.
                    # Algebra: P_eq = 10**log10(P_cont),
                    # with activity and fO2 powers already applied exactly once
                    # by evaluate(). Units: P_eq remains Pa. Sanity: only the two
                    # status and acquisition metadata change at the boundary;
                    # the pressure remains continuous for every status-bearing
                    # compiled carrier.
            else:
                assert coefficients is not None

            # The row evaluator chooses the SiO legacy continuation when this
            # row has no declared O2 exponent; the body floor is its fallback.
            if compiled_evaluator is None:
                evaluation = evaluate_gas_row_Pa(
                    data,
                    T_K,
                    activity_callback=lambda: source_activity_for_pressure,
                    oxygen_channels_bar=oxygen_channels_bar,
                    reference_pressure_kind="antoine",
                    reference_pressure_Pa=P_reference_Pa,
                    reference_antoine=antoine,
                    reference_pressure_field="P_reference_Antoine_Pa",
                    activity_exponent=activity_exponent,
                    oxygen_channel="transport_headspace",
                    sio_reference_fallback_bar=vacuum_floor_bar,
                    sio_reference_floor_bar=1e-30,
                    species=name,
                    nonfinite_field="P_eq_Pa",
                    activity_nonfinite_field="P_eq_activity",
                    oxygen_nonfinite_field="P_eq_pO2",
                    sio_nonfinite_field="P_eq_mass_action",
                    activity_map=activity_swap_map,
                )
                pO2_exponent = -0.5
                P_eq_Pa = evaluation.pressure_Pa
                activity_factor = evaluation.activity_factor
                pO2_scaled = evaluation.pO2_scaled
                P_reference_Pa = evaluation.reference_pressure_Pa

            retain_analytical_channel = compiled_evaluator is not None or bool(
                data.get("retain_analytical_pressure_channel", False)
            )
            if _publishes_vapor_pressure(
                P_eq_Pa,
                retain_subthreshold=(
                    retain_analytical_channel
                    or retain_high_t_openimcc_carriers
                ),
            ):
                vapor_pressures[name] = P_eq_Pa
                if compiled_evaluator is not None:
                    executed_compiled_laws[str(name)] = compiled_evaluator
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
                    "pO2_exponent": pO2_exponent,
                    "pressure_kind": _runtime_pressure_kind(
                        data,
                        coefficient_block,
                        effective_scaled=(
                            activity_factor != 1.0 or pO2_scaled
                        ),
                    ),
                    "P_reference_Antoine_Pa": P_reference_Pa,
                    "P_eq_Pa": P_eq_Pa,
                    "pO2_bar": (
                        evaluator_pO2_bar
                        if (
                            compiled_evaluator is not None
                            and parent_oxide == "P2O5"
                        )
                        else transport_pO2_bar
                    ),
                    "activity_factor": activity_factor,
                    "source_label": source_label,
                }
                provenance = vapor_pressure_provenance[name]
                receipt = (
                    transport_o2.observation_or_setpoint_receipt
                    if (
                        compiled_evaluator is None
                        or compiled_evaluator.oxygen_fugacity_channel
                        != "intrinsic_melt"
                    )
                    else None
                )
                primary_notice = None
                if compiled_evaluator is not None:
                    evaluation_notice = explicit_singular_notice(
                        evaluation.compiled_evaluation, "extrapolation_notice"
                    )
                    primary_notice = primary_notice or evaluation_notice
                    apply_public_carrier_notices(provenance, evaluation.compiled_evaluation)
                receipt_notice = (
                    explicit_singular_notice(receipt, "extrapolation_notice")
                    if pO2_scaled
                    else None
                )
                primary_notice = primary_notice or receipt_notice
                if pO2_scaled:
                    apply_public_carrier_notices(provenance, receipt)
                if source_activity_floor_notice is not None:
                    provenance["source_activity_floor_notice"] = dict(
                        source_activity_floor_notice
                    )
                    merge_public_notice(
                        provenance,
                        "extrapolation_notice",
                        source_activity_floor_notice,
                    )
                    primary_notice = primary_notice or dict(
                        source_activity_floor_notice
                    )
                if primary_notice is None:
                    provenance.pop("extrapolation_notice", None)
                else:
                    merge_public_notice(
                        provenance,
                        "extrapolation_notice",
                        primary_notice,
                    )
                    provenance["extrapolation_notice"] = dict(primary_notice)
                if compiled_evaluator is not None:
                    vapor_pressure_provenance[name][
                        "P_reference_model_Pa"
                    ] = P_reference_Pa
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
                    merge_public_notice(
                        provenance,
                        "extrapolation_notice",
                        notice,
                    )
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
        if activity_swap_map is not None:
            diagnostic_payload = activity_swap_map.diagnostic_payload()
            if isinstance(diagnostic_payload, Mapping):
                diagnostic["activity_swap"] = dict(diagnostic_payload)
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
                        "standard": "pack_native" if from_openimcc else "legacy",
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

        _register_direct_flagged_continuations(
            vapor_pressures=vapor_pressures,
            vapor_pressure_provenance=vapor_pressure_provenance,
            disclosure_before=disclosure_before,
            published_extrapolation_maps={
                key: diagnostic[key]
                for _class_name, key in PUBLISHED_EXTRAPOLATION_CLASSES
            },
            executed_compiled_laws=executed_compiled_laws,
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
