"""
Overhead Gas Model
===================

★ TIER 2: SCIENTIST-READABLE ★

Models the gas composition and pressure above the melt,
and the hot-duct transport implied by caller-supplied melt
pressure and evaporation flux.

This module does not derive pO₂ from turbine speed or route gas
through a condensation train. The caller supplies the melt pO₂
state and the post-routing evaporation flux. For the equilibrium:

    SiO₂(melt) → SiO(g) + ½O₂(g)

the equilibrium solver outside this module applies the pO₂
dependence; this module transports the resulting flux.

Pipe transport (isothermal compressible Poiseuille flow at mbar pressures):
    ṁ = π × d⁴ × M × (P₁² - P₂²) / (256 × η × L × R × T) [PIPE-1]

where:
    d = pipe inner diameter (m)
    M = mole-weighted gas molar mass (kg/mol)
    P₁, P₂ = upstream and downstream pressures (Pa)
    η = gas dynamic viscosity (Pa·s)
    L = pipe length (m)
    R = ideal-gas constant (Pa·m³/(mol·K))
    T = gas temperature (K)

Premise: steady isothermal ideal-gas flow conserves molar flow while
volumetric flow varies as 1/P. Integrating circular Poiseuille flow
therefore replaces the incompressible pressure difference with
(P₁²-P₂²)/2, giving the denominator 256. Unit check:
[m⁴·Pa²·kg/mol]/[(Pa·s)·m·(Pa·m³/(mol·K))·K] = kg/s.
Sanity check: d=0.12 m, L=1 m, T=1773.15 K, pure SiO, P₁=1000 Pa,
and P₂=0 gives 0.121878 kg/s; P₁=P₂ gives zero flow.

Feedback quantities exposed:
    [LOOP-1]  Backpressure: overhead partial pressures feed back as
              P_ambient in the HK equation (handled in core.py)
    [LOOP-3]  Transport saturation: evap rate / pipe conductance
              feeds back to throttle ΔT/dt (handled in core.py)

Turbine reporting fields are reset here for downstream accounting code to
populate; turbine speed/capacity is not an input to this model.
"""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from simulator.environment import (
    controlled_background_partial_pressure,
    cover_gas_partial_pressures,
)
from simulator.state import (
    GAS_CONSTANT,  # R: J/(mol·K)
    MOLAR_MASS,  # g/mol
    CampaignPhase,
    CondensationTrain,
    EvaporationFlux,
    MeltState,
    OverheadGas,
)
# Single-source the pipe-temperature default from condensation (canonical
# pipe-defaults home; cycle-safe — condensation doesn't import overhead) [BUG-052].
from simulator.condensation import DEFAULT_PIPE_TEMPERATURE_C  # °C — default pipe/liner temperature
from engines.builtin.overhead_bleed import (
    TERMINAL_OFFGAS_ACCOUNT,
    EffectiveTransportCapacity,
    controlled_flow_capacity,
)
from simulator.physical_constants import (
    CELSIUS_TO_KELVIN_OFFSET,  # K — Celsius-to-Kelvin offset
    PA_PER_BAR,
)
from simulator.scalar_boundary import is_declared_real_scalar

O2_KG_PER_MOL = MOLAR_MASS['O2'] / 1000.0  # kg/mol — O2 molar mass; g/mol -> kg/mol

# Current PN2 recipes declare cover pressure and carrier identity, but no
# sweep throughput. 0.01 mol/s is an uncertified operator default (d-460):
# no measurement or fit owns it. At 10 mbar it removes about three quarters
# of the film-limited SiO rate (C = B/P against the series K). Every carrier
# record that uses it carries the typed sweep_throughput_defaulted flag.
# b-1338 fold24 declared moved value: the bulk SiO drop against open
# Hertz-Knudsen is this finite sweep, the train the mandate assigns to
# SiO. Green's near-open film law is the less faithful model. Do not
# retune B. The uncertified part is this default. The flag sits on the
# same diagnostic flags list as defaulted_duct_geometry.
DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S = 0.01

# Each nested surface-balance bisection stops when the bracket is this
# fraction of its initial width. The iteration cap is
# ceil(log2(width/tol))+2 with tol = this fraction times the width.
SURFACE_BALANCE_RELATIVE_WIDTH_TOLERANCE = 1.0e-12

# The K(P_cover)/C(P_cover) crossover can sit below the root when escape
# conductance is non-monotone across a regime boundary, or when K at the
# solved total exceeds K(cover). 2**20 (~1.05e6) is the ratio from the
# smallest same-sign studio bracket (~3e-4 Pa) through 1 bar (1e5 Pa),
# and from a 0.1 Pa crossover up to ~1e5 Pa. It bounds that miss. It is
# not a fitted gain.
SURFACE_BALANCE_EXPANSION_SAFETY_FACTOR = 1048576.0

# The mass-action ratio is undefined at 0 Pa, so the equilibrium helper
# returns the batch pressure there. A positive trial is required before
# a negative exponent is the power law. 1e-18 Pa is below every physical
# partial this balance publishes and does not clamp P_eq.
SURFACE_BALANCE_POSITIVE_TRIAL_FLOOR_Pa = 1.0e-18

# Line-of-sight crown (d-046): coproduct O2 is vented, not captured.
# The duct drop is p_sink + q/C and refuses a non-finite conductance, so
# the vent is a large finite C, not infinity. 1e3 mol/s is far above any
# melt this model sizes. At 1e15 mol/(s·Pa) that source drops by 1e-12 Pa,
# negligible beside a 20 Pa cover and float-safe. Not a fitted gain.
CROWN_O2_VENT_CONDUCTANCE_MOL_S_PA = 1.0e15
# Reasons the wall law and the crown pole already write on an
# extrapolation row. The crown copies these onto its flags list so the
# degraded-path ledger can count them. An unregistered catalog status
# stays on the extrapolation record and is not promoted to a ledger key.
CROWN_REGISTERED_SINK_EXTRAPOLATION_REASONS = (
    "wall_condensation_thermo_extrapolated",
    "antoine_pole_clausius_extension",
    "wall_saturation_pressure_out_of_validated_range",
    "wall_pO2_unknown_pO2_free_route_used",
)
# View factor ~1 and a non-reemitting condenser. Both are uncertified
# defaults (d-460) and are always flagged crown_geometry_defaulted.
CROWN_ALPHA = 1.0
# No train stage has a cold-end Psat below the melt partial. The
# carrier then has the same vacuum sink the no-stage path already
# uses. The hour flag names this token so the chosen stage is not
# a blank string.
PUMPED_EXHAUST_STAGE_KEY = "pumped_exhaust"
# Sink 0 is the pumped-exhaust bound. Series
# q = K C (P_eq - p_sink) / (K + C) is largest there, so this
# species' evaporation is overstated. The hour row says so.
SINK_WALL_PO2_UNAVAILABLE_DETAIL = (
    "p_sink 0 is the pumped-exhaust bound and overstates this "
    "species' evaporation"
)
# data/flowsheet.yaml mg_crown says "~550 K condenser". That prose is
# not a certified setpoint. Used when the sentence cannot be read, and
# still flagged when it can.
STATED_CROWN_TEMPERATURE_K = 550.0
_MG_CROWN_TEMPERATURE_CACHE: tuple[float, str] | None = None

# 0.5.4 W7 (CW5 historical-audit closure, 2026-05-28): default
# mean molar mass for the pipe-conductance ideal-gas density when
# the live species mixture is unavailable (e.g., zero-flux warmup
# tick or a legacy test calling ``_pipe_conductance`` directly).
# 0.040 kg/mol matches the historical hardcoded value ("mix of SiO,
# Fe, Na vapors ~40 g/mol"), preserved as the fallback so the
# fail-closed path keeps the pre-W7 behaviour bit-identical. Real
# recipe runs span M_avg ≈ 0.023-0.046 kg/mol (alkali sweep early
# → SiO mid → O2 late) — that's a factor-of-2 in conductance, so
# the live mixture is the canonical source going forward.
DEFAULT_PIPE_M_AVG_KG_MOL = 0.040  # kg/mol — fallback mole-weighted pipe gas molar mass
# DERIVATION: premise — steady isothermal ideal-gas flow keeps molar flow
# constant while local volumetric flow varies as 1/P. Integrating circular
# Poiseuille along the pipe gives pV throughput
# π*d^4*(P1^2-P2^2)/(256*eta*L): the incompressible 128 denominator gains
# the factor 2 from P1^2-P2^2 = 2*p_mean*(P1-P2). Dividing by R*T and
# multiplying by molar mass M gives kg/s; units are
# [m^4*Pa^2*kg/mol]/[(Pa*s)*m*(Pa*m^3/(mol*K))*K] = kg/s. Worked check:
# d=0.08 m, L=2 m, T=1473.15 K, M(SiO)=0.0440845 kg/mol and m_dot=0.003
# kg/s require P1=426.45 Pa against vacuum; the forward law returns
# 0.003000 kg/s. Both capacity and pressure inversion use this one factor.
COMPRESSIBLE_POISEUILLE_DENOMINATOR = 256.0  # dimensionless — integrated mean-pressure factor


def gas_dynamic_viscosity_Pa_s(T_K: float) -> float:
    """Return the provisional N₂-like dynamic viscosity at temperature T_K."""
    return 1.8e-5 * (T_K / 300.0) ** 0.7


def compressible_poiseuille_mass_flow(
    d: float,
    L: float,
    M_avg: float,
    eta: float,
    T_K: float,
    p_upstream_Pa: float,
    p_downstream_Pa: float,
) -> float:
    """Return compressible Poiseuille mass flow in kg/s."""
    pressure_square_delta_Pa2 = max(
        0.0,
        p_upstream_Pa**2 - p_downstream_Pa**2,
    )
    numerator = math.pi * d**4 * M_avg * pressure_square_delta_Pa2
    denominator = (
        COMPRESSIBLE_POISEUILLE_DENOMINATOR
        * eta
        * L
        * GAS_CONSTANT
        * T_K
    )
    return numerator / denominator


DEFAULT_INITIAL_THROAT_AREA_M2 = math.pi * 0.06**2  # m² — 12 cm diameter throat back-compat anchor
DEFAULT_CONDENSER_STAGE_AREA_RATIOS = {
    'fe_stage1': 4.0,
    'cr_stage2': 4.5,
    'sio_stage3': 6.0,
    'alkali_stage4': 5.0,
    'terminal': 2.0,
}  # dimensionless — physical area / throat area; downstream stages >= throat
DEFAULT_CONDENSER_STAGE_AREA_RATIO_SOURCES = {
    'fe_stage1': (
        'engineering-default: baffled Fe condenser presents multiple throat '
        'areas downstream of the constriction'
    ),
    'cr_stage2': (
        'engineering-default: removable Cr oxide cartridge sits between Fe '
        'condenser and SiO baffles with intermediate capture surface'
    ),
    'sio_stage3': (
        'engineering-default: removable SiO baffle cartridge needs the '
        'largest capture surface among named stages'
    ),
    'alkali_stage4': (
        'engineering-default: cyclone separator effective wall area exceeds '
        'throat but stays below SiO baffle cartridge'
    ),
    'terminal': (
        'engineering-default: terminal vent/capture area is not the '
        'constriction; keep >= throat for follow-on Kn diagnostics'
    ),
}  # provisional source notes for default condenser stage-area ratios
_STAGE_AREA_ALIASES = {
    1: 'fe_stage1',
    '1': 'fe_stage1',
    'stage1': 'fe_stage1',
    'stage_1': 'fe_stage1',
    'fe': 'fe_stage1',
    2: 'cr_stage2',
    '2': 'cr_stage2',
    'stage2': 'cr_stage2',
    'stage_2': 'cr_stage2',
    'cr': 'cr_stage2',
    'chromium': 'cr_stage2',
    3: 'sio_stage3',
    '3': 'sio_stage3',
    'stage3': 'sio_stage3',
    'stage_3': 'sio_stage3',
    'sio': 'sio_stage3',
    4: 'alkali_stage4',
    '4': 'alkali_stage4',
    'stage4': 'alkali_stage4',
    'stage_4': 'alkali_stage4',
    'alkali': 'alkali_stage4',
    7: 'terminal',
    '7': 'terminal',
    'stage7': 'terminal',
    'stage_7': 'terminal',
    'terminal': 'terminal',
}


class OverheadConfigurationError(ValueError):
    """Invalid overhead configuration input."""


def canonical_stage_area_key(stage: Any) -> str:
    """Canonical stage-area ratio key."""

    return _STAGE_AREA_ALIASES.get(
        stage, _STAGE_AREA_ALIASES.get(str(stage), str(stage)))


def _config_value(value: Any) -> Any:
    if isinstance(value, Mapping) and 'value' in value:
        return value.get('value')
    return value


def _required_positive_finite_float(
    value: Any,
    field_name: str,
    *,
    minimum: float = 0.0,
) -> float:
    try:
        raw = _config_value(value)
        if not is_declared_real_scalar(raw, allow_numeric_str=True):
            raise TypeError
        result = float(raw)
    except (TypeError, ValueError) as exc:
        raise OverheadConfigurationError(
            f'{field_name} must be a positive finite value'
        ) from exc
    if not math.isfinite(result) or result <= 0.0 or result < minimum:
        if minimum > 0.0:
            raise OverheadConfigurationError(
                f'{field_name} values must be finite and >= {minimum:g}'
            )
        raise OverheadConfigurationError(
            f'{field_name} must be a positive finite value'
        )
    return result


def _required_finite_float(value: Any, field_name: str) -> float:
    """Return a declared real scalar or refuse a non-finite runtime state."""

    try:
        raw = _config_value(value)
        if not is_declared_real_scalar(raw, allow_numeric_str=True):
            raise TypeError
        result = float(raw)
    except (TypeError, ValueError) as exc:
        raise OverheadConfigurationError(
            f'{field_name} must be finite'
        ) from exc
    if not math.isfinite(result):
        raise OverheadConfigurationError(f'{field_name} must be finite')
    return result


def _required_finite_nonnegative_float(value: Any, field_name: str) -> float:
    """Return a finite nonnegative scalar or refuse the runtime state."""

    result = _required_finite_float(value, field_name)
    if result < 0.0:
        raise OverheadConfigurationError(
            f'{field_name} values must be finite and >= 0'
        )
    return result


def validate_condenser_geometry_config(config: Mapping | None) -> dict[str, Any]:
    """Fail closed and canonicalize condenser geometry before model use."""

    if config is None:
        return {}
    if not isinstance(config, Mapping):
        raise OverheadConfigurationError('condenser_geometry must be a mapping')

    resolved = dict(config)
    if 'initial_throat_area_m2' in resolved:
        _required_positive_finite_float(
            resolved['initial_throat_area_m2'],
            'condenser_geometry.initial_throat_area_m2',
        )

    raw_ratios = resolved.get('stage_area_ratios', {})
    if not isinstance(raw_ratios, Mapping):
        raise OverheadConfigurationError(
            'condenser_geometry.stage_area_ratios must be a mapping'
        )
    ratios: dict[str, Any] = {}
    for raw_stage, raw_ratio in raw_ratios.items():
        stage = _stage_area_key(raw_stage)
        ratio = _required_positive_finite_float(
            raw_ratio,
            'condenser_geometry.stage_area_ratios',
            minimum=1.0,
        )
        ratios[stage] = ratio
    resolved['stage_area_ratios'] = ratios

    raw_sources = resolved.get('stage_area_ratio_sources')
    if raw_sources is not None:
        if not isinstance(raw_sources, Mapping):
            raise OverheadConfigurationError(
                'condenser_geometry.stage_area_ratio_sources must be a mapping'
            )
        resolved['stage_area_ratio_sources'] = {
            _stage_area_key(stage): source
            for stage, source in raw_sources.items()
        }

    raw_diameters = resolved.get('stage_hydraulic_diameter_m')
    if raw_diameters is not None:
        if not isinstance(raw_diameters, Mapping):
            raise OverheadConfigurationError(
                'condenser_geometry.stage_hydraulic_diameter_m must be a mapping'
            )
        # Positive, not the area-ratio floor of 1. A 10 mm plate gap is
        # Dh = 0.020 m and must not be rejected as "below throat".
        resolved['stage_hydraulic_diameter_m'] = {
            _stage_area_key(stage): _required_positive_finite_float(
                diameter,
                'condenser_geometry.stage_hydraulic_diameter_m',
            )
            for stage, diameter in raw_diameters.items()
        }
    return resolved


def _stage_area_key(stage: Any) -> str:
    return canonical_stage_area_key(stage)


def _stage_area_ratio_provenance_record(
    stage: str,
    source: Any,
    *,
    ratio: float,
) -> dict[str, Any]:
    """Normalize a stage-area source note into the local provenance shape."""

    if isinstance(source, Mapping):
        record = dict(source)
    else:
        source_text = str(source or '').strip()
        if not source_text:
            source_text = (
                'configuration: stage-area ratio override without explicit '
                'source; treat as provisional until geometry is certified'
            )
        source_class = source_text.split(':', 1)[0].strip() or 'configuration'
        is_provisional = (
            'engineering-default' in source_text.lower()
            or 'provisional' in source_text.lower()
            or source_class == 'configuration'
        )
        record = {
            'source': source_text,
            'source_class': source_class,
            'status': 'provisional' if is_provisional else 'sourced',
            'output_status': (
                'status_bearing' if is_provisional else 'sourced'
            ),
        }
    record.setdefault('stage', stage)
    record.setdefault('ratio', float(ratio))
    record.setdefault('usage', 'condensation_surface_area')
    record.setdefault(
        'message',
        'Condenser stage wall-deposit surface area follows the configured '
        'stage-area ratio; provisional geometry makes deposit/coating '
        'readouts status-bearing, not refused.',
    )
    return record


def _mean_molar_mass_kg_mol(
    species_kg: Optional[Mapping[str, float]],
    *,
    fallback_engagement_recorder: Optional[Callable[[], None]] = None,
    species_formula_registry: Optional[Mapping[str, Any]] = None,
) -> float:
    """Mole-weighted mean molar mass of a species mixture, kg/mol.

    Computed as ``Σ(kg_i) / Σ(kg_i / M_i)`` — the molar-fraction-
    weighted average molar mass, equivalent to ``1 / Σ(w_i / M_i)``
    where ``w_i`` is the mass fraction of species i. The ideal-gas
    density ``ρ = p M / (R T)`` uses this M_avg directly (M is the
    mole-weighted average molar mass for a gas mixture).

    Used by ``OverheadGasModel._pipe_conductance`` to derive the live
    pipe-conductance density from the actual gas composition (or
    incoming evaporation flux) instead of the legacy hardcoded
    ~0.040 kg/mol guess.

    Args:
        species_kg: mapping of species symbol → mass (kg). Per-tick
            evap flux ``species_kg_hr`` or per-tick gas inventory
            both shape correctly here — only the ratios matter, the
            time unit cancels. ``None`` or empty mapping → fall
            back to ``DEFAULT_PIPE_M_AVG_KG_MOL`` (preserves the
            pre-W7 behaviour for zero-flux warmup ticks and any
            legacy caller that didn't pass species).

    Returns:
        Mean molar mass in kg/mol, or the documented fallback when
        the mixture is empty / unresolvable. There is no fixed numeric
        domain: any finite positive molar mass resolved from ``MOLAR_MASS``
        or ``species_formula_registry`` is eligible. For sanity, pure He
        returns 0.004002602 kg/mol, while a registered 300 g/mol species
        returns 0.300 kg/mol. Species unresolved by both sources are skipped
        rather than contaminating the denominator. The result is always
        finite and positive.
    """
    if not species_kg:
        if fallback_engagement_recorder is not None:
            fallback_engagement_recorder()
        return DEFAULT_PIPE_M_AVG_KG_MOL
    total_kg = 0.0  # kg — summed species mass
    total_mol = 0.0  # mol — summed species amount
    for species, kg in sorted(species_kg.items(), key=lambda item: str(item[0])):  # kg — species mass or mass-rate basis
        try:
            mass = float(kg)  # kg — finite species mass contribution
        except (TypeError, ValueError):
            continue
        if not math.isfinite(mass) or mass <= 0.0:
            continue
        molar_mass_g_mol = _species_molar_mass_g_mol(
            species, species_formula_registry
        )
        if molar_mass_g_mol is None or molar_mass_g_mol <= 0.0:
            # Unknown species — skip rather than poison the mean.
            # The fallback covers the "all unknown" degenerate case
            # via total_mol == 0 below.
            continue
        total_kg += mass
        total_mol += mass / (molar_mass_g_mol / 1000.0)  # mol — g/mol -> kg/mol
    if total_mol <= 0.0 or total_kg <= 0.0:
        if fallback_engagement_recorder is not None:
            fallback_engagement_recorder()
        return DEFAULT_PIPE_M_AVG_KG_MOL
    return total_kg / total_mol


def _species_molar_mass_g_mol(
    species: str,
    species_formula_registry: Optional[Mapping[str, Any]] = None,
) -> float | None:
    """Resolve legacy or catalog-generated gas molar mass in g/mol."""

    value = MOLAR_MASS.get(species)
    if value is None and species_formula_registry:
        formula = species_formula_registry.get(species)
        if formula is not None:
            if isinstance(formula, Mapping):
                value = formula.get("molar_mass_g_mol")
            else:
                value = getattr(formula, "molar_mass_g_mol", None)
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) and numeric > 0.0 else None


def _flowsheet_operating_conditions(node: Any, target_id: str) -> str | None:
    if isinstance(node, Mapping):
        if str(node.get("id") or "") == target_id:
            return str(node.get("operating_conditions") or "")
        for value in node.values():
            found = _flowsheet_operating_conditions(value, target_id)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _flowsheet_operating_conditions(item, target_id)
            if found is not None:
                return found
    return None


def _mg_crown_temperature_K() -> tuple[float, str]:
    """Return (T_crown_K, source) from the mg_crown prose, else 550 K.

    The flowsheet sentence is not a setpoint. Both sources are defaulted
    and the caller flags crown_geometry_defaulted either way.
    """

    global _MG_CROWN_TEMPERATURE_CACHE
    if _MG_CROWN_TEMPERATURE_CACHE is not None:
        return _MG_CROWN_TEMPERATURE_CACHE
    temperature_K = STATED_CROWN_TEMPERATURE_K
    source = "stated_default"
    path = Path(__file__).resolve().parents[1] / "data" / "flowsheet.yaml"
    try:
        from simulator.yaml_cache import load_cached_safe_yaml

        prose = _flowsheet_operating_conditions(
            load_cached_safe_yaml(path.read_text(encoding="utf-8")),
            "mg_crown",
        )
        if prose:
            match = re.search(r"(\d+(?:\.\d+)?)\s*K\b", prose)
            if match:
                parsed = float(match.group(1))
                if math.isfinite(parsed) and parsed > 0.0:
                    temperature_K = parsed
                    source = "flowsheet_prose"
    except (OSError, ValueError, TypeError, ArithmeticError):
        temperature_K = STATED_CROWN_TEMPERATURE_K
        source = "stated_default"
    _MG_CROWN_TEMPERATURE_CACHE = (temperature_K, source)
    return _MG_CROWN_TEMPERATURE_CACHE


def _append_crown_sink_flags(
    flags: list[str], extrapolations: Mapping[str, Any],
) -> None:
    if extrapolations and "sink_pressure_extrapolation" not in flags:
        flags.append("sink_pressure_extrapolation")
    for record in extrapolations.values():
        if not isinstance(record, Mapping):
            continue
        reason = record.get("reason")
        if reason in CROWN_REGISTERED_SINK_EXTRAPOLATION_REASONS and reason not in flags:
            flags.append(reason)


def _crown_capture_conductance_mol_s_Pa(
    *,
    alpha_crown: float,
    area_m2: float,
    molar_mass_kg_mol: float,
    temperature_K: float,
) -> float:
    """C = alpha * A / sqrt(2 * pi * M * R * T), mol/(s·Pa)."""

    return alpha_crown * area_m2 / math.sqrt(
        2.0 * math.pi * molar_mass_kg_mol * GAS_CONSTANT * temperature_K
    )


def _antoine_mapping(block: Any) -> Mapping[str, Any] | None:
    if isinstance(block, Mapping) and "A" in block and "B" in block and "C" in block:
        return block
    return None


def _crown_pole_clausius_pa(
    species: str,
    temperature_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None,
    extrapolations: dict[str, Any],
    extrapolation_warnings: list[str],
) -> float | None:
    """Constant-ΔH continuation from the certified edge, past an Antoine pole.

    The wall ladder refuses T+C<=0: a nonzero-C pole is not a physical
    continuation of that fit. The crown still needs a positive sink
    (never 0.0). This path is crown-only. It does not change the wall
    helper. A missing flank re-raises; it does not invent a pressure.
    """

    from simulator.condensation import _species_vapor_data

    data = _species_vapor_data(
        species, vapor_pressure_data=vapor_pressure_data,
    )
    block = _antoine_mapping(data.get("pure_component_antoine"))
    if block is None:
        block = _antoine_mapping(data.get("antoine"))
    if block is None:
        return None
    try:
        antoine_a = float(block["A"])
        antoine_b = float(block["B"])
        antoine_c = float(block["C"])
        band = block["valid_range_K"]
        edge_K = float(band[0])
        high_K = float(band[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if not all(
        math.isfinite(value)
        for value in (antoine_a, antoine_b, antoine_c, edge_K, high_K)
    ):
        return None
    # Above the pole the existing Antoine helper owns the number.
    if temperature_K + antoine_c > 0.0:
        return None
    if edge_K + antoine_c <= 0.0:
        raise OverheadConfigurationError(
            f"crown saturation for {species!r} is past the Antoine pole "
            f"and the certified edge {edge_K:g} K is also past it; "
            "0.0 was not substituted"
        )
    # Stored A is log10(P/Pa). d(ln P)/d(1/T) = -ln(10)*B*(T/(T+C))^2
    # at the edge, so ΔH/R is that magnitude and
    # ln(P/P_edge) = -(ΔH/R)*(1/T - 1/T_edge).
    try:
        edge_pressure_Pa = 10.0 ** (
            antoine_a - antoine_b / (edge_K + antoine_c)
        )
    except OverflowError:
        edge_pressure_Pa = math.inf
    if not math.isfinite(edge_pressure_Pa) or edge_pressure_Pa <= 0.0:
        raise OverheadConfigurationError(
            f"crown saturation for {species!r} has no finite positive "
            f"pressure at the certified edge {edge_K:g} K; "
            "0.0 was not substituted"
        )
    enthalpy_over_R = (
        math.log(10.0)
        * antoine_b
        * (edge_K / (edge_K + antoine_c)) ** 2
    )
    try:
        pressure_Pa = edge_pressure_Pa * math.exp(
            -enthalpy_over_R * (1.0 / temperature_K - 1.0 / edge_K)
        )
    except OverflowError:
        pressure_Pa = math.inf
    if not math.isfinite(pressure_Pa) or pressure_Pa <= 0.0:
        pressure_Pa = sys.float_info.min
    extrapolations[species] = {
        "temperature_K": float(temperature_K),
        "valid_range_K": (edge_K, high_K),
        "authority_level": "extrapolated",
        "reason": "antoine_pole_clausius_extension",
        "status": "extrapolated",
        "species": species,
        "flag": "sink_pressure_extrapolation",
    }
    extrapolation_warnings.append(
        f"{species} crown sink extended by constant-dH Clausius-Clapeyron "
        f"from the certified edge {edge_K:g} K; Antoine pole at "
        f"{-antoine_c:g} K"
    )
    return float(pressure_Pa)


def _crown_required_nonnegative(parameter: str, raw: Any) -> float:
    """Finite nonnegative crown input, or the typed refusal.

    A missing cover or a missing O2 flow is the zero the caller
    already substituted. NaN, infinity, a negative number, and a
    non-numeric value are invalid input. Clamping those to 0 would
    take the zero-pO2 release limit and full-capture every release
    species.
    """

    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise OverheadConfigurationError(
            f"{parameter} must be finite and nonnegative"
        ) from exc
    if not math.isfinite(value) or value < 0.0:
        raise OverheadConfigurationError(
            f"{parameter} must be finite and nonnegative; got {raw!r}"
        )
    return value


def _crown_declared_oxygen_coefficients(
    species: str,
    vapor_pressure_data: Mapping[str, Any] | None,
) -> list[tuple[str, float]] | None:
    """Declaration-order ``(reaction id, oxygen_stoichiometry)``.

    None when the row has no ``wall_reactions`` block, or when the
    block is ill-typed and the wall law should still refuse it. The
    coefficient is the law's ν_O2. This does not evaluate thermo.
    """

    from simulator.condensation import _species_vapor_data
    from simulator.vapour_rail.nasa_cea import WallSaturationLawRefusal
    from simulator.vapour_rail.wall_saturation import wall_reactions_declaration

    data = _species_vapor_data(
        species, vapor_pressure_data=vapor_pressure_data,
    )
    try:
        block = wall_reactions_declaration(data)
    except WallSaturationLawRefusal:
        return None
    if block is None:
        return None
    reactions = block.get("reactions")
    if not isinstance(reactions, Sequence) or isinstance(reactions, (str, bytes)):
        return None
    coefficients: list[tuple[str, float]] = []
    for reaction in reactions:
        if not isinstance(reaction, Mapping):
            return None
        try:
            coefficient = float(reaction.get("oxygen_stoichiometry"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(coefficient):
            return None
        coefficients.append((str(reaction.get("id")), coefficient))
    return coefficients


def _crown_record_zero_pO2_limit(
    zero_limits: list[dict[str, Any]],
    *,
    species: str,
    reaction_id: str,
    oxygen_stoichiometry: float,
    outcome: str,
) -> None:
    zero_limits.append({
        "species": species,
        "reaction_id": reaction_id,
        "oxygen_stoichiometry": oxygen_stoichiometry,
        "outcome": outcome,
    })


def _crown_species_sink_pa(
    species: str,
    temperature_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None,
    extrapolations: dict[str, Any],
    extrapolation_warnings: list[str],
    wall_pO2_Pa: float | None,
    zero_limits: list[dict[str, Any]],
) -> float | None:
    """Psat(T_crown) for one crown species. O2 is the vent, sink 0.

    ``wall_pO2_Pa`` is the crown-face oxygen partial. None means the
    species is not captured: its sink is its own surface P_eq and
    q = 0. That is the consume-only wall at exactly zero face pO2,
    and a wall law that returns +∞ (a consume route at vanishing
    pO2, or an exponential overflow). +∞ is not full capture.
    ``sys.float_info.min`` is reserved for a refusal that truly has
    no pressure.

    Catalog calcium does not use the Clausius continuation. Past the
    Hartmann–Schneider pole the vapour rail substitutes the
    compatibility Antoine (A=11.238, B=9520, C=0), about 8.5e-7 Pa
    at 550 K, flagged
    ``wall_saturation_pressure_out_of_validated_range``. The
    continuation is for a pole-only row with no compatibility block.
    A successful extrapolation from the existing helper is kept and
    already recorded. Never substitute 0.0 for a missing pressure.
    """

    from simulator.condensation import (
        WallSaturationPressureRefusal,
        _antoine_psat_pa,
    )

    if species == "O2":
        return 0.0
    if wall_pO2_Pa == 0.0:
        # pO2 → 0 by the sign of the declared coefficient. A free
        # route falls through and the law evaluates it at 0 Pa.
        coefficients = _crown_declared_oxygen_coefficients(
            species, vapor_pressure_data,
        )
        if coefficients:
            releases = [
                item for item in coefficients if item[1] < 0.0
            ]
            frees = [item for item in coefficients if item[1] == 0.0]
            consumes = [
                item for item in coefficients if item[1] > 0.0
            ]
            if releases:
                reaction_id, coefficient = releases[0]
                _crown_record_zero_pO2_limit(
                    zero_limits,
                    species=species,
                    reaction_id=reaction_id,
                    oxygen_stoichiometry=coefficient,
                    outcome="full_capture",
                )
                return sys.float_info.min
            if not frees and consumes:
                reaction_id, coefficient = consumes[0]
                _crown_record_zero_pO2_limit(
                    zero_limits,
                    species=species,
                    reaction_id=reaction_id,
                    oxygen_stoichiometry=coefficient,
                    outcome="no_capture",
                )
                return None
    try:
        pressure = _antoine_psat_pa(
            species,
            temperature_K,
            vapor_pressure_data=vapor_pressure_data,
            enforce_hot_train_applicability=False,
            antoine_extrapolations=extrapolations,
            antoine_extrapolation_warnings=extrapolation_warnings,
            wall_pO2_Pa=wall_pO2_Pa,
        )
    except WallSaturationPressureRefusal as exc:
        pressure = _crown_pole_clausius_pa(
            species,
            temperature_K,
            vapor_pressure_data=vapor_pressure_data,
            extrapolations=extrapolations,
            extrapolation_warnings=extrapolation_warnings,
        )
        if pressure is None:
            raise OverheadConfigurationError(
                f"crown saturation unavailable for {species!r}: {exc}"
            ) from exc
    except OverheadConfigurationError:
        raise
    except Exception as exc:
        raise OverheadConfigurationError(
            f"crown saturation unavailable for {species!r}: {exc}"
        ) from exc
    # +∞ is Psat unbounded (consume route, or the exponential
    # overflowed). That is no capture, the same outcome as the
    # exact-zero consume short-circuit above. It must not fall
    # through to the refusal, which prices a missing pressure as
    # full capture. Negative infinity and NaN stay refusals.
    if (
        pressure is not None
        and math.isinf(float(pressure))
        and float(pressure) > 0.0
    ):
        coefficients = _crown_declared_oxygen_coefficients(
            species, vapor_pressure_data,
        ) or []
        consumes = [item for item in coefficients if item[1] > 0.0]
        if consumes:
            reaction_id, coefficient = consumes[0]
        elif coefficients:
            reaction_id, coefficient = coefficients[0]
        else:
            reaction_id, coefficient = "", 0.0
        _crown_record_zero_pO2_limit(
            zero_limits,
            species=species,
            reaction_id=reaction_id,
            oxygen_stoichiometry=coefficient,
            outcome="no_capture",
        )
        return None
    if pressure is None or not math.isfinite(float(pressure)) or float(pressure) <= 0.0:
        extended = _crown_pole_clausius_pa(
            species,
            temperature_K,
            vapor_pressure_data=vapor_pressure_data,
            extrapolations=extrapolations,
            extrapolation_warnings=extrapolation_warnings,
        )
        if extended is None:
            raise OverheadConfigurationError(
                f"crown saturation unavailable for {species!r}; "
                "0.0 was not substituted"
            )
        pressure = extended
    return float(pressure)


def _crown_species_vent_conductance_mol_s_Pa(
    molar_mass_kg_mol: float,
) -> float:
    """Free-molecular conductance of the crown O2 vent for one species.

    Derivation. An aperture's free-molecular conductance is
    proportional to the mean molecular speed.
    v_bar = sqrt(8 R T / (pi M)), so v_bar is proportional to
    1/sqrt(M). The vent aperture and its temperature are the O2
    vent's, and that conductance is
    ``CROWN_O2_VENT_CONDUCTANCE_MOL_S_PA``. Therefore

        C_vent,i = C_vent,O2 * sqrt(M_O2 / M_i).

    Units. C is mol/(s·Pa). M is kg/mol. The mass ratio is
    dimensionless, so the species conductance has the O2 vent's unit.
    """

    if not math.isfinite(molar_mass_kg_mol) or molar_mass_kg_mol <= 0.0:
        raise OverheadConfigurationError(
            "crown vent conductance requires a positive molar mass"
        )
    return CROWN_O2_VENT_CONDUCTANCE_MOL_S_PA * math.sqrt(
        O2_KG_PER_MOL / molar_mass_kg_mol
    )


def _wall_saturation_refusal_reason(exc: BaseException) -> str:
    """Reason on a wrapped wall-saturation refusal, or ``""``."""

    reason = getattr(exc.__cause__, "reason", None)
    if isinstance(reason, str) and reason:
        return reason
    text = str(exc)
    marker = "reason="
    if marker not in text:
        return ""
    return text.rsplit(marker, 1)[-1].strip()


def _duct_cover_oxygen_is_known(
    melt: MeltState,
    cover_partials_Pa: Mapping[str, float],
) -> bool:
    """Whether the commanded cover pO2 is finite and nonnegative.

    An explicit cover ``O2`` entry, including 0.0 Pa, is known.
    Otherwise a finite nonnegative ``melt.pO2_mbar``, including 0.0,
    is known. A missing or non-numeric setpoint is unknown. A
    negative or non-finite setpoint raises. This does not return the
    setpoint. A known cover is what lets the control floor apply in
    ``_wall_oxygen_partial_Pa``. It is not a fake 0 mol key.
    """

    if "O2" in cover_partials_Pa:
        raw_cover = cover_partials_Pa["O2"]
        try:
            cover_pa = float(raw_cover)
        except (TypeError, ValueError) as exc:
            raise OverheadConfigurationError(
                "cover pO2 must be finite and nonnegative"
            ) from exc
        if not math.isfinite(cover_pa) or cover_pa < 0.0:
            raise OverheadConfigurationError(
                "cover pO2 must be finite and nonnegative; "
                f"got {raw_cover!r}"
            )
        return True
    raw_setpoint = getattr(melt, "pO2_mbar", None)
    if raw_setpoint is None:
        return False
    try:
        commanded_mbar = float(raw_setpoint)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(commanded_mbar) or commanded_mbar < 0.0:
        raise OverheadConfigurationError(
            "cover pO2 must be finite and nonnegative; "
            f"got {raw_setpoint!r}"
        )
    return True


def _known_cover_oxygen_setpoint_Pa(
    melt: MeltState,
    cover_partials_Pa: Mapping[str, float],
) -> float | None:
    """``p_set`` in Pa, or None when the cover is not known.

    Units. 1 mbar = 100 Pa, the cover builder's factor. An explicit
    cover ``O2`` entry is already that pascal value, including 0.0.
    Otherwise ``p_set = melt.pO2_mbar × 100``. A positive setpoint is
    this number. It is not a 0 mol key on the overhead snapshot. The
    wall partial does not use ``p_set`` as a Dalton floor. On a known
    cover the control-floor helper supplies that floor, and it is 0
    unless the atmosphere is controlled oxygen.
    """

    if not _duct_cover_oxygen_is_known(melt, cover_partials_Pa):
        return None
    if "O2" in cover_partials_Pa:
        return float(cover_partials_Pa["O2"])
    return float(melt.pO2_mbar) * 100.0


class _HeadspaceLedgerShim:
    """Melt view for the headspace helpers when no simulator is bound.

    ``_headspace_ledger_pO2_bar_from_o2_mol`` returns 0 at n = 0
    without asking for a volume. A positive stock has no volume here,
    so those methods raise instead of inventing a pressure.
    """

    def __init__(self, melt: MeltState) -> None:
        self.melt = melt

    def _headspace_volume_m3(self) -> float:
        raise OverheadConfigurationError(
            "committed overhead O2 partial needs the headspace ledger"
        )

    def _headspace_temperature_K(self) -> float:
        raise OverheadConfigurationError(
            "committed overhead O2 partial needs the headspace ledger"
        )


def _headspace_ledger_pO2_bar(
    melt: MeltState,
    host: Any | None,
    o2_mol: float,
) -> float:
    """``_headspace_ledger_pO2_bar_from_o2_mol`` on the simulator, or a shim."""

    if host is not None:
        return host._headspace_ledger_pO2_bar_from_o2_mol(o2_mol)
    from simulator.core import PyrolysisSimulator

    return PyrolysisSimulator._headspace_ledger_pO2_bar_from_o2_mol(
        _HeadspaceLedgerShim(melt), o2_mol,
    )


def _headspace_floor_pO2_bar(melt: MeltState, host: Any | None) -> float:
    """``_headspace_control_floor_pO2_bar`` on the simulator, or a shim."""

    if host is not None:
        return host._headspace_control_floor_pO2_bar()
    from simulator.core import PyrolysisSimulator

    return PyrolysisSimulator._headspace_control_floor_pO2_bar(
        _HeadspaceLedgerShim(melt),
    )


def _committed_wall_oxygen_mol(
    melt: MeltState,
    committed_overhead_mol: Mapping[str, float] | None,
    cover_partials_Pa: Mapping[str, float],
    *,
    host: Any | None,
) -> tuple[float | None, float | None]:
    """``(committed mol or None, p_set Pa or None)``.

    The stock is known only when the snapshot carries the O2 key
    ``_mark_committed_overhead_oxygen_known`` inserts. Absence is not
    0 mol. A positive control floor with no key is still that floor's
    empty account: mol 0 so the lower bound applies. A zero setpoint
    with no key stays None. The mol is not a flow.
    """

    from simulator.condensation import _finite_nonnegative_value

    p_set = _known_cover_oxygen_setpoint_Pa(melt, cover_partials_Pa)
    snapshot = committed_overhead_mol or {}
    if "O2" in snapshot:
        oxygen_mol: float | None = _finite_nonnegative_value(
            snapshot["O2"], label="committed overhead O2 mol",
        )
    elif p_set is not None and p_set > 0.0:
        floor_bar = _headspace_floor_pO2_bar(melt, host)
        oxygen_mol = 0.0 if floor_bar > 0.0 else None
    else:
        oxygen_mol = None
    return oxygen_mol, p_set


def _committed_stock_unpriceable(host: Any | None, oxygen_mol: float) -> bool:
    """True when n > 0 cannot be turned into a pressure.

    p = nRT/V needs a positive volume and temperature. Finite
    headspace disabled is that missing volume. The ledger helper
    would return 0 Pa there, and 0 is not this pressure. n = 0 is
    exact 0 for any volume and is not unpriceable. No host still
    goes through the ledger shim, which raises rather than
    inventing a volume.
    """

    if oxygen_mol <= 0.0 or host is None:
        return False
    if not host._overhead_headspace_enabled():
        return True
    volume_m3 = float(host._headspace_volume_m3())
    if volume_m3 <= 0.0:
        return True
    temperature_K = float(host._headspace_temperature_K())
    return temperature_K <= 0.0


def _note_unpriced_stock(
    melt: MeltState,
    notice: dict[str, str] | None,
) -> None:
    """Remember why this hour's stock was not priced, or drop that note."""

    if notice is None:
        if hasattr(melt, "_hour_wall_oxygen_notice"):
            del melt._hour_wall_oxygen_notice
        return
    melt._hour_wall_oxygen_notice = notice


def _wall_oxygen_partial_Pa(
    melt: MeltState,
    committed_overhead_mol: Mapping[str, float] | None,
    *,
    host: Any | None,
) -> tuple[tuple[Any, ...], float | None]:
    """Wall O2 partial in pascals, and the inputs that fix it.

    Premise. The committed overhead O2 is a stock held in the
    headspace volume, not a flow. Its partial pressure is the
    ideal-gas pressure of that stock. No vapour flow, carrier flow,
    lag, or chamber total enters it. ``route()`` may still build a
    transport mixture for the condenser inlet. That mixture is
    transport. It is not this partial.

        p = n R T_head / V_head

    Units. mol × J/(mol·K) × K / m³ = Pa. The ledger helper returns
    that quotient divided by 1e5 Pa/bar. This function multiplies
    back by ``PA_PER_BAR``. It does not re-derive the conversion.
    n = 0 returns 0 inside the helper without querying the volume.

    Control floor. The operator holds a controlled-oxygen cover at
    the setpoint by dosing. That makeup is virtual headspace
    capacity, not ledger atoms. The excess holdup is real: the bleed
    removes it only later in the hour, so a stock whose nRT/V is
    above the setpoint is kept. The commanded chamber total does not
    cap it. The floor applies only when the cover is known, and only
    through ``_headspace_control_floor_pO2_bar`` (the setpoint for
    CONTROLLED_O2, CONTROLLED_O2_FLOW, and O2_BACKPRESSURE, otherwise
    0). A known vacuum, ``pO2_mbar`` 0.0 on any other atmosphere, has
    floor 0.

        p_O2,wall = 1e5 Pa/bar × max(floor, ledger)

    That formula needs a volume. Finite headspace disabled, or
    V <= 0, or T_head <= 0, with n > 0, does not make the ledger
    term 0. p = nRT/V needs V. With no volume, n > 0 is an unknown
    positive pressure, which is not 0. The ledger term is
    unavailable. A control floor above 0 is a valid lower bound,
    because the operator holds it by dosing, so the stored partial
    is that floor and the hour flags ``wall_pO2_stock_unpriced``
    with reason ``no_headspace_volume``. A zero floor stores None.
    The sink is 0, ``sink_wall_pO2_unavailable`` carries the same
    reason, and the exact-zero limit does not run. n = 0 stays
    exact 0 for any volume. The ledger helper itself is unchanged:
    its other callers are the backpressure-floor model, where
    disabled means no headspace model.

    An unavailable cover does not take the floor. An O2 key prices
    the ledger partial of the committed mol when that stock is
    priceable. No key and no positive control floor is ``None``:
    the wall partial is unknown, the pO2-free route applies, and
    0 Pa is not invented. A positive control floor with no key is
    that floor. None is not coerced to 0. Nothing here writes O2
    onto the species-partial map or invents a ledger key.
    Co-evolved oxygen at the wall is b-588 and is not computed.
    The crown adds its own ``q_O2 / C_vent`` on top of this base.
    This function does not.

    Limiting cases.
    Trace O2 is a trace pressure, not the chamber total. 1e-9 mol
    under vacuum is nRT/V, far below ``p_total``, and the exact-zero
    limit does not run.
    An empty account under a controlled cover is the setpoint. The
    ledger term is 0, so the partial is the floor: 1.0 mbar is
    100 Pa and 0.2 mbar is 20 Pa.
    An empty account under vacuum is an exact 0 when the snapshot
    carries the O2 key. The floor is 0 and the ledger term is 0, so
    the exact-zero limit applies. The same cover with no key is
    unknown, not that zero.
    A large holdup is nRT/V above the setpoint. 1 kg at 1.0 mbar
    stays that stock pressure. It is not clipped to 100 Pa or to
    the commanded total.

    The returned signature is ``(p_set Pa or None, committed mol or
    None, floor bar or None, ledger bar or None)``. It does not
    include the chamber total. An unlocked walk recomputes when any
    of those inputs change. n = 0 does not put a volume in the
    signature: the ledger helper returns 0 without asking for one.
    An unpriceable positive stock stores None in the ledger slot,
    not 0, so a later volume is a different signature.
    """

    cover = OverheadGasModel.surface_cover_partials_Pa(melt)
    oxygen_mol, p_set = _committed_wall_oxygen_mol(
        melt, committed_overhead_mol, cover, host=host,
    )
    if oxygen_mol is None:
        _note_unpriced_stock(melt, None)
        return (p_set, oxygen_mol, None, None), None
    if _committed_stock_unpriceable(host, oxygen_mol):
        # p = nRT/V needs V. No volume and n > 0 is an unknown
        # positive pressure, not 0. Do not call the ledger helper:
        # it returns 0 Pa for this case, and that 0 is not a pressure.
        if p_set is None:
            _note_unpriced_stock(melt, {
                "flag": "sink_wall_pO2_unavailable",
                "reason": "no_headspace_volume",
            })
            return (p_set, oxygen_mol, None, None), None
        floor_bar = _headspace_floor_pO2_bar(melt, host)
        if floor_bar > 0.0:
            _note_unpriced_stock(melt, {
                "flag": "wall_pO2_stock_unpriced",
                "reason": "no_headspace_volume",
            })
            return (
                (p_set, oxygen_mol, floor_bar, None),
                floor_bar * PA_PER_BAR,
            )
        _note_unpriced_stock(melt, {
            "flag": "sink_wall_pO2_unavailable",
            "reason": "no_headspace_volume",
        })
        return (p_set, oxygen_mol, floor_bar, None), None
    _note_unpriced_stock(melt, None)
    ledger_bar = _headspace_ledger_pO2_bar(melt, host, oxygen_mol)
    if p_set is None:
        # Unavailable cover, key present. No control floor.
        return (p_set, oxygen_mol, None, ledger_bar), ledger_bar * PA_PER_BAR
    floor_bar = _headspace_floor_pO2_bar(melt, host)
    # Uncapped. A ledger pressure above the commanded total is real
    # holdup before the bleed.
    partial_pa = PA_PER_BAR * max(floor_bar, ledger_bar)
    return (p_set, oxygen_mol, floor_bar, ledger_bar), partial_pa


def _mark_committed_overhead_oxygen_known(
    retained_vapor_mol: dict[str, float],
    melt: MeltState,
    cover_partials_Pa: Mapping[str, float],
) -> None:
    """A known zero cover marks committed overhead O2. It does not set it.

    Premise. ``route()`` treats the wall partial as known when the
    snapshot has an ``O2`` key. A known cover of exactly 0.0 with an
    empty account has to insert that 0.0 mol, or the exact-zero limit
    never books. A positive setpoint is already the control floor.
    Inserting ``O2: 0.0`` for that cover would price the wall at an
    exact zero and hide the setpoint.
    ``setdefault`` leaves a real amount in place. The cover value is
    not copied onto the species-partial map and is not added to the
    mol. The crown vent drop is not added. Co-evolved oxygen at the
    wall is b-588 and is not this number.

    Limiting cases.
    Overhead holds 1 kg O2 and the cover is 0.0: the key is already
    the committed mol, and ``setdefault`` does not replace it.
    Empty overhead and the cover is 0.0: ``setdefault`` inserts
    0.0 mol, and the wall partial is an exact known 0.0.
    Empty overhead and the cover is a positive setpoint: this
    function does not insert a key. The wall partial is the floor.
    The cover is unavailable and the snapshot has no O2 key: this
    function does not insert one. The wall pO2 stays unavailable.
    """

    setpoint_pa = _known_cover_oxygen_setpoint_Pa(melt, cover_partials_Pa)
    if setpoint_pa is None or setpoint_pa > 0.0:
        return
    retained_vapor_mol.setdefault("O2", 0.0)


def clear_hour_wall_oxygen(melt: MeltState) -> None:
    """Drop the previous hour's stored wall partial."""

    melt._hour_wall_oxygen_locked = False
    if hasattr(melt, "_hour_wall_oxygen_cache"):
        del melt._hour_wall_oxygen_cache
    if hasattr(melt, "_hour_wall_oxygen_notice"):
        del melt._hour_wall_oxygen_notice


def read_hour_wall_oxygen_partial_Pa(
    melt: MeltState,
) -> float | None:
    """The stored partial, or None when unset or unavailable.

    A missing cache and a stored ``None`` both return None. Callers
    that must tell those apart read ``_hour_wall_oxygen_cache``.
    """

    cached = getattr(melt, "_hour_wall_oxygen_cache", None)
    if not isinstance(cached, tuple) or len(cached) != 2:
        return None
    partial = cached[1]
    if partial is None:
        return None
    return float(partial)


def store_hour_wall_oxygen_partial_Pa(
    melt: MeltState,
    committed_overhead_mol: Mapping[str, float] | None,
    *,
    host: Any | None = None,
    lock: bool = False,
) -> float | None:
    """Store this hour's wall partial once. Later readers take it.

    The value is ``_wall_oxygen_partial_Pa``: the headspace stock
    nRT/V, and, when the cover is known, the control floor. A
    positive stock with no volume to price is not stored as 0. The
    floor is kept when it is positive; a zero floor stores None. The
    snapshot is the committed overhead mol passed in. A locked hour
    does not recompute when a later reader sees a coproduct the
    sinks did not. An unlocked caller recomputes when the cover, the
    committed mol, the floor, or the ledger pressure changes.
    ``host`` is the simulator that owns the headspace helpers. A
    direct walk with no host can still price an empty account. A
    positive stock without a host raises.
    """

    if getattr(melt, "_hour_wall_oxygen_locked", False):
        cached = getattr(melt, "_hour_wall_oxygen_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2:
            return cached[1]
    signature, value = _wall_oxygen_partial_Pa(
        melt,
        committed_overhead_mol,
        host=host,
    )
    cached = getattr(melt, "_hour_wall_oxygen_cache", None)
    if (
        isinstance(cached, tuple)
        and len(cached) == 2
        and cached[0] == signature
    ):
        if lock:
            melt._hour_wall_oxygen_locked = True
        return cached[1]
    melt._hour_wall_oxygen_cache = (signature, value)
    if lock:
        melt._hour_wall_oxygen_locked = True
    return value


def drop_cover_only_condenser_oxygen_mbar(
    species_partials_mbar: dict[str, float],
    melt: MeltState,
    condensable_flux_species: set[str],
) -> None:
    """Take a commanded cover O2 key off the condenser species inlet.

    The cover gas is unchanged. A key the balance stored that is not
    that cover stays, and so does O2 when O2 itself is a condensable
    flux. Leaving the cover key on this map selects ``route()``'s
    supplied-full-mixture branch. That branch adds the chamber gap
    onto the O2 carrier and publishes the sum as the wall partial.
    The gap is a carrier remainder inside the stored mixture. It is
    not the wall partial.
    """

    if "O2" not in species_partials_mbar or "O2" in condensable_flux_species:
        return
    cover = OverheadGasModel.surface_cover_partials_Pa(melt)
    if "O2" not in cover:
        return
    try:
        inlet_pa = float(species_partials_mbar["O2"]) * 100.0
        cover_pa = float(cover["O2"])
    except (TypeError, ValueError):
        return
    if abs(inlet_pa - cover_pa) <= 1.0e-9:
        species_partials_mbar.pop("O2", None)


def _duct_first_capturing_sink_pa(
    species: str,
    equilibrium_Pa: float,
    stages: Sequence[Any],
    *,
    vapor_pressure_data: Mapping[str, Any] | None,
    wall_pO2_Pa: float | None,
    designated_stage_key: str | None,
) -> tuple[
    float,
    str,
    dict[str, Any],
    list[str],
    list[dict[str, Any]],
    dict[str, str] | None,
]:
    """Cold-end Psat of the first stage that can condense this species.

    Derivation. The published stream partial is p = p_sink + q/C.
    The series root is q = K C (P_eq - p_sink) / (K + C) when
    P_eq > p_sink, and q = 0 otherwise, so the solved stream sits
    between p_sink and P_eq. No iteration is required. If
    Psat(k*) < P_eq, the solution has q > 0 and p >= Psat(k*), so
    the stream that arrives at k* is at or above saturation and
    condenses there: self-consistent. If Psat(k) >= P_eq, the stream
    (always <= P_eq) cannot condense at k. k* is the first stage in
    carrier order whose cold-end Psat is below P_eq. No such stage
    means the pumped-exhaust sink the no-stage path already uses,
    p_sink = 0, chosen key ``pumped_exhaust``.

    Sanity, from this code's saturation law (``_antoine_psat_pa``,
    enforce_hot_train_applicability=False, T_cold = min(temp_range_C)
    + 273.15 on the default train). Na at P_eq = 0.03 Pa skips the
    ~250 C collector. That cold end is 523.15 K and the code's Psat
    is 0.26924186120243376 Pa. The next colder stage in visit order
    is the K trap, stage_4b_k_trap, 313.15 K, Psat
    2.7130573740671364e-08 Pa, which is below 0.03 Pa, so Na lands
    there. Fe does not stop on stage 0 when the melt partial is
    0.1 Pa: that cold-end Fe Psat is 1.1375418658242942 Pa. Stage 1
    is 0.005457390890738079 Pa. Before this walk, stage 1 stored no
    stage_key, so Fe's duct sink was 0. Stage 1 is a new value,
    stage_1_fe_condenser. A melt partial above the stage-0 Psat
    would pick the hot duct. The stage-1 result is the band below
    that Psat. 1500 C is the melt hour, not a stage temperature.

    Oxide wall laws. The partial is ``_wall_oxygen_partial_Pa``:
    the headspace stock nRT/V, floored by the control setpoint when
    the cover is known. A snapshot O2 key of 0 mol under a known
    0.0 cover is exact 0.0 and calls the crown's exact-zero limit
    inside ``_crown_species_sink_pa``. The same cover with no O2
    key is unknown: absence is not 0 mol, and the exact-zero limit
    does not run. A positive setpoint over an empty overhead is
    that setpoint, not zero. A release
    (nu_O2 < 0) at exactly 0 Pa is full capture at
    ``sys.float_info.min`` and the short-circuit's rows are returned
    for the hour as ``crown_wall_pO2_zero_limit``. A consume-only
    route is no capture at that stage and the walk continues. +inf
    is the same no-capture continuation. An unavailable pO2 is not
    coerced to 0.0. A wall law that needs oxygen then refuses that
    species only: p_sink = 0 on ``pumped_exhaust``. That bound is
    the highest series flux, so the flag overstates that species'
    evaporation, and the hour completes. Other saturation refusals
    still skip the stage. The designated stage's refusal is raised
    only when no stage captures. An elemental species has no oxygen
    wall route, so its cold-end Psat is unchanged.

    Limiting cases for this sink. Overhead holds 1 kg O2 and the
    cover is 0.0: the control floor is 0, so the sink uses the
    stored stock nRT/V of that mol, not the commanded 0 Pa, and a
    release is not full-captured at stage_0_hot_duct. That pressure
    needs a volume. With finite headspace disabled, or with V or
    T_head unusable, n > 0 is not priced as 0. The stored partial
    is the control floor when that floor is positive, or None when
    the floor is 0, and the exact-zero limit does not run. Empty
    overhead and a known 0.0 cover with the O2 key present at 0 mol:
    the sink uses that 0.0 and the exact-zero limit applies. The
    same cover with no O2 key stores None. Empty overhead and a
    positive setpoint: the sink uses ``p_set`` and the exact-zero
    limit does not apply. The cover is unavailable and the snapshot
    has no O2 key: the sink's pO2 stays ``None`` and the species is
    flagged ``sink_wall_pO2_unavailable``. Co-evolved oxygen at the
    wall is b-588 and is not this partial.
    """

    from simulator.condensation import _stage_cold_end_temperature_K
    from simulator.condensation_routing import stage_key_for_stage

    designated_refusal: OverheadConfigurationError | None = None
    last_extrapolations: dict[str, Any] = {}
    last_warnings: list[str] = []
    # One list for every stage. A no-capture stage records its row
    # and the walk continues; the capturing stage's rows stay too.
    zero_limits: list[dict[str, Any]] = []
    for stage in stages:
        key = stage_key_for_stage(
            stage,
            include_collector_fallback=True,
        )
        temperature_K = _stage_cold_end_temperature_K(stage)
        extrapolations: dict[str, Any] = {}
        warnings: list[str] = []
        try:
            pressure = _crown_species_sink_pa(
                species,
                temperature_K,
                vapor_pressure_data=vapor_pressure_data,
                extrapolations=extrapolations,
                extrapolation_warnings=warnings,
                # Known 0.0 takes the crown exact-zero limit. None is
                # unavailable: the wall law refuses this species only.
                wall_pO2_Pa=wall_pO2_Pa,
                zero_limits=zero_limits,
            )
        except OverheadConfigurationError as exc:
            if _wall_saturation_refusal_reason(exc) == "wall_pO2_required":
                # Do not try a later stage and do not re-raise. The
                # hour keeps every other species.
                return (
                    0.0,
                    PUMPED_EXHAUST_STAGE_KEY,
                    {},
                    [],
                    zero_limits,
                    {
                        "species": species,
                        "chosen_stage_key": PUMPED_EXHAUST_STAGE_KEY,
                        "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
                    },
                )
            if designated_stage_key is not None and key == designated_stage_key:
                designated_refusal = exc
            continue
        if pressure is None:
            continue
        try:
            saturation_Pa = float(pressure)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(saturation_Pa) or saturation_Pa < 0.0:
            continue
        last_extrapolations = extrapolations
        last_warnings = warnings
        if saturation_Pa < equilibrium_Pa:
            return (
                saturation_Pa,
                key,
                extrapolations,
                warnings,
                zero_limits,
                None,
            )
    if designated_refusal is not None:
        raise designated_refusal
    return (
        0.0,
        PUMPED_EXHAUST_STAGE_KEY,
        last_extrapolations,
        last_warnings,
        zero_limits,
        None,
    )


class OverheadGasModel:
    """
    Calculates gas composition and flow conditions above the melt.

    Updates the OverheadGas state each simulation hour based on
    evaporation flux, caller-supplied atmosphere settings, pipe geometry,
    and an optional effective transport-capacity result.
    """

    DEFAULT_HEADSPACE_CONFIG = {
        # 0.5.3 Phase A1 (2026-05-28): default-on global flip. Hard-vacuum
        # P_ambient=0 is no longer the default — every campaign now sees the
        # finite-headspace backpressure floor (per docs-private/goal-finite-
        # headspace-2026-05-21.md Q1 pinned decision). Synthetic O2 floor from
        # melt.pO2_mbar is re-applied below in _update_finite_headspace so a
        # controlled-O2 recipe setpoint is preserved across the holdup-derived
        # partial-pressure overwrite.
        'enabled': True,  # dimensionless bool — finite-headspace model switch
        'volume_m3': None,  # m³ — finite headspace gas volume override
        'temperature_model': 'melt',  # unitless — headspace temperature model selector
        'temperature_offset_K': None,  # K — headspace temperature offset from melt
        'bleed_model': 'poiseuille',  # unitless — finite-headspace bleed model selector
        'conductance_kg_s': None,  # kg/s — finite-headspace bleed mass-flow override
        'conductance_kg_s_per_bar': None,  # deprecated compatibility alias; kg/s, not per-bar
        'downstream_pressure_bar': None,  # bar — downstream/reference pressure override
        'liner_temperature_C': DEFAULT_PIPE_TEMPERATURE_C,  # °C — default liner/pipe wall temperature
        'pipe_segment_temperatures_C': None,  # °C — per-pipe-segment wall temperature schedule
    }

    def __init__(
        self,
        headspace_config: Optional[Mapping] = None,
        condenser_geometry_config: Optional[Mapping] = None,
        *,
        degraded_path_engagement_recorder: Optional[Callable[..., None]] = None,
        species_formula_registry: Optional[Mapping[str, Any]] = None,
    ):
        # Pipe geometry (default for 1-tonne batch)
        self.initial_throat_area_m2 = DEFAULT_INITIAL_THROAT_AREA_M2  # m² — configurable throat cross-section
        self.pipe_diameter_m = self.throat_diameter_m  # m — throat-equivalent inner diameter
        self.pipe_length_m = 1.0         # m — crucible-to-first-condenser pipe length
        self.pipe_geometry_defaulted = True  # d-460: no declared lab pipe dimensions yet
        self.stage_area_ratios = dict(DEFAULT_CONDENSER_STAGE_AREA_RATIOS)  # dimensionless — stage area / throat area
        self.stage_area_ratio_provenance_by_stage = {
            stage: _stage_area_ratio_provenance_record(
                stage,
                source,
                ratio=DEFAULT_CONDENSER_STAGE_AREA_RATIOS[stage],
            )
            for stage, source in DEFAULT_CONDENSER_STAGE_AREA_RATIO_SOURCES.items()
        }
        self.stage_hydraulic_diameter_m: dict[str, float] = {}
        self._pipe_temperature_C = DEFAULT_PIPE_TEMPERATURE_C  # °C — active pipe/liner wall temperature
        self._liner_temperature_config: Any = DEFAULT_PIPE_TEMPERATURE_C  # °C or schedule — liner temperature config
        self._pipe_segment_temperature_config: Any = None  # °C or mapping — per-segment wall temperature config
        self._degraded_path_engagement_recorder = (
            degraded_path_engagement_recorder
        )
        self.species_formula_registry = species_formula_registry or {}
        self.configure_condenser_geometry(condenser_geometry_config or {})
        self.configure_headspace(headspace_config or {})

    def _record_pipe_m_avg_fallback_engagement(self) -> None:
        if self._degraded_path_engagement_recorder is not None:
            self._degraded_path_engagement_recorder(
                'pipe_m_avg_fallback',
                count=1,
            )

    @property
    def pipe_temperature_C(self) -> float:
        """Current liner temperature after applying the active recipe schedule."""

        return float(self._pipe_temperature_C)

    @pipe_temperature_C.setter
    def pipe_temperature_C(self, value: float) -> None:  # °C — requested pipe/liner wall temperature
        self._pipe_temperature_C = max(0.0, float(value))  # °C — clamped pipe/liner wall temperature
        self._liner_temperature_config = self._pipe_temperature_C  # °C — scalar liner temperature config
        self._pipe_segment_temperature_config = self._pipe_temperature_C  # °C — scalar segment temperature config

    @property
    def throat_diameter_m(self) -> float:
        """Diameter of a circular throat with ``initial_throat_area_m2``."""

        area = max(0.0, float(self.initial_throat_area_m2))  # m² — throat cross-section
        if area <= 0.0:
            return 0.0
        return math.sqrt(4.0 * area / math.pi)  # m — circular equivalent diameter

    def configure_condenser_geometry(self, config: Mapping) -> None:
        """Resolve throat area and per-stage area ratios from setpoints."""

        source = validate_condenser_geometry_config(config)
        throat_area = self._optional_positive_float(
            self._config_value(source.get('initial_throat_area_m2')),
            DEFAULT_INITIAL_THROAT_AREA_M2,
        )  # m² — user-exposed throat cross-section
        self.initial_throat_area_m2 = throat_area
        self.pipe_diameter_m = self.throat_diameter_m  # m — derived back-compat pipe diameter

        ratios = dict(DEFAULT_CONDENSER_STAGE_AREA_RATIOS)
        provenance = {
            stage: _stage_area_ratio_provenance_record(
                stage,
                DEFAULT_CONDENSER_STAGE_AREA_RATIO_SOURCES.get(stage),
                ratio=ratio,
            )
            for stage, ratio in ratios.items()
        }
        raw_ratios = source.get('stage_area_ratios', {})
        if isinstance(raw_ratios, Mapping):
            for raw_stage, raw_ratio in raw_ratios.items():
                stage = _stage_area_key(raw_stage)
                ratio = self._optional_positive_float(
                    self._config_value(raw_ratio),
                    ratios.get(stage, 1.0),
                )
                ratios[stage] = ratio
                default_ratio = DEFAULT_CONDENSER_STAGE_AREA_RATIOS.get(stage)
                if (
                    default_ratio is None
                    or not math.isclose(
                        ratio, default_ratio, rel_tol=1e-12, abs_tol=0.0)
                ):
                    provenance[stage] = _stage_area_ratio_provenance_record(
                        stage, None, ratio=ratio)
                elif stage not in provenance:
                    provenance[stage] = _stage_area_ratio_provenance_record(
                        stage, None, ratio=ratio)
                else:
                    provenance[stage] = dict(provenance[stage])
                    provenance[stage]['ratio'] = ratio
        raw_sources = source.get('stage_area_ratio_sources', {})
        if isinstance(raw_sources, Mapping):
            for raw_stage, raw_source in raw_sources.items():
                stage = _stage_area_key(raw_stage)
                provenance[stage] = _stage_area_ratio_provenance_record(
                    stage,
                    raw_source,
                    ratio=ratios.get(stage, 1.0),
                )
        self.stage_area_ratios = ratios
        self.stage_area_ratio_provenance_by_stage = provenance
        raw_diameters = source.get('stage_hydraulic_diameter_m') or {}
        diameters: dict[str, float] = {}
        if isinstance(raw_diameters, Mapping):
            for raw_stage, raw_diameter in raw_diameters.items():
                stage = _stage_area_key(raw_stage)
                diameters[stage] = _required_positive_finite_float(
                    raw_diameter,
                    'condenser_geometry.stage_hydraulic_diameter_m',
                )
        self.stage_hydraulic_diameter_m = diameters

    def stage_area_m2(self, stage: Any) -> float:
        """Physical area for a named condenser/volatiles stage."""

        key = _stage_area_key(stage)
        ratio = self.stage_area_ratios[key]
        return self.initial_throat_area_m2 * ratio  # m² — throat area × dimensionless ratio

    def stage_area_m2_by_stage(self) -> dict[str, float]:
        """All configured stage physical areas, keyed by stage label."""

        return {
            stage: self.stage_area_m2(stage)
            for stage in self.stage_area_ratios
        }

    def stage_area_geometry_provenance_notice(self) -> dict[str, Any]:
        """Provenance payload for stage-area geometry used by wall deposits."""

        records = {
            stage: dict(record)
            for stage, record in self.stage_area_ratio_provenance_by_stage.items()
        }
        status_bearing = {
            stage: record
            for stage, record in records.items()
            if str(record.get('output_status', '')).lower() == 'status_bearing'
            or str(record.get('status', '')).lower() in {'provisional', 'proxy'}
            or str(record.get('source_class', '')).lower() == 'engineering-default'
        }
        if not records:
            return {}
        return {
            'severity': 'warning' if status_bearing else 'info',
            'code': 'wall_deposit_surface_geometry_provenance',
            'source_class': (
                'engineering-default'
                if any(
                    str(record.get('source_class', '')).lower()
                    == 'engineering-default'
                    for record in status_bearing.values()
                )
                else 'configured_geometry'
            ),
            'status': 'provisional' if status_bearing else 'sourced',
            'output_status': (
                'status_bearing' if status_bearing else 'sourced_with_surface_proxy'
            ),
            'provisional': bool(status_bearing),
            'usage': [
                'stage_area_m2_by_stage',
                'PipeSegment.declared_area_m2',
                'PipeSegment.surface_area_m2',
                'wall_deposit_candidate_for_surface',
                'coating_lifespan',
            ],
            'stage_area_ratio_provenance_by_stage': records,
            'message': (
                'Condenser stage-area ratios include provisional/default '
                'geometry; wall-deposit and coating readouts are status-bearing '
                'until stage surface areas are certified.'
            ),
        }

    def configure_headspace(self, config: Mapping) -> None:
        merged = dict(self.DEFAULT_HEADSPACE_CONFIG)
        merged.update(dict(config or {}))
        enabled = merged.get('enabled', False)
        if not isinstance(enabled, bool):
            raise OverheadConfigurationError('headspace.enabled must be bool')
        self._finite_headspace_enabled = enabled  # dimensionless bool — finite-headspace switch
        self._headspace_volume_m3 = merged.get('volume_m3')  # m³ or None — finite headspace volume
        if self._headspace_volume_m3 is not None:
            self._headspace_volume_m3 = _required_positive_finite_float(
                self._headspace_volume_m3,
                'headspace.volume_m3',
            )
        self._temperature_model = str(merged.get('temperature_model') or 'melt')  # unitless — headspace temperature basis
        self._temperature_offset_K = merged.get('temperature_offset_K')  # K or None — headspace temperature offset
        self._bleed_model = str(merged.get('bleed_model') or 'poiseuille')  # unitless — bleed conductance model
        self._conductance_override = merged.get('conductance_kg_s')  # kg/s — finite-headspace bleed mass-flow override
        if self._conductance_override is None:
            self._conductance_override = merged.get('conductance_kg_s_per_bar')  # kg/s — deprecated compatibility alias
        self._downstream_pressure_override = merged.get('downstream_pressure_bar')  # bar or None — downstream pressure override
        self._liner_temperature_config = merged.get(  # °C or schedule — liner temperature config
            'liner_temperature_C',
            merged.get('pipe_temperature_C', DEFAULT_PIPE_TEMPERATURE_C),
        )
        self._pipe_segment_temperature_config = merged.get(  # °C or mapping — per-segment wall temperature config
            'pipe_segment_temperatures_C',
            self._liner_temperature_config,
        )
        self._pipe_temperature_C = self.resolve_pipe_temperature_C()  # °C — resolved active pipe/liner wall temperature

    def resolve_pipe_temperature_C(self, melt: Optional[MeltState] = None) -> float:
        """Resolve scalar or scheduled liner temperature for the current tick."""

        value = self._resolve_liner_temperature_value(  # °C — resolved liner wall temperature
            self._liner_temperature_config,
            melt,
        )
        self._pipe_temperature_C = max(0.0, float(value))  # °C — clamped pipe/liner wall temperature
        return self._pipe_temperature_C

    def resolve_pipe_segment_temperatures_C(
        self,
        segment_names: list[str] | tuple[str, ...],
        melt: Optional[MeltState] = None,
    ) -> dict[str, float]:
        """Resolve per-segment wall temperatures for the active recipe."""

        base_C = self.resolve_pipe_temperature_C(melt)  # °C — scalar fallback pipe/liner wall temperature
        config = self._pipe_segment_temperature_config  # °C or mapping — segment temperature config
        if config in (None, ''):
            return {str(name): base_C for name in segment_names}
        if isinstance(config, (int, float)) or not isinstance(config, Mapping):
            value = self._resolve_liner_temperature_value(config, melt)  # °C — scalar segment wall temperature
            return {str(name): max(0.0, float(value)) for name in segment_names}
        if 'segments' not in config:
            value = self._resolve_liner_temperature_value(config, melt)  # °C — mapping-derived wall temperature
            return {str(name): max(0.0, float(value)) for name in segment_names}

        default_config = config.get('default_C', base_C)  # °C or schedule — default segment temperature source
        default_C = self._resolve_liner_temperature_value(default_config, melt)  # °C — default segment wall temperature
        segments = config.get('segments', {}) or {}  # °C mapping — per-segment wall temperature configs
        if not isinstance(segments, Mapping):
            segments = {}  # °C mapping — empty per-segment wall temperature configs

        resolved: dict[str, float] = {}  # °C by segment — resolved wall temperatures
        for raw_name in segment_names:
            name = str(raw_name)
            segment_config = segments.get(name)  # °C or schedule — segment wall temperature source
            if segment_config is None:
                resolved[name] = max(0.0, float(default_C))  # °C — default segment wall temperature
            else:
                resolved[name] = max(  # °C — resolved segment wall temperature
                    0.0,
                    float(self._resolve_liner_temperature_value(
                        segment_config, melt)),
                )
        return resolved

    def _transport_geometry(self):
        return {
            'initial_throat_area_m2': self.initial_throat_area_m2,  # m² — user-configured throat cross-section
            'throat_diameter_m': self.pipe_diameter_m,  # m — circular-equivalent throat diameter
            'stage_area_m2_by_stage': self.stage_area_m2_by_stage(),  # m² by stage — throat area × ratio
            'stage_hydraulic_diameter_m_by_stage': dict(
                self.stage_hydraulic_diameter_m
            ),  # m by stage — capture-law gas-side length; not the throat
            'stage_area_geometry_provenance_notice': (
                self.stage_area_geometry_provenance_notice()
            ),
        }

    def estimate_transport_state(
        self,
        evap_flux: EvaporationFlux,
        melt: MeltState,
        p_downstream_bar: Optional[float] = None,
        effective_transport_capacity: Optional[EffectiveTransportCapacity] = None,
    ) -> dict[str, float]:
        """Estimate pipe pressure/capacity with the existing Poiseuille model."""

        conductance_temperature_C = _required_finite_float(
            melt.temperature_C,
            'melt.temperature_C',
        )  # °C — gas temperature used for pipe conductance
        if conductance_temperature_C + CELSIUS_TO_KELVIN_OFFSET <= 0.0:
            raise OverheadConfigurationError(
                'melt.temperature_C must be above absolute zero'
            )
        total_evap_kg_hr = _required_finite_nonnegative_float(
            evap_flux.total_kg_hr,
            'evap_flux.total_kg_hr',
        )  # kg/hr — total evaporation mass flow
        allowed_pressure_mbar = _required_finite_nonnegative_float(
            melt.p_total_mbar,
            'melt.p_total_mbar',
        )  # mbar — caller-supplied total-pressure ceiling
        pipe_temperature_C = self.resolve_pipe_temperature_C(melt)  # °C — active pipe/liner wall temperature
        allowed_pressure_Pa = max(allowed_pressure_mbar * 100.0, 1.0)  # Pa — allowed upstream pressure; mbar -> Pa with 1 Pa floor
        controlled_flow = effective_transport_capacity is not None
        downstream_pressure_Pa = (
            _required_finite_nonnegative_float(
                effective_transport_capacity.downstream_pressure_bar,
                'effective_transport_capacity.downstream_pressure_bar',
            ) * PA_PER_BAR
            if controlled_flow
            else self._resolve_downstream_pressure(melt, p_downstream_bar) * PA_PER_BAR
        )  # Pa — derived or explicit downstream/reference pressure; bar -> Pa
        # Preserve the existing gas-transport path: Poiseuille conductance has
        # historically used melt/gas temperature. The liner trajectory controls
        # wall deposition and Kn diagnostics without changing evaporation totals.
        # 0.5.4 W7 (CW5): pass the live evap-flux mixture so the
        # ideal-gas density in ``_pipe_conductance`` uses the actual
        # mole-weighted M_avg (~0.023-0.046 kg/mol across a recipe)
        # rather than the legacy 0.040 hardcoded magic number.
        # ``evap_flux.species_kg_hr`` is the steady-state pipe
        # composition; the time unit cancels in the mole-fraction
        # weighting.
        if controlled_flow:
            pipe_conductance_kg_hr = _required_finite_nonnegative_float(
                effective_transport_capacity.effective_capacity_kg_hr,
                'effective_transport_capacity.effective_capacity_kg_hr',
            )
            conductance = pipe_conductance_kg_hr / 3600.0
            vapor_pressure_mbar = effective_transport_capacity.upstream_pressure_bar * 1000.0
        else:
            conductance = self._pipe_conductance(  # kg/s — pipe mass-flow capacity at allowed upstream/downstream pressures
                allowed_pressure_Pa,
                conductance_temperature_C,
                p_downstream_Pa=downstream_pressure_Pa,
                species_kg_for_M_avg=evap_flux.species_kg_hr,  # kg/hr by species — composition basis for M_avg
            )
            pipe_conductance_kg_hr = conductance * 3600.0  # kg/hr — capacity at allowed pressure; kg/s -> kg/hr
        if not controlled_flow and conductance > 0.0:
            vapor_pressure_mbar = self._vapor_pressure_mbar_from_flux(  # mbar — steady-state throughput pressure, sqrt(Poiseuille balance)
                total_evap_kg_hr / 3600.0,  # kg/s — evaporation mass flow
                conductance_temperature_C,
                p_downstream_bar=downstream_pressure_Pa / PA_PER_BAR,
                species_kg_for_M_avg=evap_flux.species_kg_hr,
            )
        elif not controlled_flow:
            # Premise: zero forward conductance is a closed-line condition,
            # not zero vapor pressure; evolved gas fills the upstream volume
            # until the allowed headspace pressure is reached and backpressure
            # suppresses the next tick's net HKL source.  Algebra is the closed
            # boundary P_vapor=P_up.  Unit check: Pa/100=mbar.  Limits: any
            # positive conductance uses the Poiseuille inversion above; at
            # P_down->P_up this full-upstream state makes the following live
            # flux (and therefore saturation) recover instead of relatching.
            vapor_pressure_mbar = allowed_pressure_Pa / 100.0
        pressure_mbar = max(vapor_pressure_mbar, allowed_pressure_mbar)  # mbar — reported total overhead pressure
        if controlled_flow:
            pipe_capacity_used_pct = (
                effective_transport_capacity.saturation * 100.0
            )
        elif total_evap_kg_hr <= 0.0:
            pipe_capacity_used_pct = 0.0
        elif pipe_conductance_kg_hr > 0.0:
            pipe_capacity_used_pct = (
                total_evap_kg_hr / pipe_conductance_kg_hr * 100.0
            )  # percent — load / capacity at allowed upstream pressure
        else:
            pipe_capacity_used_pct = math.inf
        # Premise: PIPE-1 mass flow is C * max(P_up^2 - P_down^2, 0) with C
        # independent of pressure. The value below is that capacity at the
        # allowed upstream pressure (the p_mean_Pa compatibility key in this
        # dict) and the resolved downstream pressure.
        # Algebra: treating the arithmetic mean as if it were P_up, with
        # P_down=0, substitutes P_up/2 and yields C*(P_up/2)^2 = C*P_up^2/4.
        # Unit check: C is kg/(s·Pa^2); times Pa^2 is kg/s. The number is a
        # mass-flow capacity, not a per-pressure coefficient (the
        # conductance_kg_s_per_bar alias is the same kg/s value).
        # Sanity: vacuum downstream, default geometry, 1500 °C, P_up=1000 Pa
        # vs 500 Pa returns exactly 4x.
        return {
            'pipe_temperature_C': pipe_temperature_C,  # °C — active pipe/liner wall temperature
            'conductance_temperature_C': conductance_temperature_C,  # °C — gas temperature used for conductance
            'p_mean_Pa': allowed_pressure_Pa,  # Pa — compatibility field; allowed upstream pressure
            **self._transport_geometry(),
            'conductance_kg_s': conductance,  # kg/s — PIPE-1 capacity at allowed upstream and downstream pressures, not at the arithmetic mean
            'conductance_kg_s_per_bar': conductance,  # kg/s — deprecated compatibility alias; not per-bar
            'pipe_conductance_kg_hr': pipe_conductance_kg_hr,  # kg/hr — pipe mass-flow capacity
            'pipe_capacity_used_pct': pipe_capacity_used_pct,  # percent — capacity used
            'vapor_pressure_mbar': vapor_pressure_mbar,  # mbar — steady-state vapor partial pressure
            'pressure_mbar': pressure_mbar,  # mbar — reported total overhead pressure
            'p_downstream_bar': downstream_pressure_Pa / PA_PER_BAR,
            'transport_binding_cause': (
                effective_transport_capacity.binding_cause
                if controlled_flow
                else 'pipe'
            ),
        }

    def controlled_o2_transport_capacity(
        self,
        evap_flux: EvaporationFlux,
        melt: MeltState,
        *,
        cold_train_capacity,
        retained_holdup_kg: float = 0.0,
        dt_hr: float = 1.0,
    ) -> Optional[EffectiveTransportCapacity]:
        """Return the one-tick flow boundary for controlled-pO2 operation."""

        if self._downstream_pressure_override is not None:
            return None
        if getattr(melt.atmosphere, 'name', '') not in {
            'CONTROLLED_O2',
            'CONTROLLED_O2_FLOW',
            'O2_BACKPRESSURE',
        }:
            return None
        allowed_pressure_Pa = max(float(melt.p_total_mbar) * 100.0, 1.0)
        pipe_capacity_kg_hr = (
            max(0.0, float(self._conductance_override)) * 3600.0
            if self._conductance_override is not None
            else self._pipe_conductance(
                allowed_pressure_Pa,
                float(melt.temperature_C),
                p_downstream_Pa=0.0,
                species_kg_for_M_avg=evap_flux.species_kg_hr,
            ) * 3600.0
        )
        from simulator.thermal_train import FiniteCapacity, NoColdTrain

        equipment_capacity = (
            cold_train_capacity.value_kg_hr
            if isinstance(cold_train_capacity, FiniteCapacity)
            else None
        )
        equipment_capacity_required = not (
            isinstance(cold_train_capacity, NoColdTrain)
            and cold_train_capacity.reason == "runtime_enforcement_disabled"
        )
        return controlled_flow_capacity(
            pipe_capacity_kg_hr=pipe_capacity_kg_hr,
            equipment_capacity_kg_hr=equipment_capacity,
            evolved_flux_kg_hr=evap_flux.total_kg_hr,
            retained_holdup_kg=retained_holdup_kg,
            dt_hr=dt_hr,
            equipment_capacity_required=equipment_capacity_required,
            upstream_pressure_bar=allowed_pressure_Pa / PA_PER_BAR,
        )

    def _resolve_liner_temperature_value(
        self,
        config: Any,
        melt: Optional[MeltState],
    ) -> float:
        if is_declared_real_scalar(config) and isinstance(config, (int, float)):
            return float(config)
        if not isinstance(config, Mapping):
            return DEFAULT_PIPE_TEMPERATURE_C

        default_C = self._optional_float(  # °C — default liner wall temperature
            config.get('default_C'),
            DEFAULT_PIPE_TEMPERATURE_C,
        )
        schedule = config.get('schedule', ())  # unitless sequence — liner temperature schedule
        if isinstance(schedule, Mapping):
            schedule = schedule.get('segments', ())  # unitless sequence — segment schedule entries
        if not isinstance(schedule, (list, tuple)):
            return default_C

        campaign_name = ''
        campaign_hour = 0.0  # hr — campaign-relative time
        absolute_hour = 0.0  # hr — absolute simulation time
        if melt is not None:
            campaign = getattr(melt, 'campaign', None)
            campaign_name = str(getattr(campaign, 'name', campaign) or '')
            campaign_hour = self._optional_float(  # hr — campaign-relative time
                getattr(melt, 'campaign_hour', 0.0), 0.0)
            absolute_hour = self._optional_float(getattr(melt, 'hour', 0.0), 0.0)  # hr — absolute simulation time

        selected = None
        for segment in schedule:
            if not isinstance(segment, Mapping):
                continue
            if not self._campaign_matches(segment.get('campaign'), campaign_name):
                continue
            hour_basis = str(segment.get('hour_basis') or 'campaign')
            hour = absolute_hour if hour_basis == 'absolute' else campaign_hour  # hr — selected schedule time basis
            start_hour = self._optional_float(  # hr — segment start time
                segment.get('from_campaign_hour', segment.get('start_hour')),
                0.0,
            )
            end_raw = segment.get('to_campaign_hour', segment.get('end_hour'))
            end_hour = None if end_raw is None else self._optional_float(end_raw, 0.0)  # hr or None — segment end time
            if hour < start_hour:
                continue
            if end_hour is not None and hour > end_hour:
                selected = segment
                continue
            return self._interpolate_liner_segment(segment, hour, start_hour, end_hour)

        if isinstance(selected, Mapping):
            return self._optional_float(
                selected.get('end_C', selected.get('start_C')),
                default_C,
            )
        return default_C

    @staticmethod
    def _optional_float(value: Any, default: float) -> float:
        try:
            if not is_declared_real_scalar(value, allow_numeric_str=True):
                raise TypeError
            result = float(value)
        except (TypeError, ValueError):
            return float(default)
        if not math.isfinite(result):
            return float(default)
        return result

    @staticmethod
    def _config_value(value: Any) -> Any:
        if isinstance(value, Mapping) and 'value' in value:
            return value.get('value')
        return value

    @classmethod
    def _optional_positive_float(cls, value: Any, default: float) -> float:
        result = cls._optional_float(value, default)
        if result <= 0.0:
            return float(default)
        return result

    @staticmethod
    def _campaign_matches(configured: Any, campaign_name: str) -> bool:
        aliases = {
            'C2A': {'C2A', 'C2A_continuous'},
            'C2A_STAGED': {'C2A_STAGED', 'C2A_staged'},
            'C3_K': {'C3_K', 'C3'},
            'C3_NA': {'C3_NA', 'C3'},
        }
        campaign_names = aliases.get(campaign_name, {campaign_name})
        if configured in (None, '', '*'):
            return True
        if isinstance(configured, str):
            return configured in campaign_names
        if isinstance(configured, (list, tuple, set)):
            return bool(campaign_names & {str(item) for item in configured})
        return False

    def _interpolate_liner_segment(
        self,
        segment: Mapping,
        hour: float,  # hr — schedule time on selected basis
        start_hour: float,  # hr — segment start time
        end_hour: Optional[float],  # hr or None — segment end time
    ) -> float:
        start_C = self._optional_float(  # °C — segment start wall temperature
            segment.get('start_C', segment.get('temperature_C')),
            DEFAULT_PIPE_TEMPERATURE_C,
        )
        end_C = self._optional_float(segment.get('end_C'), start_C)  # °C — segment end wall temperature
        if end_hour is None or end_hour <= start_hour:
            return end_C
        fraction = max(0.0, min(1.0, (hour - start_hour) / (end_hour - start_hour)))  # dimensionless — interpolation fraction
        return start_C + (end_C - start_C) * fraction

    def _stored_wall_oxygen_report_mbar(
        self,
        melt: MeltState,
        overhead_holdup_mol: Mapping[str, float] | None,
    ) -> float | None:
        """Stored wall partial in mbar, or None when the cover is unavailable.

        A locked hour keeps the value the sinks used. An unlocked
        direct ``update`` prices the same headspace stock from the
        holdup argument.
        """

        if getattr(melt, "_hour_wall_oxygen_locked", False):
            partial = read_hour_wall_oxygen_partial_Pa(melt)
        else:
            partial = store_hour_wall_oxygen_partial_Pa(
                melt,
                overhead_holdup_mol,
                host=getattr(self, "_wall_oxygen_host", None),
            )
        if partial is None:
            return None
        return float(partial) / 100.0

    def update(self, evap_flux: EvaporationFlux,
               melt: MeltState,
               train: CondensationTrain,
               actual_O2_kg_hr: float = 0.0,  # kg/hr — melt/offgas O2 mass flow
               actual_O2_mol_hr: Optional[float] = None,  # mol/hr — melt/offgas O2 molar flow
               mre_anode_O2_mol_hr: float = 0.0,  # mol/hr — MRE anode O2 flow
               overhead_holdup_mol: Optional[Mapping[str, float]] = None,  # mol by species — finite-headspace gas holdup
               existing_gas: Optional[OverheadGas] = None,
               headspace_volume_m3: Optional[float] = None,  # m³ — explicit finite headspace volume
               p_downstream_bar: Optional[float] = None,  # bar — explicit downstream/reference pressure
               bleed_conductance_kg_s: Optional[float] = None,  # kg/s — explicit bleed mass-flow capacity
               bleed_conductance_kg_s_per_bar: Optional[float] = None,  # deprecated compatibility alias; kg/s, not per-bar
               cold_train_capacity=None,
               transport_inlet_kg_hr: Optional[float] = None,
               transport_inlet_flux: Optional[EvaporationFlux] = None,
               effective_transport_capacity: Optional[EffectiveTransportCapacity] = None,
               ) -> OverheadGas:
        """
        Calculate overhead gas state for this hour.

        Args:
            evap_flux:     Current evaporation rates from the melt
            melt:          Current melt state (T, atmosphere, pO₂)
            train:         Legacy compatibility argument; not read. The caller
                           supplies the routed residual as ``evap_flux``.
            actual_O2_kg_hr: Melt/offgas O₂ produced this hour, kg.
            actual_O2_mol_hr: Same melt/offgas O₂ flow in mol/hr. If omitted,
                              it is projected from kg.
            mre_anode_O2_mol_hr: MRE anode O₂ flow in mol/hr. Recorded as a
                                 separate source bin and not counted as
                                 turbine throughput.
            transport_inlet_kg_hr: Full evolved mass flux entering the upstream
                                   transport duct. ``evap_flux`` remains the
                                   post-condensation composition basis.
            transport_inlet_flux: Full evolved species flux entering the
                                  upstream transport duct. Supplies the mixture
                                  basis for conductance and backpressure.
            cold_train_capacity: Legacy compatibility argument; not read.

        Returns:
            Updated OverheadGas with pressure, flow, and feedback data
        """
        gas = existing_gas if existing_gas is not None else OverheadGas()
        self._reset_gas(gas)
        O2_flow_kg_hr = max(0.0, actual_O2_kg_hr)
        O2_flow_mol_hr = (
            max(0.0, float(actual_O2_mol_hr))
            if actual_O2_mol_hr is not None
            else O2_flow_kg_hr / O2_KG_PER_MOL
        )
        gas.melt_offgas_O2_mol_hr = O2_flow_mol_hr
        gas.mre_anode_O2_mol_hr = max(0.0, float(mre_anode_O2_mol_hr))

        # Total evaporation rate → pressure buildup
        total_evap_kg_hr = evap_flux.total_kg_hr  # kg/hr — total evaporation mass flow

        # ── Pipe conductance limit ──────────────────────── [PIPE-1]
        upstream_flux = (
            transport_inlet_flux
            if transport_inlet_flux is not None
            else evap_flux
        )
        transport_state = self.estimate_transport_state(
            upstream_flux,
            melt,
            p_downstream_bar=p_downstream_bar,
            effective_transport_capacity=effective_transport_capacity,
        )  # mixed units — pipe transport state
        conductance = transport_state['conductance_kg_s']  # kg/s — pipe mass-flow capacity
        gas.pipe_conductance_kg_hr = transport_state['pipe_conductance_kg_hr']  # kg/hr — pipe mass-flow capacity
        gas.initial_throat_area_m2 = transport_state['initial_throat_area_m2']  # m² — user-configured throat cross-section
        gas.throat_diameter_m = transport_state['throat_diameter_m']  # m — circular-equivalent throat diameter
        gas.stage_area_m2_by_stage = dict(transport_state['stage_area_m2_by_stage'])  # m² by stage — throat area × ratio
        gas.stage_area_geometry_provenance_notice = dict(
            transport_state['stage_area_geometry_provenance_notice'])
        finite_conductance = self._resolve_bleed_conductance(  # kg/s — finite-headspace bleed mass-flow capacity
            conductance,
            bleed_conductance_kg_s
            if bleed_conductance_kg_s is not None
            else bleed_conductance_kg_s_per_bar,
        )
        gas.bleed_conductance_kg_s = finite_conductance  # kg/s — finite-headspace bleed mass-flow capacity
        gas.bleed_conductance_kg_s_per_bar = finite_conductance  # kg/s — deprecated compatibility alias
        if effective_transport_capacity is None:
            inlet_load_kg_hr = (
                max(0.0, float(transport_inlet_kg_hr))
                if transport_inlet_kg_hr is not None
                else max(0.0, float(upstream_flux.total_kg_hr))
            )
            pipe_capacity_kg_hr = transport_state['pipe_conductance_kg_hr']
            if inlet_load_kg_hr <= 0.0:
                transport_state['pipe_capacity_used_pct'] = 0.0
            elif pipe_capacity_kg_hr > 0.0:
                transport_state['pipe_capacity_used_pct'] = (
                    inlet_load_kg_hr / pipe_capacity_kg_hr * 100.0
                )
            else:
                transport_state['pipe_capacity_used_pct'] = math.inf
        gas.p_downstream_bar = transport_state['p_downstream_bar']
        gas.headspace_volume_m3 = self._resolve_headspace_volume(  # m³ — finite headspace volume
            headspace_volume_m3)
        gas.headspace_temperature_K = self._headspace_temperature_K(melt)  # K — finite headspace gas temperature

        # ── Transport saturation ────────────────────────── [LOOP-3]
        # How much of the pipe capacity is being used.
        # >100% means evaporation exceeds transport → triggers ΔT/dt throttle.
        gas.transport_saturation_pct = transport_state['pipe_capacity_used_pct']  # percent — pipe capacity used
        gas.transport_binding_cause = transport_state['transport_binding_cause']

        gas.evap_exceeds_transport = gas.transport_saturation_pct > 100.0  # dimensionless bool — transport over-capacity flag

        if self._finite_headspace_enabled:
            self._update_finite_headspace(
                gas,
                melt,
                overhead_holdup_mol or {},
                actual_O2_kg_hr=actual_O2_kg_hr,  # kg/hr — melt/offgas O2 mass flow
                actual_O2_mol_hr=actual_O2_mol_hr,  # mol/hr — melt/offgas O2 molar flow
                mre_anode_O2_mol_hr=mre_anode_O2_mol_hr,  # mol/hr — MRE anode O2 flow
            )
            return gas

        # ── Overhead pressure ───────────────────────────────────────
        # Premise: the shared pipe law is F=C₀(P_up²-P_down²), where
        # C₀ has units kg/(s·Pa²). Algebra gives
        # P_vapor=sqrt(F/C₀+P_down²). Against vacuum, if F_allowed is the
        # capacity evaluated at P_allowed, then
        # P_vapor/P_allowed=sqrt(F/F_allowed), not F/F_allowed. Unit check:
        # (kg/s)/(kg/(s·Pa²))=Pa². Sanity: 25% of vacuum capacity requires
        # 50% of the allowed pressure; full capacity requires 100%.
        # Total pressure may include a non-condensable background gas
        # such as Mars CO2; product partial pressures should not inherit
        # that background pressure.
        # The transport duct is upstream of the condensation train, while the
        # reported product gas is downstream. Conductance/backpressure therefore
        # use ``upstream_flux`` above; serialized partials keep the residual flux
        # and its residual pressure scale so capture is not reported as product.
        report_transport_state = (
            transport_state
            if upstream_flux is evap_flux
            else self.estimate_transport_state(
                evap_flux,
                melt,
                p_downstream_bar=p_downstream_bar,
                effective_transport_capacity=effective_transport_capacity,
            )
        )
        vapor_pressure_mbar = report_transport_state['vapor_pressure_mbar']  # mbar (nominal) — downstream proxy pressure
        gas.pressure_mbar = report_transport_state['pressure_mbar']  # mbar — reported downstream total pressure

        # ── Product partial pressures (proportional to molar flow) ──
        # Premise: ideal-gas partial pressure follows mole fraction. Algebra:
        # ṅ_i=ṁ_i/M_i, y_i=ṅ_i/Σṅ, and p_i=y_i*P_vapor. Unit check:
        # (kg/hr)/(kg/mol)=mol/hr and y_i is dimensionless. Sanity: equal
        # 1 kg/hr Fe and O2 flows give p_Fe/p_O2=M_O2/M_Fe≈0.573, not 1.
        if total_evap_kg_hr > 0:
            gas.composition.update(self.species_partial_pressures(
                evap_flux,
                vapor_pressure_mbar,
                self.species_formula_registry,
            ))

        # Controlled/background atmosphere partial pressures.
        atmosphere_name = getattr(melt.atmosphere, 'name', '')
        if atmosphere_name in {
            'CONTROLLED_O2',
            'CONTROLLED_O2_FLOW',
            'O2_BACKPRESSURE',
        }:
            # The stored max, not a floor at pO2_mbar alone. A committed
            # share above the setpoint raises this report. None does not
            # invent a partial.
            reported_o2_mbar = self._stored_wall_oxygen_report_mbar(
                melt, overhead_holdup_mol,
            )
            if reported_o2_mbar is not None:
                gas.composition['O2'] = max(
                    gas.composition.get('O2', 0.0), reported_o2_mbar,
                )

        if atmosphere_name == 'CO2_BACKPRESSURE' and melt.p_total_mbar > 0:
            for species, partial_mbar in cover_gas_partial_pressures(
                melt.ambient_atmosphere, melt.p_total_mbar,
            ).items():
                gas.composition[species] = max(gas.composition.get(species, 0.0), partial_mbar)
        elif atmosphere_name in {'PN2_SWEEP', 'ARGON_FLOW'} and melt.p_total_mbar > 0:
            gas.pressure_mbar = max(gas.pressure_mbar, melt.p_total_mbar)  # mbar — inert-sweep total pressure floor
            # Kr audit 2026-07-25: key the sweep balance partial off the
            # STAMPED carrier, not literal 'N2' — a Kr carrier previously
            # got a phantom full-magnitude N2 partial alongside its real
            # Kr partial (double-counted buffer in flue partials and the
            # thermal-train Kn mixture).
            _sweep_key = (
                getattr(melt, 'background_gas_species', '')
                or ('Ar' if atmosphere_name == 'ARGON_FLOW' else 'N2')
            )
            gas.composition[_sweep_key] = max(
                gas.composition.get(_sweep_key, 0.0),
                max(0.0, melt.p_total_mbar - melt.pO2_mbar))  # mbar — sweep balance partial pressure
        elif atmosphere_name in {
            'CONTROLLED_O2',
            'CONTROLLED_O2_FLOW',
            'O2_BACKPRESSURE',
        } and melt.p_total_mbar > 0:
            gas.pressure_mbar = max(gas.pressure_mbar, melt.p_total_mbar)  # mbar — controlled total pressure floor
            # None pO2 is an unavailable cover. Do not float it into the
            # background share. The stored composition floor above already
            # refused to invent an O2 partial.
            if melt.pO2_mbar is not None:
                background_species = str(
                    getattr(melt, 'background_gas_species', '') or '').strip()
                if background_species and background_species.upper() != 'O2':
                    background_fraction = float(  # dimensionless — background gas mole fraction
                        getattr(melt, 'background_gas_mole_fraction', 1.0) or 0.0)
                    gas.composition[background_species] = max(  # mbar — background gas partial pressure
                        gas.composition.get(background_species, 0.0),
                        controlled_background_partial_pressure(
                            melt.p_total_mbar, melt.pO2_mbar, background_fraction,
                        ),  # mbar — background gas partial pressure share
                    )

        partial_pressure_sum_mbar = sum(  # mbar — sum of nonnegative reported partial pressures
            max(0.0, float(partial_pressure))
            for partial_pressure in gas.composition.values()
        )
        # F-113 derivation:
        # premise: after controlled/background floors are added, reported
        # partial pressures are additive components of the same gas state.
        # algebra: P_total >= Σ_i p_i.
        # unit check: every p_i and P_total here is mbar.
        # sanity: when floors add nothing, this is a no-op; when floors would
        # exceed the prior max-floor total, the total rises instead of
        # advertising an impossible sum(partials) > total state.
        gas.pressure_mbar = max(gas.pressure_mbar, partial_pressure_sum_mbar)

        return gas

    @staticmethod
    def species_partial_pressures(
        evap_flux: EvaporationFlux,
        vapor_pressure_mbar: float,
        species_formula_registry: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, float]:
        """Project a species mass-flow mixture onto mole-fraction partials."""
        total_evap_kg_hr = max(0.0, float(evap_flux.total_kg_hr))
        if total_evap_kg_hr <= 0.0:
            return {}
        molar_flow_by_species: dict[str, float] = {}
        for species, rate in evap_flux.species_kg_hr.items():
            # Premise: gas mole fraction is n_i/sum(n), with
            # n_dot_i=m_dot_i/M_i.  Catalog-generated carrier ids therefore
            # must resolve M_i through the same formula registry as the ledger,
            # not disappear when absent from the legacy constant. Units:
            # (kg/hr)/(kg/mol)=mol/hr; p_i=y_i*P remains mbar. Sanity: legacy
            # species still resolve from MOLAR_MASS, while pure TiO gives y=1.
            molar_mass_g_mol = _species_molar_mass_g_mol(
                species, species_formula_registry
            )
            if molar_mass_g_mol is None or molar_mass_g_mol <= 0.0:
                continue
            molar_flow_by_species[species] = max(0.0, float(rate)) / (
                molar_mass_g_mol / 1000.0
            )
        total_molar_flow = sum(molar_flow_by_species.values())
        # F-316: y_i = n_dot_i / sum(n_dot), p_i = y_i P_vapor. Mass rates
        # become mol/hr through kg/(kg/mol); unknown-only mixtures retain the
        # legacy mass-fraction fallback instead of losing pressure entirely.
        if total_molar_flow > 0.0:
            return {
                species: molar_flow / total_molar_flow * vapor_pressure_mbar
                for species, molar_flow in molar_flow_by_species.items()
            }
        return {
            species: max(0.0, float(rate)) / total_evap_kg_hr
            * vapor_pressure_mbar
            for species, rate in evap_flux.species_kg_hr.items()
        }

    @staticmethod
    def surface_cover_partials_Pa(melt: MeltState) -> dict[str, float]:
        """Return only declared gas-cover partials above the melt."""
        atmosphere = getattr(getattr(melt, 'atmosphere', None), 'name', '')
        p_total_Pa = max(
            0.0, float(getattr(melt, 'p_total_mbar', 0.0) or 0.0)
        ) * 100.0
        p_o2_Pa = max(
            0.0, float(getattr(melt, 'pO2_mbar', 0.0) or 0.0)
        ) * 100.0
        if atmosphere in {
            'CONTROLLED_O2', 'CONTROLLED_O2_FLOW', 'O2_BACKPRESSURE',
        }:
            result = {'O2': p_o2_Pa} if p_o2_Pa > 0.0 else {}
            background_species = str(
                getattr(melt, 'background_gas_species', '') or ''
            ).strip()
            if background_species and background_species.upper() != 'O2':
                background_Pa = controlled_background_partial_pressure(
                    p_total_Pa,
                    p_o2_Pa,
                    float(
                        getattr(melt, 'background_gas_mole_fraction', 1.0)
                        or 0.0
                    ),
                )
                if background_Pa > 0.0:
                    result[background_species] = background_Pa
            return result
        if atmosphere in {'PN2_SWEEP', 'ARGON_FLOW'}:
            default_carrier = 'N2' if atmosphere == 'PN2_SWEEP' else 'Ar'
            carrier = str(
                getattr(melt, 'background_gas_species', '') or default_carrier
            )
            background_Pa = max(0.0, p_total_Pa - p_o2_Pa)
            result = {carrier: background_Pa} if background_Pa > 0.0 else {}
            if p_o2_Pa > 0.0:
                result['O2'] = p_o2_Pa
            return result
        if atmosphere == 'CO2_BACKPRESSURE':
            return {
                species: pressure * 100.0
                for species, pressure in cover_gas_partial_pressures(
                    str(getattr(melt, 'ambient_atmosphere', 'CO2')),
                    float(getattr(melt, 'p_total_mbar', 0.0) or 0.0),
                ).items()
                if pressure > 0.0
            }
        return {}

    @staticmethod
    def _resolve_surface_carrier_flow(
        melt: MeltState,
        carrier_molar_flow_mol_s: float | None,
    ) -> tuple[float | None, bool]:
        defaulted = False
        if (
            carrier_molar_flow_mol_s is None
            and getattr(getattr(melt, 'atmosphere', None), 'name', '')
            == 'PN2_SWEEP'
        ):
            carrier_molar_flow_mol_s = (
                DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S
            )
            defaulted = True
        return carrier_molar_flow_mol_s, defaulted

    @staticmethod
    def _surface_inlet_oxygen_flow_mol_s(
        cover_partials_Pa: Mapping[str, float],
        carrier_molar_flow_mol_s: float,
        carrier_gas: str,
    ) -> float:
        """Return commanded O2 as the inlet flow paired with the carrier."""
        carrier_flow = float(carrier_molar_flow_mol_s)
        carrier_pressure = float(
            cover_partials_Pa.get(carrier_gas, 0.0) or 0.0
        )
        oxygen_pressure = float(cover_partials_Pa.get('O2', 0.0) or 0.0)
        if any(
            not math.isfinite(value) or value < 0.0
            for value in (carrier_flow, carrier_pressure, oxygen_pressure)
        ):
            raise OverheadConfigurationError(
                'carrier inlet oxygen inputs must be finite and nonnegative'
            )
        if carrier_flow <= 0.0:
            return 0.0
        if carrier_pressure <= 0.0:
            raise OverheadConfigurationError(
                'positive carrier flow requires positive cover pressure'
            )
        # Premise: the sweep flow is the N2 feed, so its O2 feed is
        # n_O2,in = n_sweep * pO2,in / pN2,in. The pressure ratio is
        # dimensionless and the result is mol/s. Sanity: 0.01 mol/s at
        # 1/10 mbar gives 0.001 mol/s, or 3.6 mol/h. Mix this flow with
        # coproduct O2 in the common denominator; a pressure max would
        # discard the inlet flow whenever coproduct O2 is larger.
        return carrier_flow * oxygen_pressure / carrier_pressure

    def surface_balance_full_partials(
        self,
        melt: MeltState,
        cover_partials_Pa: Mapping[str, float],
        source_partials_Pa: Mapping[str, float],
        *,
        carrier_gas: str | None = None,
        carrier_molar_flow_mol_s: float | None = None,
        carrier_partial_pressure_Pa: float | None = None,
    ) -> dict[str, float]:
        """Compose the physical surface vector from cover and balance shares."""
        carrier_flow, _defaulted = self._resolve_surface_carrier_flow(
            melt, carrier_molar_flow_mol_s
        )
        sources = {
            str(species): max(0.0, float(pressure))
            for species, pressure in source_partials_Pa.items()
            if math.isfinite(float(pressure)) and float(pressure) > 0.0
        }
        if carrier_flow is None or carrier_flow <= 0.0:
            result = {
                str(species): max(0.0, float(pressure))
                for species, pressure in cover_partials_Pa.items()
                if math.isfinite(float(pressure)) and float(pressure) > 0.0
            }
            for species, pressure in sources.items():
                result[species] = result.get(species, 0.0) + pressure
            return result

        atmosphere = getattr(getattr(melt, 'atmosphere', None), 'name', '')
        default_carrier = 'N2' if atmosphere == 'PN2_SWEEP' else 'Ar'
        carrier_species = str(
            carrier_gas
            or getattr(melt, 'background_gas_species', '')
            or default_carrier
        )
        cover_total_Pa = sum(
            max(0.0, float(pressure))
            for pressure in cover_partials_Pa.values()
        )
        carrier_pressure = (
            max(0.0, float(carrier_partial_pressure_Pa))
            if carrier_partial_pressure_Pa is not None
            else max(0.0, cover_total_Pa - sum(sources.values()))
        )
        result = {carrier_species: carrier_pressure}
        for species, pressure in sources.items():
            result[species] = result.get(species, 0.0) + pressure
        return result

    @staticmethod
    def surface_balance_closed_form_partial_Pa(
        *,
        surface_conductance_mol_s_Pa: float,
        escape_conductance_mol_s_Pa: float,
        equilibrium_pressure_Pa: float,
        sink_pressure_Pa: float,
    ) -> float:
        """Solve ``q=K(Peq-p)=C(p-p_sink)`` for one species."""
        K = float(surface_conductance_mol_s_Pa)
        C = float(escape_conductance_mol_s_Pa)
        P_eq = max(0.0, float(equilibrium_pressure_Pa))
        p_sink = max(0.0, float(sink_pressure_Pa))
        if not all(math.isfinite(value) for value in (K, C, P_eq, p_sink)):
            raise OverheadConfigurationError(
                'surface balance conductances and pressures must be finite'
            )
        if K < 0.0 or C <= 0.0:
            raise OverheadConfigurationError(
                'surface balance requires K >= 0 and escape C > 0'
            )
        if P_eq <= p_sink or K == 0.0:
            return p_sink
        # Premise: linear source q=K(P_eq-p) meets duct escape
        # q=C(p-p_sink). Solving the two equations gives this weighted
        # pressure; K,C are both mol/(s Pa), so the ratio is dimensionless.
        # As K/C→0, p→p_sink; as K/C→∞, p→P_eq from below. Thus for
        # positive net q, p_sink <= p < P_eq and no second time step is needed.
        # From q=K(P_eq-p)=C(p-p_sink), C→∞ gives q→K(P_eq-p_sink),
        # K→∞ gives q→C(P_eq-p_sink), and P_eq<=p_sink gives q=0.
        return (K * P_eq + C * p_sink) / (K + C)

    @staticmethod
    def surface_pressure_relative_tolerance_Pa(
        *partial_pressure_maps: Mapping[str, float],
    ) -> float:
        """Return a pressure-scale-relative closure tolerance."""
        scale = max(
            (
                abs(float(pressure))
                for partials in partial_pressure_maps
                for pressure in partials.values()
                if math.isfinite(float(pressure))
            ),
            default=0.0,
        )
        # A fractional residual scales closure across vacuum and vented cases.
        return 1.0e-9 * scale

    def solve_bounded_surface_partial_pressure(
        self,
        *,
        sink_pressure_Pa: float,
        equilibrium_pressure_Pa: float,
        residual_at_partial: Callable[[float], float],
        tolerance_Pa: float | None = None,
        max_iterations: int = 48,
        accept_bracket_width: bool = False,
    ) -> dict[str, Any]:
        """Close one monotone species balance inside ``[p_sink, P_eq]``.

        ``accept_bracket_width`` is the nested caller. It may return
        when the bracket width is at or under the tolerance, which the
        cap is sized to reach, or when the midpoint has stopped moving
        at one ulp. It does not return a midpoint whose bracket is
        still wider than that tolerance. Direct callers keep the
        residual stop, including the raise.
        """
        low = max(0.0, float(sink_pressure_Pa))
        high = max(low, float(equilibrium_pressure_Pa))
        if tolerance_Pa is None:
            tolerance_Pa = self.surface_pressure_relative_tolerance_Pa(
                {'sink': low, 'equilibrium': high}
            )
        f_low = float(residual_at_partial(low))
        f_high = float(residual_at_partial(high))
        if not math.isfinite(f_low) or not math.isfinite(f_high):
            raise OverheadConfigurationError(
                'surface balance residual must be finite at its bounds'
            )
        if f_low > tolerance_Pa or f_high < -tolerance_Pa:
            raise OverheadConfigurationError(
                'surface balance residual does not bracket a root: '
                f'f({low:g} Pa)={f_low:g}, f({high:g} Pa)={f_high:g}'
            )
        residual_history: list[float] = []
        bracket_width_history: list[float] = []
        partial_pressure = low
        residual = f_low
        # 48 halvings resolve a 100 Pa physical bracket below 1e-12 Pa.
        # Nested callers pass ceil(log2(width/tol))+2, with tol the
        # absolute tolerance of this bracket. That many halvings put the
        # width inside the tolerance even when the residual is steeper
        # than |f|<=tol. Direct callers leave acceptance off, so a linear
        # K/C=1e3 balance still takes its residual-limited iteration
        # count and still raises if the residual never lands.
        for iteration in range(1, max_iterations + 1):
            width_now = high - low
            partial_pressure = 0.5 * (low + high)
            stalled = partial_pressure == low or partial_pressure == high
            residual = float(residual_at_partial(partial_pressure))
            if not math.isfinite(residual):
                raise OverheadConfigurationError(
                    'surface balance residual became non-finite'
                )
            residual_history.append(residual)
            bracket_width_history.append(width_now)
            if abs(residual) <= tolerance_Pa:
                break
            # Adjacent floats cannot halve. That is the tightest
            # representable bracket, so nested callers accept it.
            # Direct callers fall through and raise when the cap ends.
            if stalled and accept_bracket_width:
                break
            if residual < 0.0:
                low = partial_pressure
            else:
                high = partial_pressure
        else:
            final_width = high - low
            if not (accept_bracket_width and final_width <= tolerance_Pa):
                raise OverheadConfigurationError(
                    'surface balance did not reach its relative pressure tolerance '
                    f'within {max_iterations} bisections: '
                    f'f({low:g} Pa)={residual_at_partial(low):g}, '
                    f'f({high:g} Pa)={residual_at_partial(high):g}'
                )
        return {
            'partial_pressure_Pa': partial_pressure,
            'residual_Pa': abs(residual),
            'tolerance_Pa': tolerance_Pa,
            'iterations': iteration,
            'residual_history_Pa': tuple(residual_history),
            'bracket_width_history_Pa': tuple(bracket_width_history),
        }

    @staticmethod
    def surface_balance_iteration_cap(
        bracket_width_Pa: float,
        relative_tolerance: float = SURFACE_BALANCE_RELATIVE_WIDTH_TOLERANCE,
        absolute_tolerance_Pa: float | None = None,
    ) -> int:
        """Return ``ceil(log2(width/tol))+2`` for one monotone bisection.

        ``tol`` is the absolute tolerance when one is passed, otherwise
        ``relative_tolerance * width``. Each accepted step halves the
        bracket, so that many halvings land inside the tolerance. The
        two extra passes cover the final midpoint and one round-off
        step. A wider bracket, including one opened by expansion, gets
        a larger cap. A non-positive width is already a point.
        """

        width = float(bracket_width_Pa)
        fraction = float(relative_tolerance)
        if absolute_tolerance_Pa is None:
            if not math.isfinite(width) or not math.isfinite(fraction):
                raise OverheadConfigurationError(
                    'surface balance bracket width and tolerance must be finite'
                )
            if width <= 0.0 or fraction <= 0.0 or fraction >= 1.0:
                return 2
            tolerance = fraction * width
        else:
            tolerance = float(absolute_tolerance_Pa)
            if (
                not math.isfinite(width)
                or not math.isfinite(tolerance)
            ):
                raise OverheadConfigurationError(
                    'surface balance bracket width and tolerance must be finite'
                )
            if width <= 0.0 or tolerance <= 0.0:
                return 2
        if width <= tolerance:
            return 2
        return math.ceil(math.log2(width / tolerance)) + 2

    @staticmethod
    def surface_balance_closed_form_flux_mol_s(
        *,
        surface_conductance_mol_s_Pa: float,
        escape_conductance_mol_s_Pa: float,
        equilibrium_pressure_Pa: float,
        sink_pressure_Pa: float,
    ) -> float:
        """Return ``q`` from the same balance as the closed-form partial.

        ``q = C (p - p_sink)`` with ``p`` from
        :meth:`surface_balance_closed_form_partial_Pa`, clipped at 0.
        """

        partial_Pa = OverheadGasModel.surface_balance_closed_form_partial_Pa(
            surface_conductance_mol_s_Pa=surface_conductance_mol_s_Pa,
            escape_conductance_mol_s_Pa=escape_conductance_mol_s_Pa,
            equilibrium_pressure_Pa=equilibrium_pressure_Pa,
            sink_pressure_Pa=sink_pressure_Pa,
        )
        sink_Pa = max(0.0, float(sink_pressure_Pa))
        if partial_Pa <= sink_Pa:
            return 0.0
        return float(escape_conductance_mol_s_Pa) * (partial_Pa - sink_Pa)

    def _bisect_monotone_surface(
        self,
        *,
        low_Pa: float,
        high_Pa: float,
        residual_at_value: Callable[[float], float],
        iteration_count: list[int],
        level: str,
    ) -> dict[str, Any]:
        """Bisect an increasing residual on ``[low, high]`` and count steps.

        The residual must be at or below zero at ``low`` and at or above
        zero at ``high``. A miss raises ``surface_backpressure_non_convergence``
        naming ``level``, with both endpoints and both residuals. The
        bracket construction is what makes a miss a bug rather than a
        recoverable midpoint.
        """

        low = float(low_Pa)
        high = max(low, float(high_Pa))
        width = high - low
        if width <= 0.0:
            residual = float(residual_at_value(low))
            if not math.isfinite(residual):
                raise OverheadConfigurationError(
                    'surface balance residual must be finite at its bounds'
                )
            return {
                'partial_pressure_Pa': low,
                'residual_Pa': abs(residual),
                'tolerance_Pa': 0.0,
                'iterations': 0,
            }
        tolerance_Pa = SURFACE_BALANCE_RELATIVE_WIDTH_TOLERANCE * width
        cap = self.surface_balance_iteration_cap(
            width,
            absolute_tolerance_Pa=tolerance_Pa,
        )
        try:
            root = self.solve_bounded_surface_partial_pressure(
                sink_pressure_Pa=low,
                equilibrium_pressure_Pa=high,
                residual_at_partial=residual_at_value,
                tolerance_Pa=tolerance_Pa,
                max_iterations=cap,
                accept_bracket_width=True,
            )
        except OverheadConfigurationError as exc:
            message = str(exc)
            # The expander already typed this miss. A nested residual
            # that raises it must not grow a second prefix.
            if (
                message.startswith('surface_backpressure_non_convergence:')
                or message.startswith('surface_backpressure_no_finite_root:')
            ):
                raise
            if (
                'does not bracket' in message
                or 'did not reach its relative pressure tolerance' in message
            ):
                raise OverheadConfigurationError(
                    'surface_backpressure_non_convergence: '
                    f'{level}: ' + message
                ) from exc
            raise
        iteration_count[0] += int(root['iterations'])
        return root

    @staticmethod
    def _surface_species_conductance_mol_s_Pa(
        record: Mapping[str, Any],
        total_pressure_Pa: float,
        *,
        area_m2: float,
        reference_film_pressure_Pa: float,
    ) -> float:
        """Return ``K(P)=A/(R(P) M)`` in mol/(s·Pa).

        Premise: at fixed temperature the gas-film diffusivity scales as
        ``1/P``, so ``R_gas(P)=R_gas(P_ref)*P/P_ref``. Interface and melt
        resistances stay fixed. ``K→∞`` when the series resistance is zero
        and the area is positive; the caller treats that as the duct limit
        ``q→C(P_eq-p_sink)``.
        """

        r_interface = float(record['r_interface'])
        r_melt = float(record['r_melt'])
        r_gas_reference = float(record['r_gas'])
        molar_mass_kg_mol = float(record['molar_mass_kg_mol'])
        if (
            not all(
                math.isfinite(value)
                for value in (
                    r_interface,
                    r_melt,
                    r_gas_reference,
                    molar_mass_kg_mol,
                    area_m2,
                    total_pressure_Pa,
                )
            )
            or min(r_interface, r_melt, r_gas_reference, area_m2) < 0.0
            or molar_mass_kg_mol <= 0.0
            or total_pressure_Pa < 0.0
        ):
            raise OverheadConfigurationError(
                'surface balance series terms must be finite and nonnegative'
            )
        if r_gas_reference > 0.0:
            if (
                not math.isfinite(reference_film_pressure_Pa)
                or reference_film_pressure_Pa <= 0.0
            ):
                raise OverheadConfigurationError(
                    'positive gas resistance requires its reference film pressure'
                )
            r_gas = (
                r_gas_reference
                * total_pressure_Pa
                / reference_film_pressure_Pa
            )
        else:
            r_gas = 0.0
        resistance = r_interface + r_melt + r_gas
        if resistance < 0.0 or not math.isfinite(resistance):
            raise OverheadConfigurationError(
                'surface balance series resistance must be finite'
            )
        if resistance == 0.0:
            if area_m2 == 0.0:
                return 0.0
            return math.inf
        if area_m2 == 0.0:
            return 0.0
        return area_m2 / (resistance * molar_mass_kg_mol)

    @staticmethod
    def _surface_equilibrium_pressure_Pa(
        record: Mapping[str, Any],
        oxygen_partial_Pa: float,
    ) -> float:
        """Return ``P_eq(pO2)=P_eq_ref*(pO2/p_ref)^n`` when ``n`` is known.

        The batch already evaluated ``P_eq_ref`` at ``p_ref``. A zero
        exponent, or a non-positive reference, keeps that value: the
        mass-action ratio is undefined at vacuum, so a non-positive trial
        also keeps the batch pressure. That vacuum value is not an upper
        bound when ``e<0``; the outer bracket's high end accounts for the
        power law above vacuum instead of inventing a floor. Units: both
        oxygen pressures are Pa, so the ratio is dimensionless and ``P_eq``
        stays in Pa.
        """

        equilibrium_Pa = max(0.0, float(record['p_eq_ref_Pa']))
        exponent = float(record['p_o2_exponent'])
        reference_Pa = float(record['p_o2_ref_Pa'])
        if (
            not math.isfinite(exponent)
            or exponent == 0.0
            or not math.isfinite(reference_Pa)
            or reference_Pa <= 0.0
            or not math.isfinite(oxygen_partial_Pa)
            or oxygen_partial_Pa <= 0.0
        ):
            return equilibrium_Pa
        scaled = equilibrium_Pa * (oxygen_partial_Pa / reference_Pa) ** exponent
        if not math.isfinite(scaled) or scaled < 0.0:
            raise OverheadConfigurationError(
                'surface balance equilibrium pressure left the finite domain'
            )
        return scaled

    @staticmethod
    def _surface_balance_term(
        *,
        conductance_mol_s_Pa: float,
        escape_mol_s_Pa: float | None,
        sink_Pa: float,
        equilibrium_Pa: float,
        equilibrium_ref_Pa: float,
        exponent: float,
        oxygen_partial_Pa: float,
        flow_mol_s: float,
    ) -> dict[str, float | None]:
        """Pack the closed-form operands from the evaluation that set ``q``.

        Duct and carrier both store these keys. The diagnostic identity
        reads them instead of rebuilding K and C from a later partial map.
        """

        return {
            'K_mol_s_Pa': conductance_mol_s_Pa,
            'C_mol_s_Pa': escape_mol_s_Pa,
            'p_sink_Pa': sink_Pa,
            'P_eq_Pa': equilibrium_Pa,
            'P_eq_ref_Pa': equilibrium_ref_Pa,
            'p_o2_exponent': exponent,
            'oxygen_partial_Pa': oxygen_partial_Pa,
            'q_mol_s': flow_mol_s,
        }

    def _surface_inner_flux_mol_s(
        self,
        record: Mapping[str, Any],
        *,
        total_pressure_Pa: float,
        oxygen_partial_Pa: float,
        escape_conductance_mol_s_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
    ) -> tuple[float, float, dict[str, float]]:
        """Solve one species at fixed total pressure and oxygen partial.

        Premise: ``q=K(P)(P_eq(pO2)-p)`` and ``p=p_sink+q/C``. Algebra:
        ``q=K C (P_eq-p_sink)/(K+C)`` for ``P_eq>p_sink``, else ``q=0``.
        Units: ``K`` and ``C`` are mol/(s·Pa), so ``q`` is mol/s and ``p``
        is Pa. Limits: ``C→∞`` gives ``q→K(P_eq-p_sink)``; ``K→∞`` gives
        ``q→C(P_eq-p_sink)``; ``P_eq<=p_sink`` or ``K=0`` gives ``q=0``
        and ``p=p_sink``. ``nu→0`` drops the oxygen coordinate and leaves
        this single-species root.
        """

        sink_Pa = max(0.0, float(record['sink_Pa']))
        equilibrium_ref_Pa = max(0.0, float(record['p_eq_ref_Pa']))
        exponent = float(record.get('p_o2_exponent') or 0.0)

        def _term(
            conductance: float,
            escape: float,
            law_sink_Pa: float,
            equilibrium_Pa: float,
            flow: float,
        ) -> dict[str, float]:
            return self._surface_balance_term(
                conductance_mol_s_Pa=conductance,
                escape_mol_s_Pa=escape,
                sink_Pa=law_sink_Pa,
                equilibrium_Pa=equilibrium_Pa,
                equilibrium_ref_Pa=equilibrium_ref_Pa,
                exponent=exponent,
                oxygen_partial_Pa=float(oxygen_partial_Pa),
                flow_mol_s=flow,
            )

        # Elemental Ti's liquid-oxide exponent is already inside the batch
        # pressure (intrinsic-melt fugacity). The duct coproduct partial is
        # a different coordinate; re-applying (p_duct/p_melt)^-1 drives the
        # analytical ceiling through the 1e-12 kg/hr debit floor. Publish
        # the Hertz-Knudsen ceiling q=K*P_eq at P_bulk=0. TiO does not
        # carry that exponent on the closure provenance, so the same step
        # keeps the coupled law for TiO. K→∞ has no finite kinetic
        # coefficient and stays on the duct limit.
        if record.get('batch_kinetic_ceiling'):
            equilibrium_Pa = max(0.0, float(record['p_eq_ref_Pa']))
            conductance = self._surface_species_conductance_mol_s_Pa(
                record,
                total_pressure_Pa,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
            )
            escape = float(escape_conductance_mol_s_Pa)
            if not math.isfinite(escape) or escape <= 0.0:
                raise OverheadConfigurationError(
                    'surface_backpressure_closed_line'
                )
            if equilibrium_Pa <= 0.0 or (
                not math.isinf(conductance) and conductance <= 0.0
            ):
                return 0.0, sink_Pa, _term(conductance, escape, 0.0, equilibrium_Pa, 0.0)
            if math.isinf(conductance):
                flow = escape * equilibrium_Pa
                return flow, equilibrium_Pa, _term(conductance, escape, 0.0, equilibrium_Pa, flow)
            flow = conductance * equilibrium_Pa
            return (
                flow,
                sink_Pa + flow / escape,
                _term(conductance, math.inf, 0.0, equilibrium_Pa, flow),
            )
        equilibrium_Pa = self._surface_equilibrium_pressure_Pa(
            record, oxygen_partial_Pa
        )
        conductance = self._surface_species_conductance_mol_s_Pa(
            record,
            total_pressure_Pa,
            area_m2=area_m2,
            reference_film_pressure_Pa=reference_film_pressure_Pa,
        )
        escape = float(escape_conductance_mol_s_Pa)
        if not math.isfinite(escape) or escape <= 0.0:
            raise OverheadConfigurationError(
                'surface_backpressure_closed_line'
            )
        if math.isinf(conductance):
            if equilibrium_Pa <= sink_Pa:
                return 0.0, sink_Pa, _term(conductance, escape, sink_Pa, equilibrium_Pa, 0.0)
            flow = escape * (equilibrium_Pa - sink_Pa)
            return flow, equilibrium_Pa, _term(conductance, escape, sink_Pa, equilibrium_Pa, flow)
        partial_Pa = self.surface_balance_closed_form_partial_Pa(
            surface_conductance_mol_s_Pa=conductance,
            escape_conductance_mol_s_Pa=escape,
            equilibrium_pressure_Pa=equilibrium_Pa,
            sink_pressure_Pa=sink_Pa,
        )
        if partial_Pa <= sink_Pa:
            return 0.0, sink_Pa, _term(conductance, escape, sink_Pa, equilibrium_Pa, 0.0)
        flow = escape * (partial_Pa - sink_Pa)
        return flow, partial_Pa, _term(conductance, escape, sink_Pa, equilibrium_Pa, flow)

    def solve_nested_monotone_surface_balance(
        self,
        *,
        cover_pressure_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
        species: Sequence[Mapping[str, Any]],
        oxygen_species: str,
        oxygen_sink_Pa: float,
        carrier_molar_flow_mol_s: float,
        conductance_at_total_pressure: Callable[[float], Mapping[str, Any]] | None,
        carrier_gas: str | None = None,
        cover_oxygen_Pa: float = 0.0,
        _carrier_flow_transform: Callable[
            [Mapping[str, float]], Mapping[str, float]
        ] | None = None,
    ) -> dict[str, Any]:
        """Close the surface balance by three nested monotone levels.

        The vapour batch is resolved once per step. This method uses only
        that step's ``K_j(P)``, ``P_eq,j(pO2)`` and ``C_j``.

        Inner, one species at a trial total ``P`` and oxygen partial:
        ``q_j=K_j C_j (P_eq,j-p_sink,j)/(K_j+C_j)``, clipped at 0, and
        ``p_j=p_sink,j+q_j/C_j``. No iteration. A crown hour does not
        use this root. It uses the facing-plate radiosity flux, and
        its published partial ``p_sink+q/C`` is not bounded by ``P_eq``,
        so that hour's bracket budgets the open-crown partial instead.

        Middle, duct total pressure, oxygen held fixed. ``K_j`` falls with
        ``P`` because the film diffusivity scales as ``1/P``, and ``C_j``
        is constant (molecular) or increases with ``P`` (transitional and
        continuum). Both make ``p_j`` fall, so
        ``F(P)=P_cover+sum_j p_j(P)-P`` is strictly decreasing. The
        increasing residual passed to bisection is ``-F``. Bracket
        ``[P_cover, P_cover+sum_j max(P_eq,j, p_sink,j)+p_O2_budget]``.
        ``F(P_cover)>=0`` because every source partial is nonnegative.
        ``F(high)<=0`` because on a duct hour each vapour partial is at most
        ``max(P_eq, p_sink)`` for any positive ``K`` and ``C``, and the
        oxygen budget uses the largest ``K`` and the smallest ``C`` in the
        bracket (both at ``P_cover`` when those monotonicities hold). When
        ``p_sink<=P_eq`` the vapour part of the bracket is the ruled
        ``[P_cover, P_cover+sum P_eq]``. A regime jump that breaks the
        decrease is a missed bracket and raises.

        Outer, shared coproduct oxygen, only when some ``nu_j`` is nonzero.
        A zero stoichiometric coefficient leaves no coproduct unknown, and
        the batch ``P_eq`` is kept. The bisected unknown is the duct drop.
        The law's oxygen is that drop plus the imposed cover partial: the
        cover is already inside ``P_cover``, so the partial added on top of
        it stays ``p_sink + q_O2/C``. The increasing residual is
        ``p_drop - (p_sink + q_O2/C_O2)``. For every exponent ``e<1`` it becomes
        nonnegative at a finite ``p``, including a vacuum sink where
        ``e<0`` puts the power law on ``(0, p_ref)`` above the batch
        pressure returned at ``p=0``. The high end starts at the ruled
        finite trial ``p_sink + q(p_sink)/C`` (not at the crossover: the
        width tolerance is ``1e-12`` of the bracket, so the start stays
        next to the root). It then doubles until the residual changes
        sign. The cap is ``max(trial, p*)`` times
        ``SURFACE_BALANCE_EXPANSION_SAFETY_FACTOR`` (``2**20``), with
        ``p* = (B p_ref^{-e})^{1/(1-e)}``. A trial already above a low
        ``p*`` still receives that factor; the studio brackets are that
        case. Doublings stop at ``ceil(log2(cap/trial))``. A miss raises
        ``surface_backpressure_non_convergence`` with both endpoints and
        both residuals. ``e>=1`` is unbounded positive feedback and
        raises ``surface_backpressure_no_finite_root`` instead of
        bisecting. The same doubling applies on the middle level when the
        constructed total-pressure budget has not changed the residual's
        sign. As ``e→0``, ``p*→B``, which is the ruled end. The bisection
        accepts a bracket whose width is inside the tolerance even when
        the residual is steeper than 42 residual samples can resolve.

        Carrier sweep (``B>0``): total pressure is the fixed cover, so
        there is no middle level. ``p_j=P_cover q_j/S``. The denominator
        includes carrier flow, commanded inlet O2, fixed transition flows,
        vapour flows, and stoichiometric coproduct O2. Its residual is
        ``R(S)=S-B-n_O2,in-sum q_fixed-sum q_j-n_O2,transition-
        max(0, sum nu_j q_j)``. The O2 inlet is ``B*pO2,in/pN2,in``;
        the oxygen partial is the mole-fraction share of inlet plus
        co-evolved O2. ``B=0`` is the duct law and must not take this path.

        Tolerance is ``1e-12`` of the bracket width. The cap is
        ``ceil(log2(width/tol))+2``. A miss raises; the returned point is
        never an unconverged midpoint.
        """

        records = [dict(record) for record in species]
        cover_Pa = max(0.0, float(cover_pressure_Pa))
        if not math.isfinite(cover_Pa):
            raise OverheadConfigurationError(
                'surface balance cover pressure must be finite'
            )
        oxygen_sink = max(0.0, float(oxygen_sink_Pa))
        carrier_flow = float(carrier_molar_flow_mol_s)
        if not math.isfinite(carrier_flow) or carrier_flow < 0.0:
            raise OverheadConfigurationError(
                'carrier_molar_flow_mol_s must be finite and nonnegative'
            )
        iteration_count = [0]
        if carrier_flow > 0.0:
            return self._solve_carrier_nested_surface_balance(
                records=records,
                cover_Pa=cover_Pa,
                area_m2=float(area_m2),
                reference_film_pressure_Pa=float(reference_film_pressure_Pa),
                oxygen_species=str(oxygen_species),
                carrier_flow=carrier_flow,
                carrier_gas=carrier_gas,
                iteration_count=iteration_count,
                flow_transform=_carrier_flow_transform,
            )
        if conductance_at_total_pressure is None:
            raise OverheadConfigurationError(
                'duct surface balance requires an escape-conductance callback'
            )
        return self._solve_duct_nested_surface_balance(
            records=records,
            cover_Pa=cover_Pa,
            area_m2=float(area_m2),
            reference_film_pressure_Pa=float(reference_film_pressure_Pa),
            oxygen_species=str(oxygen_species),
            oxygen_sink_Pa=oxygen_sink,
            conductance_at_total_pressure=conductance_at_total_pressure,
            iteration_count=iteration_count,
            cover_oxygen_Pa=max(0.0, float(cover_oxygen_Pa)),
        )

    def _surface_escape_state(
        self,
        total_pressure_Pa: float,
        conductance_at_total_pressure: Callable[[float], Mapping[str, Any]],
    ) -> dict[str, Any]:
        state = dict(conductance_at_total_pressure(float(total_pressure_Pa)))
        if state.get('status') == 'closed_line':
            raise OverheadConfigurationError('surface_backpressure_closed_line')
        if state.get('status') != 'ok':
            raise OverheadConfigurationError(
                'surface balance escape state is not solvable'
            )
        return state

    def _crown_facing_plate_flux_mol_s(
        self,
        record: Mapping[str, Any],
        *,
        oxygen_partial_Pa: float,
        escape_conductance_mol_s_Pa: float,
        area_m2: float,
        crown_geometry: Mapping[str, Any],
    ) -> tuple[float, float, dict[str, float], bool]:
        """Net molar rate between a melt and the crown it views.

        Premise. View factor melt→crown is 1, so every molecule that
        leaves the melt reaches the crown. The crown re-emits the
        fraction (1 - alpha_crown) and evaporates its own Psat. There
        is no isotropic gas sitting at one pressure between the two
        surfaces. The duct series sum 1/alpha_evap + 1/alpha_crown
        double-counts that gas, and this hour does not use it.

        Algebra. Surface resistance (1 - alpha)/(alpha * A), space
        resistance 1/(A_melt * F) with F = 1. The network denominator
        is 1/alpha_evap + (A_melt/A_crown) * (1/alpha_crown - 1).

            J = P / sqrt(2 * pi * M * R * T)     mol/(m^2 s)
            q = A_melt * (J_melt - J_crown) / denominator

        J_melt uses P_eq at T_melt. J_crown uses Psat at T_crown.
        alpha_evap is the interface coefficient,
        K = alpha_evap * A_melt / sqrt(2 * pi * M * R * T_melt),
        with K taken from r_interface alone. The gas film and the
        melt resistance belong to the duct series and are not in
        this network. q is mol/s.

        Limits. alpha_crown = 1 and equal areas leave the denominator
        1/alpha_evap, so q = K * (P_eq - Psat * sqrt(T_melt/T_crown)):
        Langmuir emission minus the crown's re-emission. Psat → 0
        gives the open Hertz-Knudsen rate q = K * P_eq. T_crown =
        T_melt and alpha_crown = 1 gives q = K * (P_eq - Psat).

        The crown does not evaporate onto the melt, so q is clipped
        at 0. The clip flag is the returned boolean. The published
        partial is p = p_sink + q/C, the impinging-flux equivalent
        pressure at the crown face. Downstream consumers see a
        pressure consistent with this rate and the crown conductance.
        It is not the series intermediate pressure.
        """

        geometry = dict(crown_geometry or {})
        try:
            temperature_melt_K = float(geometry['T_melt_K'])
            temperature_crown_K = float(geometry['T_crown_K'])
            area_crown_m2 = float(geometry['A_crown_m2'])
            alpha_crown = float(geometry['alpha_crown'])
            molar_mass_kg_mol = float(record['molar_mass_kg_mol'])
            r_interface = float(record['r_interface'])
        except (KeyError, TypeError, ValueError) as exc:
            raise OverheadConfigurationError(
                'crown facing-plate flux is missing geometry or series terms'
            ) from exc
        sink_Pa = max(0.0, float(record.get('sink_Pa') or 0.0))
        escape = float(escape_conductance_mol_s_Pa)
        if (
            not all(
                math.isfinite(value)
                for value in (
                    temperature_melt_K,
                    temperature_crown_K,
                    area_crown_m2,
                    alpha_crown,
                    molar_mass_kg_mol,
                    r_interface,
                    area_m2,
                    sink_Pa,
                    escape,
                )
            )
            or sink_Pa < 0.0
            or min(
                temperature_melt_K,
                temperature_crown_K,
                area_crown_m2,
                alpha_crown,
                molar_mass_kg_mol,
                r_interface,
                area_m2,
                escape,
            ) <= 0.0
        ):
            raise OverheadConfigurationError(
                'crown facing-plate flux requires positive geometry, '
                'interface resistance, and escape conductance'
            )
        equilibrium_Pa = self._surface_equilibrium_pressure_Pa(
            record, oxygen_partial_Pa
        )
        # r_interface is m^2 Pa s/kg. K = A/(r_interface M) is the
        # Langmuir conductance at T_melt, mol/(s Pa).
        conductance = area_m2 / (r_interface * molar_mass_kg_mol)
        sqrt_melt = math.sqrt(
            2.0
            * math.pi
            * molar_mass_kg_mol
            * GAS_CONSTANT
            * temperature_melt_K
        )
        sqrt_crown = math.sqrt(
            2.0
            * math.pi
            * molar_mass_kg_mol
            * GAS_CONSTANT
            * temperature_crown_K
        )
        alpha_evap = conductance * sqrt_melt / area_m2
        if not math.isfinite(alpha_evap) or alpha_evap <= 0.0:
            raise OverheadConfigurationError(
                'crown facing-plate evaporation coefficient is not positive'
            )
        denominator = (1.0 / alpha_evap) + (
            area_m2 / area_crown_m2
        ) * (1.0 / alpha_crown - 1.0)
        if not math.isfinite(denominator) or denominator <= 0.0:
            raise OverheadConfigurationError(
                'crown facing-plate denominator is not positive'
            )
        emitted_melt = equilibrium_Pa / sqrt_melt
        emitted_crown = sink_Pa / sqrt_crown
        raw_flow = area_m2 * (emitted_melt - emitted_crown) / denominator
        if not math.isfinite(raw_flow):
            raise OverheadConfigurationError(
                'crown facing-plate flux left the finite domain'
            )
        clipped = raw_flow < 0.0
        flow = 0.0 if clipped else raw_flow
        partial_Pa = sink_Pa + flow / escape
        term = self._surface_balance_term(
            conductance_mol_s_Pa=conductance,
            escape_mol_s_Pa=escape,
            sink_Pa=sink_Pa,
            equilibrium_Pa=equilibrium_Pa,
            equilibrium_ref_Pa=max(0.0, float(record['p_eq_ref_Pa'])),
            exponent=float(record.get('p_o2_exponent') or 0.0),
            oxygen_partial_Pa=float(oxygen_partial_Pa),
            flow_mol_s=flow,
        )
        return flow, partial_Pa, term, clipped

    def _crown_uncaptured_vent_mol_s(
        self,
        record: Mapping[str, Any],
        term: Mapping[str, float],
    ) -> dict[str, Any]:
        """Vent a species the crown clipped, through the O2 aperture.

        Closure. The two paths are exclusive for one species. A crown
        that holds the species (radiosity q > 0) is unchanged, so
        q_vent = 0. Adding the vent in parallel with this conductance
        would send the Langmuir rate to space on top of capture.
        A clipped species has radiosity q = 0 because J_crown is at
        or above J_melt. Its net flux is the vent alone.

        The vent is the O2 aperture with the free-molecular mass
        scaling. Sink 0, so

            q_vent = K * C_vent * P_eq / (K + C_vent).

        C_vent is 1e15 mol/(s·Pa) times sqrt(M_O2/M_i), far above K,
        so p_face = q_vent / C_vent tends to 0 and
        q_vent tends to K * P_eq. That is the Langmuir limit
        q -> K (P_eq - p_crown-face) with p_crown-face the vent-side
        partial, not the crown Psat. Crown Psat is above P_eq on this
        path. Using it as the face partial would make the drive
        negative and recreate q = 0.

        The published partial is q_vent / C_vent. The cold train sees
        a stream below every stage Psat and does not condense it.
        mol on the row is q_vent * 3600, the undepleted moles of one
        1-hour tick. The hour flag is rewritten at stamp time to the
        booked mol, committed kilograms over molar mass. This solve
        row stays the balance mol. The bleed books the committed
        mass to ``terminal.offgas``, the non-O2 credit of
        OVERHEAD_BLEED. O2 stays on its own vent account. K is the
        interface conductance already on the radiosity term,
        A / (r_interface * M).
        """

        molar_mass_kg_mol = float(record["molar_mass_kg_mol"])
        interface_K = float(term["K_mol_s_Pa"])
        equilibrium_Pa = max(0.0, float(term["P_eq_Pa"]))
        conductance = _crown_species_vent_conductance_mol_s_Pa(
            molar_mass_kg_mol
        )
        if not math.isfinite(interface_K) or interface_K <= 0.0:
            raise OverheadConfigurationError(
                "crown vent requires a positive interface conductance"
            )
        flow_mol_s = (
            interface_K * conductance * equilibrium_Pa
            / (interface_K + conductance)
        )
        if not math.isfinite(flow_mol_s) or flow_mol_s < 0.0:
            raise OverheadConfigurationError(
                "crown vent flux left the finite domain"
            )
        updated = dict(term)
        updated["C_mol_s_Pa"] = conductance
        updated["p_sink_Pa"] = 0.0
        updated["q_mol_s"] = flow_mol_s
        return {
            "q_mol_s": flow_mol_s,
            "partial_Pa": flow_mol_s / conductance,
            "term": updated,
            "row": {
                "species": str(record["species"]),
                "mol": flow_mol_s * 3600.0,
                "account": TERMINAL_OFFGAS_ACCOUNT,
            },
        }

    def _duct_source_at_pressure(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        total_pressure_Pa: float,
        oxygen_partial_Pa: float,
        oxygen_species: str,
        oxygen_sink_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
        state: Mapping[str, Any],
        cover_oxygen_Pa: float = 0.0,
    ) -> dict[str, Any]:
        conductances = dict(state.get('conductance_mol_s_Pa') or {})
        flows: dict[str, float] = {}
        partials: dict[str, float] = {}
        terms: dict[str, dict[str, float]] = {}
        # Premise: the melt boundary is the imposed cover oxygen plus the
        # coproduct drop. Algebra: p_law = p_cover,O2 + p_drop, with
        # p_drop the bisected unknown (p_sink + q_O2/C at the root).
        # Units: Pa. The total-pressure sum already contains p_cover
        # inside P_cover, so p_drop is the only oxygen partial stacked
        # on it; adding p_cover again would double-count. Limit:
        # p_cover,O2 = 0 is the drop-only law.
        law_oxygen_Pa = max(0.0, float(cover_oxygen_Pa)) + max(
            0.0, float(oxygen_partial_Pa)
        )
        crown_hour = str(state.get('regime') or '') == 'crown_capture'
        no_capture = {
            str(row.get('species'))
            for row in list(state.get('crown_wall_pO2_zero_limit') or [])
            if isinstance(row, Mapping) and row.get('outcome') == 'no_capture'
        }
        clipped_hour = False
        vented_rows: list[dict[str, Any]] = []
        for record in records:
            species = str(record['species'])
            if species not in conductances:
                raise OverheadConfigurationError(
                    f'surface balance is missing escape conductance for {species}'
                )
            if crown_hour:
                # Psat → +∞ is no capture. The record's sink is that
                # species' P_eq, which zeros the series root. The
                # radiosity formula at that stand-in is positive when
                # the crown is hotter than the melt, so the rate is
                # forced to 0 after the evaluation.
                flow_mol_s, partial_Pa, term, clipped = (
                    self._crown_facing_plate_flux_mol_s(
                        record,
                        oxygen_partial_Pa=law_oxygen_Pa,
                        escape_conductance_mol_s_Pa=float(conductances[species]),
                        area_m2=area_m2,
                        crown_geometry=state.get('crown_geometry') or {},
                    )
                )
                if species in no_capture:
                    flow_mol_s = 0.0
                    partial_Pa = max(0.0, float(record['sink_Pa']))
                    term = dict(term)
                    term['q_mol_s'] = 0.0
                    clipped = False
                elif clipped:
                    # Radiosity q is 0. The net flux is the vent.
                    # A capturing species (clipped False) is unchanged.
                    vent = self._crown_uncaptured_vent_mol_s(record, term)
                    flow_mol_s = float(vent["q_mol_s"])
                    partial_Pa = float(vent["partial_Pa"])
                    term = vent["term"]
                    if flow_mol_s > 0.0:
                        vented_rows.append(dict(vent["row"]))
                clipped_hour = clipped_hour or clipped
            else:
                flow_mol_s, partial_Pa, term = self._surface_inner_flux_mol_s(
                    record,
                    total_pressure_Pa=total_pressure_Pa,
                    oxygen_partial_Pa=law_oxygen_Pa,
                    escape_conductance_mol_s_Pa=float(conductances[species]),
                    area_m2=area_m2,
                    reference_film_pressure_Pa=reference_film_pressure_Pa,
                )
            flows[species] = flow_mol_s
            partials[species] = partial_Pa
            terms[species] = term
        oxygen_flow = sum(
            float(record['nu_o2']) * flows[str(record['species'])]
            for record in records
        )
        oxygen_flow = max(0.0, oxygen_flow)
        oxygen_partial = 0.0
        if oxygen_flow > 0.0:
            if oxygen_species not in conductances:
                raise OverheadConfigurationError(
                    'surface balance is missing escape conductance for oxygen'
                )
            oxygen_conductance = float(conductances[oxygen_species])
            if (
                not math.isfinite(oxygen_conductance)
                or oxygen_conductance <= 0.0
            ):
                raise OverheadConfigurationError(
                    'surface_backpressure_closed_line'
                )
            # Crown hours publish C_O2 at CROWN_O2_VENT_CONDUCTANCE and
            # p_sink,O2 = 0. The same drop then leaves q_O2/C_O2 negligible
            # beside the commanded cover, so a -0.5 exponent does not see
            # coproduct oxygen trapped behind the duct. The cover partial
            # itself is unchanged: it is already in law_oxygen_Pa.
            oxygen_partial = oxygen_sink_Pa + oxygen_flow / oxygen_conductance
            partials[oxygen_species] = oxygen_partial
            flows[oxygen_species] = oxygen_flow
        published_state = dict(state)
        if clipped_hour:
            # Hour flag only. Not a degraded-path key: adding one would
            # change the empty ledger of hours that never clip.
            flags = [
                str(flag)
                for flag in list(published_state.get('flags') or [])
                if isinstance(flag, str)
            ]
            if 'crown_flux_clipped' not in flags:
                flags.append('crown_flux_clipped')
            published_state['flags'] = flags
        if vented_rows:
            # Same hour flag as the clip: the operator sees the yield
            # that left through the vent. Not a degraded-path key.
            flags = [
                str(flag)
                for flag in list(published_state.get('flags') or [])
                if isinstance(flag, str)
            ]
            if 'crown_uncaptured_vented' not in flags:
                flags.append('crown_uncaptured_vented')
            published_state['flags'] = flags
            published_state['crown_uncaptured_vented'] = vented_rows
        return {
            'flows_mol_s': flows,
            'partial_pressures_Pa': partials,
            'oxygen_flow_mol_s': oxygen_flow,
            'oxygen_partial_Pa': oxygen_partial,
            'state': published_state,
            'closed_form_terms': terms,
        }

    def _solve_duct_total_pressure(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        cover_Pa: float,
        oxygen_partial_Pa: float,
        oxygen_species: str,
        oxygen_sink_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
        conductance_at_total_pressure: Callable[[float], Mapping[str, Any]],
        iteration_count: list[int],
        cover_oxygen_Pa: float = 0.0,
    ) -> dict[str, Any]:
        low_state = self._surface_escape_state(
            cover_Pa, conductance_at_total_pressure
        )
        law_oxygen_Pa = max(0.0, float(cover_oxygen_Pa)) + max(
            0.0, float(oxygen_partial_Pa)
        )
        low_solution = self._duct_source_at_pressure(
            records,
            total_pressure_Pa=cover_Pa,
            oxygen_partial_Pa=oxygen_partial_Pa,
            oxygen_species=oxygen_species,
            oxygen_sink_Pa=oxygen_sink_Pa,
            area_m2=area_m2,
            reference_film_pressure_Pa=reference_film_pressure_Pa,
            state=low_state,
            cover_oxygen_Pa=cover_oxygen_Pa,
        )
        low_conductances = dict(low_state.get('conductance_mol_s_Pa') or {})
        crown_hour = str(low_state.get('regime') or '') == 'crown_capture'
        crown_geometry = low_state.get('crown_geometry') or {}
        budget = 0.0
        oxygen_flow_budget = 0.0
        for record in records:
            species = str(record['species'])
            sink_Pa = max(0.0, float(record['sink_Pa']))
            if crown_hour:
                # p = p_sink + q/C, and q is at most the open radiosity
                # flux (Psat = 0). That partial is not bounded by P_eq.
                species_conductance = float(
                    low_conductances.get(species, 0.0) or 0.0
                )
                if (
                    not math.isfinite(species_conductance)
                    or species_conductance <= 0.0
                ):
                    raise OverheadConfigurationError(
                        'surface_backpressure_closed_line'
                    )
                open_record = dict(record)
                open_record['sink_Pa'] = 0.0
                open_flow, _, _, _ = self._crown_facing_plate_flux_mol_s(
                    open_record,
                    oxygen_partial_Pa=law_oxygen_Pa,
                    escape_conductance_mol_s_Pa=species_conductance,
                    area_m2=area_m2,
                    crown_geometry=crown_geometry,
                )
                species_max_flow = open_flow
                budget += sink_Pa + open_flow / species_conductance
            elif record.get('batch_kinetic_ceiling'):
                # q = K*P_eq at P_bulk=0, so p = p_sink + q/C can exceed
                # P_eq. At the low total, C is smallest when conductance
                # does not fall with P, and that partial is the budget.
                equilibrium_Pa = max(0.0, float(record['p_eq_ref_Pa']))
                conductance = self._surface_species_conductance_mol_s_Pa(
                    record,
                    cover_Pa,
                    area_m2=area_m2,
                    reference_film_pressure_Pa=reference_film_pressure_Pa,
                )
                species_conductance = float(
                    low_conductances.get(species, 0.0) or 0.0
                )
                if species_conductance <= 0.0:
                    raise OverheadConfigurationError(
                        'surface_backpressure_closed_line'
                    )
                if math.isinf(conductance):
                    species_max_flow = species_conductance * equilibrium_Pa
                    budget += equilibrium_Pa
                elif conductance <= 0.0 or equilibrium_Pa <= 0.0:
                    species_max_flow = 0.0
                    budget += sink_Pa
                else:
                    species_max_flow = conductance * equilibrium_Pa
                    budget += sink_Pa + species_max_flow / species_conductance
            else:
                equilibrium_Pa = self._surface_equilibrium_pressure_Pa(
                    record, law_oxygen_Pa
                )
                # p_j <= max(P_eq, p_sink) for every finite positive K and C.
                budget += max(equilibrium_Pa, sink_Pa)
                conductance = self._surface_species_conductance_mol_s_Pa(
                    record,
                    cover_Pa,
                    area_m2=area_m2,
                    reference_film_pressure_Pa=reference_film_pressure_Pa,
                )
                if math.isinf(conductance):
                    drive = max(0.0, equilibrium_Pa - sink_Pa)
                    species_max_flow = (
                        float(low_conductances[species]) * drive
                        if drive > 0.0
                        else 0.0
                    )
                else:
                    species_max_flow = conductance * max(
                        0.0, equilibrium_Pa - sink_Pa
                    )
            nu = max(0.0, float(record['nu_o2']))
            if nu > 0.0 and species_max_flow > 0.0:
                oxygen_conductance = float(low_conductances.get(
                    oxygen_species, 0.0
                ) or 0.0
                )
                if oxygen_conductance <= 0.0:
                    raise OverheadConfigurationError(
                        'surface_backpressure_closed_line'
                    )
                # q_O2/C at the low total, where K is largest and C is
                # smallest when the film and duct laws are monotone.
                oxygen_flow_budget += (
                    nu * species_max_flow / oxygen_conductance
                )
        if oxygen_flow_budget > 0.0:
            # The published oxygen partial is the sink plus that drop.
            budget += oxygen_sink_Pa + oxygen_flow_budget
        high_Pa = cover_Pa + budget
        holder: dict[str, Any] = {'solution': low_solution}

        def _residual(total_pressure_Pa: float) -> float:
            state = self._surface_escape_state(
                total_pressure_Pa, conductance_at_total_pressure
            )
            solution = self._duct_source_at_pressure(
                records,
                total_pressure_Pa=float(total_pressure_Pa),
                oxygen_partial_Pa=oxygen_partial_Pa,
                oxygen_species=oxygen_species,
                oxygen_sink_Pa=oxygen_sink_Pa,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
                state=state,
                cover_oxygen_Pa=cover_oxygen_Pa,
            )
            holder['solution'] = solution
            source_sum = sum(solution['partial_pressures_Pa'].values())
            return float(total_pressure_Pa) - cover_Pa - source_sum

        if high_Pa <= cover_Pa:
            return low_solution
        # The budget is the crossover estimate for this level. Double it
        # only when that estimate has not changed the residual's sign.
        high_Pa = self._expand_increasing_residual_high_Pa(
            low_Pa=cover_Pa,
            high_Pa=high_Pa,
            residual_at_value=_residual,
            crossover_Pa=high_Pa,
            level='duct_total_pressure',
        )
        root = self._bisect_monotone_surface(
            low_Pa=cover_Pa,
            high_Pa=high_Pa,
            residual_at_value=_residual,
            iteration_count=iteration_count,
            level='duct_total_pressure',
        )
        solution = dict(holder['solution'])
        solution['root'] = root
        return solution

    @staticmethod
    def _refuse_unbounded_oxygen_exponent(
        records: Sequence[Mapping[str, Any]],
    ) -> None:
        """Refuse ``e>=1``: the oxygen residual has no finite root.

        For ``e>=1``, ``q`` grows at least as fast as ``pO2``, so
        ``p - q/C`` stays negative as ``p→∞``. That is unbounded positive
        feedback. A species with ``nu=0`` does not feed the oxygen
        residual and is not this refusal.
        """

        for record in records:
            if max(0.0, float(record['nu_o2'])) <= 0.0:
                continue
            exponent = float(record['p_o2_exponent'])
            if math.isfinite(exponent) and exponent >= 1.0:
                raise OverheadConfigurationError(
                    'surface_backpressure_no_finite_root: '
                    f"{record['species']} oxygen exponent {exponent:g} "
                    '>= 1 has no finite root'
                )

    def _oxygen_crossover_estimate_Pa(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        cover_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
        oxygen_conductance_mol_s_Pa: float,
        escape_conductance_mol_s_Pa: Mapping[str, float],
    ) -> float:
        """Return ``sum B`` for a flat term plus ``sum p*`` for ``e<1``.

        One term ``B (p/p_ref)^e`` with
        ``B = nu K(P_cover) P_eq_ref / C_O2`` (Pa) equals ``p`` at

        ``p* = exp((log(B) - e log(p_ref)) / (1-e))``.

        ``p_ref^{-e}`` is ``Pa^{-e}``, the argument of the exponential is
        the log of a quantity in ``Pa^{1-e}``, and the result is Pa. As
        ``e→0``, ``p*→B``. ``0<e<1`` uses the same root. A missing
        reference keeps the flat ``B`` because the power law is
        undefined. ``K→∞`` uses the cover escape conductance, the duct
        limit. The sum is the estimate the expansion cap multiplies. It
        is not a certificate that the residual has changed sign.
        """

        oxygen_conductance = float(oxygen_conductance_mol_s_Pa)
        if (
            not math.isfinite(oxygen_conductance)
            or oxygen_conductance <= 0.0
        ):
            return 0.0
        estimate = 0.0
        for record in records:
            nu = max(0.0, float(record['nu_o2']))
            if nu <= 0.0:
                continue
            exponent = float(record['p_o2_exponent'])
            reference_Pa = float(record['p_o2_ref_Pa'])
            if not math.isfinite(exponent) or exponent >= 1.0:
                continue
            conductance = self._surface_species_conductance_mol_s_Pa(
                record,
                cover_Pa,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
            )
            if math.isinf(conductance):
                conductance = float(
                    escape_conductance_mol_s_Pa.get(
                        str(record['species']), 0.0
                    )
                    or 0.0
                )
            if not math.isfinite(conductance) or conductance <= 0.0:
                continue
            equilibrium_Pa = max(0.0, float(record['p_eq_ref_Pa']))
            coefficient_Pa = (
                nu * conductance * equilibrium_Pa / oxygen_conductance
            )
            if not math.isfinite(coefficient_Pa) or coefficient_Pa <= 0.0:
                continue
            power = (
                exponent != 0.0
                and math.isfinite(reference_Pa)
                and reference_Pa > 0.0
            )
            if not power:
                estimate += coefficient_Pa
                continue
            # log(p*) = (log(B) - e log(p_ref)) / (1-e)
            try:
                log_pressure = (
                    math.log(coefficient_Pa)
                    - exponent * math.log(reference_Pa)
                ) / (1.0 - exponent)
            except (OverflowError, ValueError) as exc:
                raise OverheadConfigurationError(
                    'surface balance equilibrium pressure left the finite domain'
                ) from exc
            if not math.isfinite(log_pressure):
                raise OverheadConfigurationError(
                    'surface balance equilibrium pressure left the finite domain'
                )
            # exp(700) overflows. Keep the flat coefficient so the cap
            # stays finite; expansion raises if the sign never changes.
            if log_pressure > 700.0:
                estimate += coefficient_Pa
                continue
            estimate += math.exp(log_pressure)
        if not math.isfinite(estimate):
            raise OverheadConfigurationError(
                'surface balance equilibrium pressure left the finite domain'
            )
        return estimate

    def _expand_increasing_residual_high_Pa(
        self,
        *,
        low_Pa: float,
        high_Pa: float,
        residual_at_value: Callable[[float], float],
        crossover_Pa: float,
        level: str,
    ) -> float:
        """Double ``high`` until an increasing residual changes sign.

        ``f(high) >= -tol`` with ``tol = 1e-12 * (high - low)`` is the
        acceptance of ``solve_bounded_surface_partial_pressure``. The cap
        is ``max(start, crossover)`` times
        ``SURFACE_BALANCE_EXPANSION_SAFETY_FACTOR``. The number of
        doublings is ``ceil(log2(cap/start))``. A miss raises
        ``surface_backpressure_non_convergence`` naming ``level``, with
        both endpoints and both residuals. The low end stays put.
        """

        low = float(low_Pa)
        high = float(high_Pa)
        if not math.isfinite(low) or not math.isfinite(high):
            raise OverheadConfigurationError(
                'surface balance bracket bounds must be finite'
            )
        if high < low:
            high = low
        if high <= low:
            return high
        if high < SURFACE_BALANCE_POSITIVE_TRIAL_FLOOR_Pa:
            high = SURFACE_BALANCE_POSITIVE_TRIAL_FLOOR_Pa
        estimate = float(crossover_Pa)
        if not math.isfinite(estimate) or estimate <= 0.0:
            estimate = high
        # Cap = max(trial, crossover) * 2**20. A crossover below the
        # trial must not freeze the trial: the vacuum brackets that miss
        # are already at the ruled end and still same-signed, and p* can
        # sit under that end. Twenty doublings from 0.1 Pa reach ~1e5 Pa.
        anchor = max(high, estimate)
        cap_high = anchor * SURFACE_BALANCE_EXPANSION_SAFETY_FACTOR
        if not math.isfinite(cap_high) or cap_high <= high:
            n_max = 0
        else:
            ratio = cap_high / high
            n_max = math.ceil(math.log2(ratio)) if ratio > 1.0 else 0

        def _accepted(value: float, residual: float) -> bool:
            width = max(value - low, 0.0)
            tolerance = SURFACE_BALANCE_RELATIVE_WIDTH_TOLERANCE * width
            return math.isfinite(residual) and residual >= -tolerance

        residual_high = float(residual_at_value(high))
        if not math.isfinite(residual_high):
            raise OverheadConfigurationError(
                'surface balance residual must be finite at its bounds'
            )
        if _accepted(high, residual_high):
            return high
        for _step in range(n_max):
            doubled = high * 2.0
            if not math.isfinite(doubled) or doubled <= high:
                break
            high = doubled
            residual_high = float(residual_at_value(high))
            if not math.isfinite(residual_high):
                raise OverheadConfigurationError(
                    'surface balance residual must be finite at its bounds'
                )
            if _accepted(high, residual_high):
                return high
        residual_low = float(residual_at_value(low))
        raise OverheadConfigurationError(
            'surface_backpressure_non_convergence: '
            f'{level}: '
            'surface balance residual does not bracket a root: '
            f'f({low:g} Pa)={residual_low:g}, f({high:g} Pa)={residual_high:g}'
        )

    def _solve_duct_nested_surface_balance(
        self,
        *,
        records: Sequence[Mapping[str, Any]],
        cover_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
        oxygen_species: str,
        oxygen_sink_Pa: float,
        conductance_at_total_pressure: Callable[[float], Mapping[str, Any]],
        iteration_count: list[int],
        cover_oxygen_Pa: float = 0.0,
    ) -> dict[str, Any]:
        # A zero stoichiometric coefficient leaves no coproduct drop to
        # bisect. The law oxygen is the imposed cover partial. A
        # non-positive cover keeps the batch P_eq (the inner law's
        # exponent is inactive at a non-positive trial).
        oxygen_coupled = any(float(record['nu_o2']) != 0.0 for record in records)
        cover_oxygen = max(0.0, float(cover_oxygen_Pa))
        if not oxygen_coupled:
            solution = self._solve_duct_total_pressure(
                records,
                cover_Pa=cover_Pa,
                oxygen_partial_Pa=0.0,
                oxygen_species=oxygen_species,
                oxygen_sink_Pa=oxygen_sink_Pa,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
                conductance_at_total_pressure=conductance_at_total_pressure,
                iteration_count=iteration_count,
                cover_oxygen_Pa=cover_oxygen,
            )
            return self._nested_balance_result(
                solution,
                iteration_count=iteration_count[0],
                carrier_flow=0.0,
                carrier_gas=None,
                carrier_partial_Pa=None,
                total_pressure_Pa=cover_Pa + sum(
                    solution['partial_pressures_Pa'].values()
                ),
            )
        self._refuse_unbounded_oxygen_exponent(records)
        low_solution = self._solve_duct_total_pressure(
            records,
            cover_Pa=cover_Pa,
            oxygen_partial_Pa=oxygen_sink_Pa,
            oxygen_species=oxygen_species,
            oxygen_sink_Pa=oxygen_sink_Pa,
            area_m2=area_m2,
            reference_film_pressure_Pa=reference_film_pressure_Pa,
            conductance_at_total_pressure=conductance_at_total_pressure,
            iteration_count=iteration_count,
            cover_oxygen_Pa=cover_oxygen,
        )
        # oxygen_partial_Pa is p_sink + q(p_sink)/C when q_O2>0, the
        # finite trial. A zero coproduct leaves nothing to bisect. The
        # trial is not an upper bound when a vacuum sink and e<0 make
        # P_eq larger on (0, p_ref) than the batch value at p=0. Double
        # from the trial until the residual changes sign.
        high_Pa = float(low_solution['oxygen_partial_Pa'])
        if (
            float(low_solution['oxygen_flow_mol_s']) <= 0.0
            or high_Pa <= oxygen_sink_Pa
        ):
            return self._nested_balance_result(
                low_solution,
                iteration_count=iteration_count[0],
                carrier_flow=0.0,
                carrier_gas=None,
                carrier_partial_Pa=None,
                total_pressure_Pa=cover_Pa + sum(
                    low_solution['partial_pressures_Pa'].values()
                ),
            )
        low_conductances = dict(
            low_solution.get('state', {}).get('conductance_mol_s_Pa') or {}
        )
        crossover_Pa = self._oxygen_crossover_estimate_Pa(
            records,
            cover_Pa=cover_Pa,
            area_m2=area_m2,
            reference_film_pressure_Pa=reference_film_pressure_Pa,
            oxygen_conductance_mol_s_Pa=float(
                low_conductances.get(oxygen_species, 0.0) or 0.0
            ),
            escape_conductance_mol_s_Pa=low_conductances,
        )
        holder: dict[str, Any] = {'solution': low_solution}

        def _oxygen_residual(oxygen_partial_Pa: float) -> float:
            solution = self._solve_duct_total_pressure(
                records,
                cover_Pa=cover_Pa,
                oxygen_partial_Pa=float(oxygen_partial_Pa),
                oxygen_species=oxygen_species,
                oxygen_sink_Pa=oxygen_sink_Pa,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
                conductance_at_total_pressure=conductance_at_total_pressure,
                iteration_count=iteration_count,
                cover_oxygen_Pa=cover_oxygen,
            )
            holder['solution'] = solution
            return float(oxygen_partial_Pa) - float(solution['oxygen_partial_Pa'])

        high_Pa = self._expand_increasing_residual_high_Pa(
            low_Pa=oxygen_sink_Pa,
            high_Pa=high_Pa,
            residual_at_value=_oxygen_residual,
            crossover_Pa=crossover_Pa,
            level='oxygen_partial',
        )
        root = self._bisect_monotone_surface(
            low_Pa=oxygen_sink_Pa,
            high_Pa=high_Pa,
            residual_at_value=_oxygen_residual,
            iteration_count=iteration_count,
            level='oxygen_partial',
        )
        solution = holder['solution']
        return self._nested_balance_result(
            solution,
            iteration_count=iteration_count[0],
            carrier_flow=0.0,
            carrier_gas=None,
            carrier_partial_Pa=None,
            total_pressure_Pa=cover_Pa + sum(
                solution['partial_pressures_Pa'].values()
            ),
            root=root,
        )

    def _carrier_flows_at_denominator(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        denominator_mol_s: float,
        total_pressure_Pa: float,
        oxygen_partial_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
        flow_transform: Callable[
            [Mapping[str, float]], Mapping[str, float]
        ] | None = None,
    ) -> tuple[
        dict[str, float], float, dict[str, dict[str, float | None]]
    ]:
        raw_flows: dict[str, float] = {}
        terms: dict[str, dict[str, float | None]] = {}
        for record in records:
            species = str(record['species'])
            conductance = self._surface_species_conductance_mol_s_Pa(
                record,
                total_pressure_Pa,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
            )
            equilibrium_Pa = self._surface_equilibrium_pressure_Pa(
                record, oxygen_partial_Pa
            )
            equilibrium_ref_Pa = max(0.0, float(record['p_eq_ref_Pa']))
            exponent = float(record.get('p_o2_exponent') or 0.0)
            # Premise: a well-mixed headspace has one outflow S (mol/s)
            # and mole fraction x = p/P, so the species escape is
            # x*S = p*S/P. Balance against the film law q = K(P_eq - p)
            # gives K(P_eq - p) = p*S/P. Algebra: q = K P_eq C / (K + C)
            # with C = S/P, which is q = K P_eq S / (S + K P) at p_sink=0.
            # Units: K and C are mol/(s·Pa), q is mol/s. Limits: S→∞
            # (C→∞) gives q→K P_eq, the film-limited Hertz-Knudsen rate
            # with the gas film still inside K. At S=0,P>0, q→0. At
            # S=P=0 the formula is 0/0 and its limit is path-dependent:
            # choose q=0 for the no-carrier, closed-headspace boundary,
            # consistent with S→0 at fixed P>0. The distinct P→0 limit
            # with S>0 is q→K P_eq (open vacuum vent) and is handled
            # below. C=S/P is undefined at S=P=0, so keep it unknown.
            if total_pressure_Pa > 0.0:
                escape: float | None = (
                    denominator_mol_s / total_pressure_Pa
                    if denominator_mol_s > 0.0
                    else 0.0
                )
            elif denominator_mol_s > 0.0:
                escape = math.inf
            else:
                escape = None
            if conductance <= 0.0 or equilibrium_Pa <= 0.0:
                flow = 0.0
            elif denominator_mol_s <= 0.0:
                flow = 0.0
            elif math.isinf(conductance):
                raise OverheadConfigurationError(
                    'carrier balance has no finite flow at zero surface resistance'
                )
            elif total_pressure_Pa <= 0.0:
                flow = conductance * equilibrium_Pa
            else:
                flow = (
                    conductance
                    * equilibrium_Pa
                    * denominator_mol_s
                    / (denominator_mol_s + conductance * total_pressure_Pa)
                )
                escape = denominator_mol_s / total_pressure_Pa
            raw_flows[species] = flow
            terms[species] = self._surface_balance_term(
                conductance_mol_s_Pa=conductance,
                escape_mol_s_Pa=escape,
                sink_Pa=0.0,
                equilibrium_Pa=equilibrium_Pa,
                equilibrium_ref_Pa=equilibrium_ref_Pa,
                exponent=exponent,
                oxygen_partial_Pa=float(oxygen_partial_Pa),
                flow_mol_s=flow,
            )
        flows = (
            {
                str(species): max(0.0, float(flow))
                for species, flow in flow_transform(raw_flows).items()
            }
            if flow_transform is not None
            else raw_flows
        )
        if flow_transform is not None:
            # The law terms retain the raw HKL result. Denominator and O2
            # closure use the finite-inventory average, so publish both.
            for species, term in terms.items():
                committed_flow = flows.get(species, 0.0)
                term['q_after_inventory_mol_s'] = committed_flow
                solved_flow = raw_flows.get(species, 0.0)
                if solved_flow > 0.0 and committed_flow <= 0.0:
                    record = next(
                        record
                        for record in records
                        if str(record['species']) == species
                    )
                    molar_mass_kg_mol = float(
                        record['molar_mass_kg_mol']
                    )
                    # Premise: the surface root solved a positive q, but the
                    # inventory transform omitted it. Algebra: q*M*3600 is
                    # the predicted product rate; preserve it beside the
                    # committed zero. Units are mol/s, kg/mol, and s/h, so
                    # the second field is kg/h. Limit: this typed withhold
                    # is emitted only for positive solved q and zero commit.
                    term['inventory_transform_withhold_rate_mol_s'] = (
                        solved_flow
                    )
                    term['inventory_transform_withhold_rate_kg_hr'] = (
                        solved_flow * molar_mass_kg_mol * 3600.0
                    )
        oxygen_flow = max(
            0.0,
            sum(
                float(record['nu_o2']) * flows.get(str(record['species']), 0.0)
                for record in records
            ),
        )
        return flows, oxygen_flow, terms

    def _solve_carrier_denominator(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        carrier_flow: float,
        carrier_inlet_o2_flow_mol_s: float,
        fixed_vapour_flow_mol_s: Mapping[str, float] | None,
        fixed_o2_flow_mol_s: float,
        total_pressure_Pa: float,
        oxygen_partial_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
        iteration_count: list[int],
        flow_transform: Callable[
            [Mapping[str, float]], Mapping[str, float]
        ] | None = None,
    ) -> dict[str, Any]:
        def _flows(
            denominator_mol_s: float,
        ) -> tuple[
            dict[str, float], float, dict[str, dict[str, float | None]]
        ]:
            return self._carrier_flows_at_denominator(
                records,
                denominator_mol_s=denominator_mol_s,
                total_pressure_Pa=total_pressure_Pa,
                oxygen_partial_Pa=oxygen_partial_Pa,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
                flow_transform=flow_transform,
            )

        fixed_flows: dict[str, float] = {}
        for species, raw_flow in dict(fixed_vapour_flow_mol_s or {}).items():
            flow = float(raw_flow)
            if not math.isfinite(flow) or flow < 0.0:
                raise OverheadConfigurationError(
                    'fixed surface vapour flows must be finite and nonnegative'
                )
            if flow > 0.0:
                fixed_flows[str(species)] = flow
        inlet_o2_flow = float(carrier_inlet_o2_flow_mol_s)
        fixed_oxygen_flow = float(fixed_o2_flow_mol_s)
        if any(
            not math.isfinite(value) or value < 0.0
            for value in (inlet_o2_flow, fixed_oxygen_flow)
        ):
            raise OverheadConfigurationError(
                'fixed surface oxygen flows must be finite and nonnegative'
            )
        fixed_flow = (
            carrier_flow + inlet_o2_flow + fixed_oxygen_flow
            + sum(fixed_flows.values())
        )
        # The shared denominator is total outlet molar flow: carrier plus
        # commanded O2, committed transition vapours and oxygen, variable
        # vapours, and their transition-stoichiometric O2 coproducts.
        high_flow = fixed_flow
        for record in records:
            conductance = self._surface_species_conductance_mol_s_Pa(
                record,
                total_pressure_Pa,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
            )
            equilibrium_Pa = self._surface_equilibrium_pressure_Pa(
                record, oxygen_partial_Pa
            )
            if math.isinf(conductance):
                raise OverheadConfigurationError(
                    'carrier balance has no finite flow at zero surface resistance'
                )
            species_max = max(0.0, conductance) * max(0.0, equilibrium_Pa)
            nu = max(0.0, float(record['nu_o2']))
            high_flow += (1.0 + nu) * species_max
        holder: dict[str, Any] = {}

        def _residual(denominator_mol_s: float) -> float:
            flows, oxygen_flow, terms = _flows(float(denominator_mol_s))
            holder['flows'] = flows
            holder['oxygen_flow'] = oxygen_flow
            holder['closed_form_terms'] = terms
            return (
                float(denominator_mol_s)
                - fixed_flow
                - sum(flows.values())
                - oxygen_flow
            )

        high_flow = self._expand_increasing_residual_high_Pa(
            low_Pa=fixed_flow,
            high_Pa=high_flow,
            residual_at_value=_residual,
            crossover_Pa=high_flow,
            level='carrier_denominator',
        )
        root = self._bisect_monotone_surface(
            low_Pa=fixed_flow,
            high_Pa=high_flow,
            residual_at_value=_residual,
            iteration_count=iteration_count,
            level='carrier_denominator',
        )
        if 'flows' not in holder:
            flows, oxygen_flow, terms = _flows(fixed_flow)
        else:
            flows = holder['flows']
            oxygen_flow = holder['oxygen_flow']
            terms = holder['closed_form_terms']
        denominator = float(root['partial_pressure_Pa'])
        return {
            'flows_mol_s': flows,
            'fixed_vapour_flow_mol_s': fixed_flows,
            'inlet_o2_flow_mol_s': inlet_o2_flow,
            'fixed_o2_flow_mol_s': fixed_oxygen_flow,
            'oxygen_flow_mol_s': oxygen_flow,
            'denominator_mol_s': denominator,
            'root': root,
            'closed_form_terms': terms,
        }

    def _solve_carrier_nested_surface_balance(
        self,
        *,
        records: Sequence[Mapping[str, Any]],
        cover_Pa: float,
        area_m2: float,
        reference_film_pressure_Pa: float,
        oxygen_species: str,
        carrier_flow: float,
        carrier_gas: str | None,
        iteration_count: list[int],
        carrier_inlet_o2_flow_mol_s: float = 0.0,
        fixed_vapour_flow_mol_s: Mapping[str, float] | None = None,
        fixed_o2_flow_mol_s: float = 0.0,
        flow_transform: Callable[
            [Mapping[str, float]], Mapping[str, float]
        ] | None = None,
    ) -> dict[str, Any]:
        oxygen_depends_on_partial = any(
            float(record['p_o2_exponent']) != 0.0 for record in records
        )

        def _assemble(solved: Mapping[str, Any]) -> dict[str, Any]:
            denominator = float(solved['denominator_mol_s'])
            flows = dict(solved['flows_mol_s'])
            fixed_flows = dict(solved['fixed_vapour_flow_mol_s'])
            oxygen_flow = (
                float(solved['inlet_o2_flow_mol_s'])
                + float(solved['fixed_o2_flow_mol_s'])
                + float(solved['oxygen_flow_mol_s'])
            )
            partials: dict[str, float] = {}
            if denominator > 0.0 and cover_Pa > 0.0:
                for species, flow in flows.items():
                    if flow > 0.0:
                        partials[species] = cover_Pa * flow / denominator
                for species, flow in fixed_flows.items():
                    if flow > 0.0:
                        partials[species] = (
                            partials.get(species, 0.0)
                            + cover_Pa * flow / denominator
                        )
                if oxygen_flow > 0.0:
                    partials[oxygen_species] = cover_Pa * oxygen_flow / denominator
                for species, flow in fixed_flows.items():
                    flows[species] = flows.get(species, 0.0) + flow
                if oxygen_flow > 0.0:
                    flows[oxygen_species] = oxygen_flow
                carrier_partial = cover_Pa * carrier_flow / denominator
            else:
                carrier_partial = cover_Pa
            solution = {
                'flows_mol_s': flows,
                'partial_pressures_Pa': partials,
                # Publish the root's total molar outflow so downstream
                # diagnostics can independently recover C=S/P from the exact
                # carrier + inlet + vapour + coproduct balance used here.
                'denominator_mol_s': denominator,
                'oxygen_flow_mol_s': oxygen_flow,
                'oxygen_partial_Pa': partials.get(oxygen_species, 0.0),
                'state': {
                    'regime': 'carrier_balance',
                    'status': 'ok',
                    'knudsen_number': None,
                    'conductance_mol_s_Pa': {},
                    'sink_pressures_Pa': {},
                    'flags': [],
                },
                'root': solved.get('root'),
                'closed_form_terms': {
                    str(species): dict(term)
                    for species, term in dict(
                        solved.get('closed_form_terms') or {}
                    ).items()
                    if isinstance(term, Mapping)
                },
            }
            return self._nested_balance_result(
                solution,
                iteration_count=iteration_count[0],
                carrier_flow=carrier_flow,
                carrier_gas=carrier_gas,
                carrier_partial_Pa=carrier_partial,
                total_pressure_Pa=cover_Pa,
                root=solved.get('root'),
            )

        if not oxygen_depends_on_partial or cover_Pa <= 0.0:
            solved = self._solve_carrier_denominator(
                records,
                carrier_flow=carrier_flow,
                carrier_inlet_o2_flow_mol_s=carrier_inlet_o2_flow_mol_s,
                fixed_vapour_flow_mol_s=fixed_vapour_flow_mol_s,
                fixed_o2_flow_mol_s=fixed_o2_flow_mol_s,
                total_pressure_Pa=cover_Pa,
                oxygen_partial_Pa=0.0,
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
                iteration_count=iteration_count,
                flow_transform=flow_transform,
            )
            return _assemble(solved)
        holder: dict[str, Any] = {}

        def _oxygen_residual(oxygen_partial_Pa: float) -> float:
            solved = self._solve_carrier_denominator(
                records,
                carrier_flow=carrier_flow,
                carrier_inlet_o2_flow_mol_s=carrier_inlet_o2_flow_mol_s,
                fixed_vapour_flow_mol_s=fixed_vapour_flow_mol_s,
                fixed_o2_flow_mol_s=fixed_o2_flow_mol_s,
                total_pressure_Pa=cover_Pa,
                oxygen_partial_Pa=float(oxygen_partial_Pa),
                area_m2=area_m2,
                reference_film_pressure_Pa=reference_film_pressure_Pa,
                iteration_count=iteration_count,
                flow_transform=flow_transform,
            )
            holder['solved'] = solved
            denominator = float(solved['denominator_mol_s'])
            oxygen_flow = (
                float(solved['inlet_o2_flow_mol_s'])
                + float(solved['fixed_o2_flow_mol_s'])
                + float(solved['oxygen_flow_mol_s'])
            )
            share = (
                cover_Pa * oxygen_flow / denominator
                if denominator > 0.0
                else 0.0
            )
            return float(oxygen_partial_Pa) - share

        oxygen_high_Pa = self._expand_increasing_residual_high_Pa(
            low_Pa=0.0,
            high_Pa=cover_Pa,
            residual_at_value=_oxygen_residual,
            crossover_Pa=cover_Pa,
            level='carrier_oxygen',
        )
        root = self._bisect_monotone_surface(
            low_Pa=0.0,
            high_Pa=oxygen_high_Pa,
            residual_at_value=_oxygen_residual,
            iteration_count=iteration_count,
            level='carrier_oxygen',
        )
        solved = dict(holder['solved'])
        solved['root'] = root
        return _assemble(solved)

    @staticmethod
    def _nested_balance_result(
        solution: Mapping[str, Any],
        *,
        iteration_count: int,
        carrier_flow: float,
        carrier_gas: str | None,
        carrier_partial_Pa: float | None,
        total_pressure_Pa: float,
        root: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        selected = root if root is not None else solution.get('root')
        if isinstance(selected, Mapping):
            residual_Pa = float(selected.get('residual_Pa', 0.0) or 0.0)
            tolerance_Pa = float(selected.get('tolerance_Pa', 0.0) or 0.0)
        else:
            residual_Pa = 0.0
            tolerance_Pa = 0.0
        result = {
            'partial_pressures_Pa': dict(solution['partial_pressures_Pa']),
            'flows_mol_s': dict(solution['flows_mol_s']),
            'residual_Pa': residual_Pa,
            'tolerance_Pa': tolerance_Pa,
            'iterations': int(iteration_count),
            'conductance_state': dict(solution.get('state') or {}),
            'carrier_molar_flow_mol_s': carrier_flow,
            'carrier_gas': carrier_gas,
            'carrier_partial_pressure_Pa': carrier_partial_Pa,
            'total_pressure_Pa': float(total_pressure_Pa),
            'oxygen_partial_Pa': float(solution.get('oxygen_partial_Pa', 0.0) or 0.0),
        }
        if solution.get('denominator_mol_s') is not None:
            result['denominator_mol_s'] = float(
                solution['denominator_mol_s']
            )
        terms = solution.get('closed_form_terms')
        if isinstance(terms, Mapping):
            result['closed_form_terms'] = {
                str(species): dict(term)
                for species, term in terms.items()
                if isinstance(term, Mapping)
            }
        return result

    def solve_fixed_flux_total_pressure(
        self,
        *,
        cover_pressure_Pa: float,
        state_at_total_pressure: Callable[[float], Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Bisect the duct total for a flux whose molar flows are already fixed.

        A carrier-balance probe is already the fixed-total solution and is
        returned as-is. Otherwise ``p_i=p_sink,i+q_i/C_i(P)`` and
        ``F(P)=P_cover+sum p_i-P``. The low end is the cover. The trial
        high end is the cover plus the source sum evaluated there. Inside
        one regime ``C`` does not fall with ``P``, so that trial has
        ``F<=0``. A Knudsen regime change can drop ``C``, the source sum
        rises, and the trial stays same-signed. Double from the trial
        until the residual changes sign. The increasing residual is
        ``-F``. The root is not accepted from the first regime guess.
        """

        cover_Pa = max(0.0, float(cover_pressure_Pa))
        probe = dict(state_at_total_pressure(cover_Pa))
        if probe.get('regime') == 'carrier_balance' or probe.get('status') != 'ok':
            return {
                **probe,
                'iterations': int(probe.get('iterations', 0) or 0),
                'residual_Pa': float(probe.get('residual_Pa', 0.0) or 0.0),
                'tolerance_Pa': float(probe.get('tolerance_Pa', 0.0) or 0.0),
            }
        source_at_low = sum(
            max(0.0, float(pressure))
            for pressure in dict(probe.get('partial_pressures_Pa') or {}).values()
        )
        high_Pa = cover_Pa + source_at_low
        holder: dict[str, Any] = {'state': probe}
        iteration_count = [0]

        def _residual(total_pressure_Pa: float) -> float:
            state = dict(state_at_total_pressure(float(total_pressure_Pa)))
            if state.get('status') != 'ok':
                raise OverheadConfigurationError(
                    'surface_backpressure_closed_line'
                )
            holder['state'] = state
            source_sum = sum(
                max(0.0, float(pressure))
                for pressure in dict(state.get('partial_pressures_Pa') or {}).values()
            )
            return float(total_pressure_Pa) - cover_Pa - source_sum

        if high_Pa <= cover_Pa:
            return {
                **probe,
                'iterations': 0,
                'residual_Pa': 0.0,
                'tolerance_Pa': 0.0,
            }
        # Regime change can make C fall, so the source sum at the trial
        # is not an upper bound. The anchor is that trial; twenty
        # doublings are the same safety factor as the oxygen level.
        high_Pa = self._expand_increasing_residual_high_Pa(
            low_Pa=cover_Pa,
            high_Pa=high_Pa,
            residual_at_value=_residual,
            crossover_Pa=high_Pa,
            level='fixed_flux_total_pressure',
        )
        root = self._bisect_monotone_surface(
            low_Pa=cover_Pa,
            high_Pa=high_Pa,
            residual_at_value=_residual,
            iteration_count=iteration_count,
            level='fixed_flux_total_pressure',
        )
        return {
            **holder['state'],
            'iterations': iteration_count[0],
            'residual_Pa': float(root['residual_Pa']),
            'tolerance_Pa': float(root['tolerance_Pa']),
        }

    def _crown_capture_partials(
        self,
        melt: MeltState,
        *,
        molar_flow_mol_s: Mapping[str, float],
        species_ids: tuple[str, ...] | None,
        species_formula_registry: Optional[Mapping[str, Any]],
        vapor_pressure_data: Mapping[str, Any] | None,
        declared_escape_conductance_mol_s_Pa: Mapping[str, float] | None,
        carrier_molar_flow_mol_s: float | None,
        crown_vented_species: tuple[str, ...] | None = None,
        wall_oxygen_pa: float | None = None,
    ) -> dict[str, Any]:
        """Line-of-sight crown for the Mg campaign, every species on that surface.

        Premise. CLAUDE.md §4 removes Mg and Ca on a hard-vacuum outdoor
        crown: view factor ~1, S = alpha_crown * A_crown * vbar/4, and
        co-evolved O2 vented (d-046). The crown sits over the open melt,
        so the gate is the campaign (C4), not the species. C4 sodium
        leaves to the crown with the magnesium. Na/K/Fe/SiO hours are
        not this branch; they keep the duct or the sweep.

        Algebra. vbar/4 = sqrt(R T / (2 * pi * M)). Volumetric capture
        S_vol = alpha_crown * A_crown * vbar/4. The balance uses
        C = S_vol / (R T) = alpha_crown * A_crown / sqrt(2 * pi * M * R * T)
        with T = T_crown. p_sink,i = Psat_i(T_crown). O2 uses the finite
        vent conductance and p_sink = 0, so q_O2/C_O2 does not accumulate.

        Units. sqrt(M * R * T) is kg/mol * J/(mol·K) * K under the square
        root, i.e. (kg·m/s)/mol. Dividing an area (m²) by that is
        mol·m·s/kg = mol/(s·Pa), the same unit as K and as the duct C.
        J below is mol/(m^2 s), so q is mol/s.

        Transport. Crown hours do not put K and C in series. The melt
        views the crown at view factor 1, so every molecule that leaves
        the melt reaches the crown. The crown re-emits the fraction
        (1 - alpha_crown) and evaporates its own Psat. Surface
        resistances are (1 - alpha)/(alpha * A) and the space resistance
        is 1/(A_melt * F). With F = 1::

            J = P / sqrt(2 * pi * M * R * T)
            q = A_melt * (J_melt - J_crown)
                / (1/alpha_evap
                   + (A_melt/A_crown) * (1/alpha_crown - 1))

        J_melt uses P_eq at T_melt. J_crown uses Psat at T_crown. q is
        clipped at 0: the crown does not evaporate onto the melt. The
        hour flag ``crown_flux_clipped`` records that clip. It is not
        a degraded-path key.

        The series sum 1/alpha_evap + 1/alpha_crown double-counts. It
        puts an isotropic gas at one pressure between two surfaces that
        see each other directly.

        Limits. alpha_crown = 1 and A_crown = A_melt leave the
        denominator 1/alpha_evap, so
        q = K * (P_eq - Psat * sqrt(T_melt/T_crown)) with
        K = alpha_evap * A / sqrt(2 * pi * M * R * T_melt). That is
        Langmuir emission minus the crown's own re-emission. Psat → 0
        gives the open Hertz-Knudsen rate q = K * P_eq. T_crown =
        T_melt and alpha_crown = 1 gives q = K * (P_eq - Psat).

        The published crown partial is p_i = p_sink + q_i/C_i, the
        impinging-flux equivalent pressure at the crown face, so a
        downstream consumer sees a pressure consistent with the molar
        rate and the crown conductance. It is not the series
        intermediate pressure.

        A_crown, alpha_crown, and T_crown are defaults. The flowsheet
        prose is not a setpoint. crown_geometry_defaulted is always set.
        pipe_geometry_defaulted is left as it stands; this branch does
        not clear it and does not claim the duct.
        """

        try:
            area_m2 = float(melt.melt_surface_area_m2)
        except (TypeError, ValueError):
            area_m2 = math.nan
        if not math.isfinite(area_m2) or area_m2 <= 0.0:
            raise OverheadConfigurationError(
                "crown capture requires a positive melt surface area"
            )
        try:
            melt_temperature_K = (
                float(melt.temperature_C) + CELSIUS_TO_KELVIN_OFFSET
            )
        except (TypeError, ValueError):
            melt_temperature_K = math.nan
        if not math.isfinite(melt_temperature_K) or melt_temperature_K <= 0.0:
            raise OverheadConfigurationError(
                "crown capture requires a positive melt temperature"
            )
        temperature_K, temperature_source = _mg_crown_temperature_K()
        declared = dict(declared_escape_conductance_mol_s_Pa or {})
        species_to_resolve = set(molar_flow_mol_s).union(
            str(species) for species in (species_ids or ())
        )
        extrapolations: dict[str, Any] = {}
        extrapolation_warnings: list[str] = []
        zero_limits: list[dict[str, Any]] = []
        unavailable: list[dict[str, str]] = []
        wall_unavailable: list[dict[str, str]] = []
        # Base is the stored hour partial. The vent drop q_O2 / C_vent
        # is added only when that base is a number. C_vent is
        # 1e15 mol/(s·Pa), so 1 mol/s drops 1e-15 Pa. None is not 0.
        # An oxide species then gets sink 0 and
        # sink_wall_pO2_unavailable, the same row as the duct. It does
        # not take the exact-zero full-capture limit. An elemental
        # species has no oxygen wall route and still uses the handbook
        # Psat.
        if wall_oxygen_pa is None:
            face_pO2_Pa = None
        elif getattr(melt, '_hour_wall_oxygen_cache', (None,))[0] == ('surface',):
            # The solved surface already includes the vent pressure drop.
            face_pO2_Pa = wall_oxygen_pa
        else:
            oxygen_flow_mol_s = _crown_required_nonnegative(
                "O2 molar flow",
                molar_flow_mol_s.get("O2", 0.0) or 0.0,
            )
            face_pO2_Pa = (
                float(wall_oxygen_pa)
                + oxygen_flow_mol_s / CROWN_O2_VENT_CONDUCTANCE_MOL_S_PA
            )

        def _species_sink(species_name: str) -> float | None:
            # Bound, not a computed Psat. Evaluable oxide sinks at 550 K
            # are <= 3e-13 Pa, decades below a C4 melt P_eq, so a refusal
            # uses full capture (p_sink -> 0+). q = 0 would claim no flux.
            if wall_oxygen_pa is None:
                coefficients = _crown_declared_oxygen_coefficients(
                    species_name, vapor_pressure_data,
                )
                if coefficients:
                    wall_unavailable.append({
                        "species": species_name,
                        "chosen_stage_key": PUMPED_EXHAUST_STAGE_KEY,
                        "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
                    })
                    return 0.0
            try:
                return _crown_species_sink_pa(
                    species_name,
                    temperature_K,
                    vapor_pressure_data=vapor_pressure_data,
                    extrapolations=extrapolations,
                    extrapolation_warnings=extrapolation_warnings,
                    wall_pO2_Pa=face_pO2_Pa,
                    zero_limits=zero_limits,
                )
            except OverheadConfigurationError as exc:
                unavailable.append({
                    "species": species_name,
                    "detail": str(exc),
                    "outcome": "bounded_full_capture",
                })
                return sys.float_info.min
        sinks: dict[str, float | None] = {}
        conductances: dict[str, float] = {}
        partials: dict[str, float] = {}
        vented = {
            str(name) for name in (crown_vented_species or ())
        }
        for species in sorted(species_to_resolve):
            molar_mass_g_mol = _species_molar_mass_g_mol(
                species, species_formula_registry
            )
            if molar_mass_g_mol is None or molar_mass_g_mol <= 0.0:
                raise OverheadConfigurationError(
                    f"surface backpressure requires a molar mass for {species!r}"
                )
            molar_mass_kg_mol = molar_mass_g_mol / 1000.0
            if species == "O2":
                conductance = CROWN_O2_VENT_CONDUCTANCE_MOL_S_PA
                sink_Pa: float | None = 0.0
            elif species in vented:
                # Republish of a clipped species. Sink 0 and C_vent
                # keep p = q/C_vent. Crown Psat + q/C_crown would sit
                # above the crown and the cold train would condense
                # the mass the vent just released.
                conductance = _crown_species_vent_conductance_mol_s_Pa(
                    molar_mass_kg_mol
                )
                sink_Pa = 0.0
            elif species in declared:
                conductance = float(declared[species])
                if not math.isfinite(conductance) or conductance < 0.0:
                    raise OverheadConfigurationError(
                        "declared escape conductance must be finite and nonnegative"
                    )
                sink_Pa = _species_sink(species)
            else:
                conductance = _crown_capture_conductance_mol_s_Pa(
                    alpha_crown=CROWN_ALPHA,
                    area_m2=area_m2,
                    molar_mass_kg_mol=molar_mass_kg_mol,
                    temperature_K=temperature_K,
                )
                sink_Pa = _species_sink(species)
            if conductance <= 0.0 or not math.isfinite(conductance):
                raise OverheadConfigurationError(
                    "surface_backpressure_closed_line"
                )
            conductances[species] = conductance
            sinks[species] = sink_Pa
            if sink_Pa is None:
                # No capture: Psat -> +∞, from the zero-pO2 consume-only
                # wall or from a wall law that returned +∞. The partial
                # is omitted. A refusal does not reach here; its sink is
                # the float minimum.
                continue
            partials[species] = (
                sink_Pa
                + float(molar_flow_mol_s.get(species, 0.0)) / conductance
            )
        flags = ["crown_geometry_defaulted"]
        if zero_limits:
            flags.append("crown_wall_pO2_zero_limit")
        if unavailable:
            flags.append("crown_saturation_unavailable")
        if wall_unavailable:
            flags.append("sink_wall_pO2_unavailable")
        _append_crown_sink_flags(flags, extrapolations)
        return {
            "partial_pressures_Pa": partials,
            "sink_pressures_Pa": sinks,
            "sink_extrapolations_by_species": extrapolations,
            "sink_extrapolation_warnings": extrapolation_warnings,
            "crown_wall_pO2_zero_limit": zero_limits,
            "crown_saturation_unavailable": unavailable,
            "sink_wall_pO2_unavailable": wall_unavailable,
            "crown_face_pO2_Pa": face_pO2_Pa,
            "duct_wall_pO2_Pa": wall_oxygen_pa,
            "conductance_mol_s_Pa": conductances,
            "regime": "crown_capture",
            "knudsen_number": None,
            "geometry_defaulted": False,
            "flags": flags,
            "status": "ok",
            "iterations": 0,
            "residual_Pa": 0.0,
            "carrier_molar_flow_mol_s": carrier_molar_flow_mol_s,
            "crown_geometry": {
                "A_crown_m2": area_m2,
                "alpha_crown": CROWN_ALPHA,
                "T_crown_K": temperature_K,
                "T_melt_K": melt_temperature_K,
                "T_crown_source": temperature_source,
                "defaulted_parameters": ["A_crown", "alpha_crown", "T_crown"],
                "O2_vent_conductance_mol_s_Pa": (
                    CROWN_O2_VENT_CONDUCTANCE_MOL_S_PA
                ),
            },
        }

    def surface_backpressure_partials(
        self,
        evap_flux: EvaporationFlux,
        melt: MeltState,
        train: CondensationTrain,
        *,
        cover_partials_Pa: Mapping[str, float],
        partial_pressure_guess_Pa: Mapping[str, float] | None = None,
        carrier_molar_flow_mol_s: float | None = None,
        declared_escape_conductance_mol_s_Pa: Mapping[str, float] | None = None,
        sink_pressures_Pa: Mapping[str, float] | None = None,
        vapor_pressure_data: Mapping[str, Any] | None = None,
        species_formula_registry: Optional[Mapping[str, Any]] = None,
        species_ids: tuple[str, ...] | None = None,
        carrier_gas: str | None = None,
        equilibrium_pressures_Pa: Mapping[str, float] | None = None,
        crown_vented_species: tuple[str, ...] | None = None,
        committed_overhead_mol: Mapping[str, float] | None = None,
    ) -> dict[str, Any]:
        """Build upstream surface partials from the species balance.

        A carrier throughput uses the carrier/species molar balance. PN2
        sweep recipes without a declared throughput use the explicit flagged
        default. The Mg campaign (C4) uses the line-of-sight crown. Other
        no-carrier paths use the duct balance ``q_i = C_i (p_i - p_sink,i)``.
        This is intentionally separate from :meth:`species_partial_pressures`,
        whose mole-fraction projection is still the downstream residual report.
        """
        from simulator.condensation import (
            _antoine_psat_pa,
            _stage_cold_end_temperature_K,
            stage_visit_key,
        )
        from simulator.condensation_routing import DESIGNATED_STAGE
        from simulator.transport_regime import (
            LONG_TUBE_L_OVER_D_MIN,
            KnudsenRegime,
            beskok_karniadakis_civan_conductance_m3_s,
            classify_knudsen_regime,
            dynamic_viscosity_sutherland_pa_s,
            long_tube_molecular_conductance_m3_s,
            molecular_tube_conductance_m3_s,
            poiseuille_conductance_m3_s,
        )
        from simulator.condensation import _knudsen_number

        cover = {
            str(species): max(0.0, float(pressure))
            for species, pressure in cover_partials_Pa.items()
            if math.isfinite(float(pressure)) and float(pressure) > 0.0
        }
        guess = {
            str(species): max(0.0, float(pressure))
            for species, pressure in dict(partial_pressure_guess_Pa or {}).items()
            if math.isfinite(float(pressure)) and float(pressure) > 0.0
        }
        molar_flow_mol_s: dict[str, float] = {}
        for species, raw_rate in evap_flux.species_kg_hr.items():
            rate_kg_hr = max(0.0, float(raw_rate))
            if rate_kg_hr <= 0.0:
                continue
            molar_mass_g_mol = _species_molar_mass_g_mol(
                species, species_formula_registry
            )
            if molar_mass_g_mol is None or molar_mass_g_mol <= 0.0:
                raise OverheadConfigurationError(
                    f"surface backpressure requires a molar mass for {species!r}"
                )
            molar_flow_mol_s[str(species)] = (
                rate_kg_hr / (molar_mass_g_mol / 1000.0) / 3600.0
            )

        cover_pressure_Pa = sum(cover.values())
        carrier_molar_flow_mol_s, sweep_throughput_defaulted = (
            self._resolve_surface_carrier_flow(
                melt, carrier_molar_flow_mol_s
            )
        )
        if carrier_molar_flow_mol_s is not None:
            carrier_flow = float(carrier_molar_flow_mol_s)
            if not math.isfinite(carrier_flow) or carrier_flow < 0.0:
                raise OverheadConfigurationError(
                    'carrier_molar_flow_mol_s must be finite and nonnegative'
                )
        else:
            carrier_flow = 0.0
        # The hour's stored partial. The caller's flux is transport.
        # It is not this partial. See store_hour_wall_oxygen_partial_Pa.
        wall_pO2_Pa = store_hour_wall_oxygen_partial_Pa(
            melt,
            committed_overhead_mol,
            host=getattr(self, "_wall_oxygen_host", None),
        )

        def _with_hour_wall(state: dict[str, Any]) -> dict[str, Any]:
            state["duct_wall_pO2_Pa"] = wall_pO2_Pa
            if (
                state.get("regime") == "carrier_balance"
                and wall_pO2_Pa is None
            ):
                # The carrier mixture bypasses the duct sink walk, but it
                # still feeds the wall route. List only species with declared
                # oxygen wall reactions: without a priced wall pO2 their
                # bounded sink is the pumped exhaust. The formula helper
                # returns None for elemental gases such as Na.
                rows = list(
                    state.get("sink_wall_pO2_unavailable") or []
                )
                known = {
                    str(row.get("species"))
                    for row in rows if isinstance(row, Mapping)
                }
                for name in sorted(set(species_ids)):
                    if (
                        name != "O2"
                        and name not in known
                        and _crown_declared_oxygen_coefficients(
                            name, vapor_pressure_data
                        )
                    ):
                        rows.append({
                            "species": name,
                            "chosen_stage_key": PUMPED_EXHAUST_STAGE_KEY,
                            "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
                        })
                state["sink_wall_pO2_unavailable"] = rows
                if rows:
                    flags = [
                        str(item) for item in list(state.get("flags") or [])
                    ]
                    if "sink_wall_pO2_unavailable" not in flags:
                        flags.append("sink_wall_pO2_unavailable")
                    state["flags"] = flags
            notice = getattr(melt, "_hour_wall_oxygen_notice", None)
            if not isinstance(notice, Mapping):
                return state
            reason = notice.get("reason")
            flag = notice.get("flag")
            if reason != "no_headspace_volume":
                return state
            if flag == "wall_pO2_stock_unpriced":
                flags = [
                    str(item) for item in list(state.get("flags") or [])
                ]
                if "wall_pO2_stock_unpriced" not in flags:
                    flags.append("wall_pO2_stock_unpriced")
                state["flags"] = flags
                state["wall_pO2_stock_unpriced"] = {
                    "reason": "no_headspace_volume",
                }
            elif flag == "sink_wall_pO2_unavailable":
                # A missing volume is not a missing O2 key. Keep the reason
                # on the hour even when no oxygen-dependent species flowed.
                flags = [
                    str(item) for item in list(state.get("flags") or [])
                ]
                if "sink_wall_pO2_unavailable" not in flags:
                    flags.append("sink_wall_pO2_unavailable")
                state["flags"] = flags
                stamped_rows = []
                for row in list(state.get("sink_wall_pO2_unavailable") or []):
                    if not isinstance(row, Mapping):
                        continue
                    stamped = dict(row)
                    stamped["reason"] = "no_headspace_volume"
                    stamped_rows.append(stamped)
                if stamped_rows:
                    state["sink_wall_pO2_unavailable"] = stamped_rows
                state["sink_wall_pO2_unavailable_reason"] = (
                    "no_headspace_volume"
                )
            return state

        if carrier_flow > 0.0:
            atmosphere = getattr(getattr(melt, 'atmosphere', None), 'name', '')
            default_carrier = 'N2' if atmosphere == 'PN2_SWEEP' else 'Ar'
            resolved_carrier_gas = str(
                carrier_gas
                or getattr(melt, 'background_gas_species', '')
                or default_carrier
            )
            inlet_oxygen_flow = self._surface_inlet_oxygen_flow_mol_s(
                cover,
                carrier_flow,
                resolved_carrier_gas,
            )
            if inlet_oxygen_flow > 0.0:
                molar_flow_mol_s['O2'] = (
                    molar_flow_mol_s.get('O2', 0.0) + inlet_oxygen_flow
                )
            total_species_flow = sum(molar_flow_mol_s.values())
            denominator = carrier_flow + total_species_flow
            partials = (
                {
                    species: cover_pressure_Pa * rate / denominator
                    for species, rate in molar_flow_mol_s.items()
                }
                if denominator > 0.0
                else {}
            )
            carrier_pressure_Pa = (
                cover_pressure_Pa * carrier_flow / denominator
                if denominator > 0.0
                else cover_pressure_Pa
            )
            # Premise: a well-mixed, steady exhaust has no accumulation and
            # a Na-free carrier inlet. Every gas share is n_i/S, where S is
            # carrier plus inlet O2 plus all fixed and evaporated flows;
            # multiplying by P_cover gives p_i. Units cancel in n_i/S. For
            # a vapour source, p_i=P_cover*q_i/S. Including O2 inlet and
            # coproduct in S makes the shares sum to P_cover. The sweep does
            # not add q_O2/C_vent; the crown does.
            return _with_hour_wall({
                'partial_pressures_Pa': partials,
                'carrier_partial_pressure_Pa': carrier_pressure_Pa,
                'carrier_gas': resolved_carrier_gas,
                'sink_pressures_Pa': {},
                'sink_extrapolations_by_species': {},
                'sink_extrapolation_warnings': [],
                'sink_wall_pO2_unavailable': [],
                'conductance_mol_s_Pa': {},
                'regime': 'carrier_balance',
                'knudsen_number': None,
                'geometry_defaulted': False,
                'flags': (
                    ['sweep_throughput_defaulted']
                    if sweep_throughput_defaulted
                    else []
                ),
                'status': 'ok',
                'iterations': 0,
                'residual_Pa': 0.0,
                'carrier_molar_flow_mol_s': carrier_flow,
                'duct_wall_pO2_Pa': wall_pO2_Pa,
            })

        if getattr(melt, "campaign", None) == CampaignPhase.C4:
            return _with_hour_wall(self._crown_capture_partials(
                melt,
                molar_flow_mol_s=molar_flow_mol_s,
                species_ids=species_ids,
                species_formula_registry=species_formula_registry,
                vapor_pressure_data=vapor_pressure_data,
                declared_escape_conductance_mol_s_Pa=declared_escape_conductance_mol_s_Pa,
                carrier_molar_flow_mol_s=(
                    carrier_flow if carrier_molar_flow_mol_s is not None else None
                ),
                crown_vented_species=crown_vented_species,
                wall_oxygen_pa=wall_pO2_Pa,
            ))

        sinks: dict[str, float] = {}
        sink_extrapolations_by_species: dict[str, Any] = {}
        sink_extrapolation_warnings: list[str] = []
        sink_stage_rows: list[dict[str, str]] = []
        # Species whose P_eq was not a usable number. The row names the
        # species and the stage key that was actually published.
        sink_peq_unavailable_rows: list[dict[str, str]] = []
        # Oxide hours at a known 0.0 publish the crown's existing
        # zero-limit rows. An unavailable wall pO2 is one species,
        # sink 0, and never an hour abort.
        duct_zero_limits: list[dict[str, Any]] = []
        sink_wall_pO2_unavailable_rows: list[dict[str, str]] = []
        supplied_sinks = dict(sink_pressures_Pa or {})
        declared_conductances = dict(
            declared_escape_conductance_mol_s_Pa or {}
        )
        stages_by_key = {
            str(getattr(stage, 'stage_key', '') or ''): stage
            for stage in train.stages
            if getattr(stage, 'stage_key', '')
        }
        ordered_stages = sorted(train.active_stages, key=stage_visit_key)
        # wall_pO2_Pa was priced once above, including for the sweep
        # and crown returns. A known positive cover over an empty
        # account is p_set. An unknown cover with no O2 key stays
        # unavailable. The filtered cover is not this number: it
        # drops a non-positive partial.
        equilibrium_by_species: dict[str, float] | None
        if equilibrium_pressures_Pa is None:
            equilibrium_by_species = None
        else:
            # A value that does not parse is absent. Publishing the
            # designated-stage Psat for that species clips q at 0 when
            # the collector is warmer than the melt partial, and the
            # stage-change flag stays empty. Non-finite and negative
            # values are still refused: they are numbers, not a missing
            # price.
            equilibrium_by_species = {}
            for name, raw_equilibrium in equilibrium_pressures_Pa.items():
                species_name = str(name)
                try:
                    equilibrium_value = float(raw_equilibrium)
                except (TypeError, ValueError):
                    continue
                if (
                    not math.isfinite(equilibrium_value)
                    or equilibrium_value < 0.0
                ):
                    raise OverheadConfigurationError(
                        "equilibrium partial for "
                        f"{species_name!r} must be finite and nonnegative"
                    )
                equilibrium_by_species[species_name] = equilibrium_value
        for species in sorted(set(molar_flow_mol_s).union(
            str(species) for species in (species_ids or ())
        )):
            if species in supplied_sinks:
                sinks[species] = max(0.0, float(supplied_sinks[species]))
                continue
            # O2 is the vent, not a condenser species. It keeps the
            # designated lookup (vacuum when O2 has no stage) on every
            # path, including a map that does not price it. The
            # production oxide hour adds O2 to the conductance set
            # without a condenser P_eq; flagging it would mark every
            # such hour.
            if (
                equilibrium_by_species is not None
                and species in equilibrium_by_species
                and species != "O2"
            ):
                designated = DESIGNATED_STAGE.get(species)
                (
                    captured_sink_Pa,
                    chosen_key,
                    stage_extrapolations,
                    stage_warnings,
                    stage_zero_limits,
                    wall_unavailable,
                ) = _duct_first_capturing_sink_pa(
                    species,
                    equilibrium_by_species[species],
                    ordered_stages,
                    vapor_pressure_data=vapor_pressure_data,
                    wall_pO2_Pa=wall_pO2_Pa,
                    designated_stage_key=(
                        str(designated) if designated else None
                    ),
                )
                duct_zero_limits.extend(stage_zero_limits)
                if wall_unavailable is not None:
                    # This species only. Do not record a stage change:
                    # the published key is the pumped-exhaust bound,
                    # not a condenser the walk selected.
                    sinks[species] = 0.0
                    sink_wall_pO2_unavailable_rows.append(wall_unavailable)
                    continue
                sinks[species] = max(0.0, float(captured_sink_Pa))
                if stage_extrapolations:
                    sink_extrapolations_by_species.update(stage_extrapolations)
                sink_extrapolation_warnings.extend(stage_warnings)
                if designated and chosen_key != str(designated):
                    sink_stage_rows.append({
                        "species": species,
                        "designated_stage_key": str(designated),
                        "chosen_stage_key": chosen_key,
                    })
                continue
            if equilibrium_by_species is not None and species != "O2":
                # The caller priced a map and this flowing species is
                # not on it (or its value did not parse). The designated
                # Psat is not a stand-in. Sink 0 is the pumped-exhaust
                # sink, and the hour names the species.
                sinks[species] = 0.0
                sink_peq_unavailable_rows.append({
                    "species": species,
                    "chosen_stage_key": PUMPED_EXHAUST_STAGE_KEY,
                })
                continue
            stage_key = DESIGNATED_STAGE.get(species)
            stage = stages_by_key.get(str(stage_key or ''))
            if stage is None:
                sinks[species] = 0.0  # pumped exhaust has vacuum sink
                if species != "O2":
                    # No map at all. Keep this vacuum sink and say so.
                    sink_peq_unavailable_rows.append({
                        "species": species,
                        "chosen_stage_key": PUMPED_EXHAUST_STAGE_KEY,
                    })
                continue
            T_sink_K = _stage_cold_end_temperature_K(stage)
            extrapolations: dict[str, Any] = {}
            extrapolation_warnings: list[str] = []
            try:
                p_sink = _antoine_psat_pa(
                    species,
                    T_sink_K,
                    vapor_pressure_data=vapor_pressure_data,
                    enforce_hot_train_applicability=False,
                    antoine_extrapolations=extrapolations,
                    antoine_extrapolation_warnings=extrapolation_warnings,
                )
            except Exception as exc:
                raise OverheadConfigurationError(
                    f"surface backpressure saturation unavailable for {species!r}: {exc}"
                ) from exc
            if p_sink is None or not math.isfinite(float(p_sink)):
                raise OverheadConfigurationError(
                    f"surface backpressure saturation unavailable for {species!r}"
                )
            sinks[species] = max(0.0, float(p_sink))
            if extrapolations:
                sink_extrapolations_by_species.update(extrapolations)
            sink_extrapolation_warnings.extend(extrapolation_warnings)
            if species != "O2":
                # No map at all. The designated cold-end Psat is what
                # this caller has always published. Name it. A silent
                # designated Psat is the q = 0 clip when that stage is
                # warmer than the melt partial.
                sink_peq_unavailable_rows.append({
                    "species": species,
                    "chosen_stage_key": str(stage_key),
                })

        temperature_K = float(melt.temperature_C) + CELSIUS_TO_KELVIN_OFFSET
        if not math.isfinite(temperature_K) or temperature_K <= 0.0:
            raise OverheadConfigurationError(
                'surface backpressure requires a positive gas temperature'
            )
        diameter_m = float(self.pipe_diameter_m)
        length_m = float(self.pipe_length_m)
        if (
            not math.isfinite(diameter_m)
            or diameter_m <= 0.0
            or not math.isfinite(length_m)
            or length_m <= 0.0
        ):
            flags = ['closed_line']
            if self.pipe_geometry_defaulted:
                flags.append('defaulted_duct_geometry')
            if sink_stage_rows:
                flags.append('sink_stage_differs_from_designated')
            if sink_peq_unavailable_rows:
                flags.append('sink_peq_unavailable')
            if duct_zero_limits:
                flags.append('crown_wall_pO2_zero_limit')
            if sink_wall_pO2_unavailable_rows:
                flags.append('sink_wall_pO2_unavailable')
            return _with_hour_wall({
                'partial_pressures_Pa': {},
                'sink_pressures_Pa': sinks,
                'sink_extrapolations_by_species': sink_extrapolations_by_species,
                'sink_extrapolation_warnings': sink_extrapolation_warnings,
                'sink_stage_differs_from_designated': sink_stage_rows,
                'sink_peq_unavailable': sink_peq_unavailable_rows,
                'crown_wall_pO2_zero_limit': duct_zero_limits,
                'sink_wall_pO2_unavailable': sink_wall_pO2_unavailable_rows,
                'duct_wall_pO2_Pa': wall_pO2_Pa,
                'conductance_mol_s_Pa': {},
                'regime': 'unavailable',
                'knudsen_number': None,
                'geometry_defaulted': bool(self.pipe_geometry_defaulted),
                'flags': flags,
                'status': 'closed_line',
                'iterations': 0,
                'residual_Pa': math.inf,
            })

        upstream_total_guess_Pa = cover_pressure_Pa + sum(guess.values())
        carrier_gas = str(
            carrier_gas or getattr(melt, 'background_gas_species', '') or 'N2'
        )
        knudsen_number = _knudsen_number(
            upstream_total_guess_Pa,
            temperature_K,
            diameter_m,
            carrier_gas=carrier_gas,
        )
        regime = classify_knudsen_regime(knudsen_number)
        species_to_resolve = set(molar_flow_mol_s).union(
            str(species) for species in (species_ids or ())
        )
        geometry_defaulted = bool(self.pipe_geometry_defaulted)
        flags = []
        if regime is KnudsenRegime.FREE_MOLECULAR:
            flags.append('molecular_flow')
            if (
                length_m / diameter_m < LONG_TUBE_L_OVER_D_MIN
                and species_to_resolve - set(declared_conductances)
            ):
                # The repository's Clausing asymptote is certified at L/D>=10.
                # Keep the same 4d/(3L) prediction for the shipped 8.33
                # geometry, but surface its out-of-domain use instead of
                # pretending it is certified. The extrapolation below is
                # capped at the orifice, so the value passed on is in (0, 1].
                flags.append('molecular_long_tube_extrapolation')
        elif regime is KnudsenRegime.TRANSITIONAL:
            flags.append('transitional_flow')
        if geometry_defaulted:
            flags.append('defaulted_duct_geometry')
        if sink_extrapolations_by_species:
            flags.append('sink_pressure_extrapolation')
        if sink_stage_rows:
            flags.append('sink_stage_differs_from_designated')
        if sink_peq_unavailable_rows:
            flags.append('sink_peq_unavailable')
        if duct_zero_limits:
            flags.append('crown_wall_pO2_zero_limit')
        if sink_wall_pO2_unavailable_rows:
            flags.append('sink_wall_pO2_unavailable')
        # Isothermal laminar flow in a round tube has local speed
        # S = pi*d^4*p/(128*mu*L) [m^3/s]. Integrating p dp gives
        # (Pup^2-Pdown^2)/2 = Pmean*(Pup-Pdown). The cover is common
        # to both ends, and the exhaust retains the condenser sinks.
        # Thus Pmean tends to Pup/2 for a vacuum exhaust. The same
        # speed feeds the molar balance below and the ledger withdrawals.
        downstream_total_Pa = cover_pressure_Pa + sum(sinks.values())
        mean_pressure_Pa = max(
            1.0e-12,
            0.5 * (upstream_total_guess_Pa + downstream_total_Pa),
        )
        dynamic_viscosity_Pa_s = dynamic_viscosity_sutherland_pa_s(
            temperature_K
        )
        conductances: dict[str, float] = {}
        partials: dict[str, float] = {}
        for species in sorted(species_to_resolve):
            molar_rate_mol_s = molar_flow_mol_s.get(species, 0.0)
            molar_mass_g_mol = _species_molar_mass_g_mol(
                species, species_formula_registry
            )
            if molar_mass_g_mol is None or molar_mass_g_mol <= 0.0:
                raise OverheadConfigurationError(
                    f"surface backpressure requires a molar mass for {species!r}"
                )
            molar_mass_kg_mol = molar_mass_g_mol / 1000.0
            if species in declared_conductances:
                conductance = float(declared_conductances[species])
                if not math.isfinite(conductance) or conductance < 0.0:
                    raise OverheadConfigurationError(
                        'declared escape conductance must be finite and nonnegative'
                    )
            elif regime is KnudsenRegime.FREE_MOLECULAR:
                if length_m / diameter_m >= LONG_TUBE_L_OVER_D_MIN:
                    speed_m3_s = long_tube_molecular_conductance_m3_s(
                        diameter_m,
                        length_m,
                        temperature_K,
                        molar_mass_kg_mol,
                        knudsen_number=knudsen_number,
                    )
                else:
                    # Premise: Clausing's long-tube asymptote is tau=4d/(3L),
                    # certified for L/D>=10. The shipped L/D=8.33 geometry
                    # gives tau=4/(3*8.33)≈0.160, still below the orifice.
                    # A throat wider than about 4L/3 (the 10 m² test throat
                    # at L=1 m) makes the bare asymptote larger than 1.
                    # Algebra: a tube cannot transmit more than the aperture,
                    # so the flagged extrapolation is tau=min(1, 4d/(3L)).
                    # At L/D=4/3 both expressions equal 1, so the cap is
                    # continuous there. The in-domain owner still refuses
                    # L/D<10; this cap is only the extrapolation. Units:
                    # d/L and tau are dimensionless. The tube owner returns
                    # area[m²] * thermal speed[m/s] * tau, hence m³/s.
                    # As L/d grows, tau→0 and the certified branch takes
                    # over at L/D=10. The shipped 8.33 value is unchanged
                    # because min(1, 0.160)=0.160.
                    transmission_probability = min(
                        1.0,
                        4.0 * diameter_m / (3.0 * length_m),
                    )
                    speed_m3_s = molecular_tube_conductance_m3_s(
                        diameter_m,
                        length_m,
                        temperature_K,
                        molar_mass_kg_mol,
                        transmission_probability=transmission_probability,
                        knudsen_number=knudsen_number,
                    )
            elif regime is KnudsenRegime.TRANSITIONAL:
                speed_m3_s = beskok_karniadakis_civan_conductance_m3_s(
                    diameter_m,
                    length_m,
                    mean_pressure_Pa,
                    dynamic_viscosity_Pa_s,
                    knudsen_number=knudsen_number,
                )
            else:
                speed_m3_s = poiseuille_conductance_m3_s(
                    diameter_m,
                    length_m,
                    mean_pressure_Pa,
                    dynamic_viscosity_Pa_s,
                )
            # Premise: q_i is mol/s and duct speed S_i converts pressure
            # difference to volumetric throughput. Algebra: q_i = S_i Δp/(RT),
            # so C_i=S_i/(RT) in mol/(s Pa). The same q_i in kg/hr becomes
            # mol/s by dividing by M_i [kg/mol] and 3600 s/hr. In the
            # molecular limit S_i is pressure-independent; in continuum and
            # transitional flow the existing conductance owner uses mean P.
            # Thus p_i=p_sink+q_i/C_i tends to p_sink as q_i→0; for positive
            # net evaporation q_i=K_i(P_eq-p_i)>0 implies p_i<P_eq.
            if species not in declared_conductances:
                conductance = speed_m3_s / (GAS_CONSTANT * temperature_K)
            conductances[species] = conductance
            if conductance <= 0.0 or not math.isfinite(conductance):
                return _with_hour_wall({
                    'partial_pressures_Pa': {},
                    'sink_pressures_Pa': sinks,
                    'sink_extrapolations_by_species': sink_extrapolations_by_species,
                    'sink_extrapolation_warnings': sink_extrapolation_warnings,
                    'sink_stage_differs_from_designated': sink_stage_rows,
                    'sink_peq_unavailable': sink_peq_unavailable_rows,
                    'crown_wall_pO2_zero_limit': duct_zero_limits,
                    'sink_wall_pO2_unavailable': sink_wall_pO2_unavailable_rows,
                    'duct_wall_pO2_Pa': wall_pO2_Pa,
                    'conductance_mol_s_Pa': conductances,
                    'regime': regime.value,
                    'knudsen_number': knudsen_number,
                    'geometry_defaulted': geometry_defaulted,
                    'flags': [*flags, 'closed_line'],
                    'status': 'closed_line',
                    'iterations': 0,
                    'residual_Pa': math.inf,
                })
            partials[species] = sinks[species] + molar_rate_mol_s / conductance

        return _with_hour_wall({
            'partial_pressures_Pa': partials,
            'sink_pressures_Pa': sinks,
            'sink_extrapolations_by_species': sink_extrapolations_by_species,
            'sink_extrapolation_warnings': sink_extrapolation_warnings,
            'sink_stage_differs_from_designated': sink_stage_rows,
            'sink_peq_unavailable': sink_peq_unavailable_rows,
            'crown_wall_pO2_zero_limit': duct_zero_limits,
            'sink_wall_pO2_unavailable': sink_wall_pO2_unavailable_rows,
            'duct_wall_pO2_Pa': wall_pO2_Pa,
            'conductance_mol_s_Pa': conductances,
            'regime': regime.value,
            'knudsen_number': knudsen_number,
            'geometry_defaulted': geometry_defaulted,
            'flags': flags,
            'status': 'ok',
            'iterations': 0,
            'residual_Pa': 0.0,
            'carrier_molar_flow_mol_s': (
                carrier_flow if carrier_molar_flow_mol_s is not None else None
            ),
        })

    def _update_finite_headspace(self, gas: OverheadGas, melt: MeltState,
                                 overhead_holdup_mol: Mapping[str, float],
                                 *,
                                  actual_O2_kg_hr: float,  # kg/hr — melt/offgas O2 mass flow
                                  actual_O2_mol_hr: Optional[float],  # mol/hr — melt/offgas O2 molar flow
                                  mre_anode_O2_mol_hr: float) -> None:  # mol/hr — MRE anode O2 flow
        partials_bar = self._compute_partial_pressures(  # bar — species partial pressures
            overhead_holdup_mol,
            gas.headspace_volume_m3,
            gas.headspace_temperature_K,
        )
        gas.pressure_mbar = sum(partials_bar.values()) * 1000.0  # mbar — total pressure; bar -> mbar
        gas.composition.update({
            species: p_bar * 1000.0  # mbar — species partial pressure; bar -> mbar
            for species, p_bar in partials_bar.items()  # bar — species partial pressure
            if p_bar > 0.0
        })

        atmosphere_name = getattr(melt.atmosphere, 'name', '')
        if atmosphere_name == 'CO2_BACKPRESSURE' and melt.p_total_mbar > 0:
            gas.pressure_mbar = max(gas.pressure_mbar, melt.p_total_mbar)  # mbar — CO2 total pressure floor
            for species, partial_mbar in cover_gas_partial_pressures(
                melt.ambient_atmosphere, melt.p_total_mbar,
            ).items():
                gas.composition[species] = max(gas.composition.get(species, 0.0), partial_mbar)
        elif atmosphere_name in {'PN2_SWEEP', 'ARGON_FLOW'} and melt.p_total_mbar > 0:
            gas.pressure_mbar = max(gas.pressure_mbar, melt.p_total_mbar)  # mbar — sweep total pressure floor
            # Kr audit 2026-07-25: same stamped-carrier fix as the
            # no-headspace branch above.
            _sweep_key = (
                getattr(melt, 'background_gas_species', '')
                or ('Ar' if atmosphere_name == 'ARGON_FLOW' else 'N2')
            )
            gas.composition[_sweep_key] = max(
                gas.composition.get(_sweep_key, 0.0),
                max(0.0, melt.p_total_mbar - melt.pO2_mbar))  # mbar — sweep balance partial pressure

        # 0.5.3 Phase A1 (2026-05-28): commanded-pO2 floor mirror. The legacy
        # no-headspace branch (above) writes `gas.composition['O2'] = max(...,
        # melt.pO2_mbar)` so a recipe pO2 setpoint always survives. Without the
        # mirror here, the holdup-derived O2 partial would override the setpoint
        # for actively-controlled atmospheres. Only apply in O2-controlled modes:
        # an uncontrolled HARD_VACUUM / PN2_SWEEP run must NOT get a synthetic
        # O2 floor (matches the design intent at equilibrium.py:9-12).
        #
        # Phase A chunk-review P1 (codex 2026-05-28): also raise the reported
        # total pressure to at least the commanded pO2 floor. Pre-fix the
        # holdup-derived total could be 0.0 mbar while the O2 partial was
        # forced to e.g. 1.5 mbar — an impossible gas state (P_total < pO2).
        # The runner fixture ``ci_carbonaceous_chondrite_C2B_12h.json`` carried
        # ``P_total_bar=0`` with ``pO2_bar=0.0015`` as visible evidence. Fix
        # mirrors the CO2_BACKPRESSURE / PN2_SWEEP branches above: when the
        # commanded atmosphere demands a non-zero pO2, the reported total
        # must accommodate it.
        if atmosphere_name in {
            'CONTROLLED_O2',
            'CONTROLLED_O2_FLOW',
            'O2_BACKPRESSURE',
        }:
            reported_o2_mbar = self._stored_wall_oxygen_report_mbar(
                melt, overhead_holdup_mol,
            )
            if reported_o2_mbar is not None:
                gas.composition['O2'] = max(
                    gas.composition.get('O2', 0.0), reported_o2_mbar,
                )
            if melt.pO2_mbar is not None and melt.p_total_mbar is not None:
                gas.pressure_mbar = max(  # mbar — controlled total pressure floor
                    gas.pressure_mbar, melt.pO2_mbar, melt.p_total_mbar)  # mbar — controlled total pressure floor
                background_species = str(
                    getattr(melt, 'background_gas_species', '') or '').strip()
                if background_species and background_species.upper() != 'O2':
                    background_fraction = float(  # dimensionless — background gas mole fraction
                        getattr(melt, 'background_gas_mole_fraction', 1.0) or 0.0)
                    gas.composition[background_species] = max(  # mbar — background gas partial pressure
                        gas.composition.get(background_species, 0.0),
                        controlled_background_partial_pressure(
                            melt.p_total_mbar, melt.pO2_mbar, background_fraction,
                        ),  # mbar — background gas partial pressure share
                    )

    @staticmethod
    def _reset_gas(gas: OverheadGas) -> None:
        gas.pressure_mbar = 0.0  # mbar — reset total overhead pressure
        gas.composition.clear()
        gas.turbine_flow_kg_hr = 0.0  # kg/hr — reset O2 turbine mass flow
        gas.turbine_flow_mol_hr = 0.0  # mol/hr — reset O2 turbine molar flow
        gas.pipe_conductance_kg_hr = 50.0  # kg/hr — legacy reset pipe mass-flow capacity
        gas.turbine_limited = False  # dimensionless bool — reset turbine capacity flag
        gas.O2_vented_kg_hr = 0.0  # kg/hr — reset vented O2 mass flow
        gas.O2_vented_mol_hr = 0.0  # mol/hr — reset vented O2 molar flow
        gas.melt_offgas_O2_mol_hr = 0.0  # mol/hr — reset melt/offgas O2 source flow
        gas.mre_anode_O2_mol_hr = 0.0  # mol/hr — reset MRE anode O2 source flow
        gas.turbine_utilization_pct = 0.0  # percent — reset turbine utilization
        gas.turbine_shaft_power_kW = 0.0  # kW — reset turbine shaft power
        gas.evap_exceeds_transport = False  # dimensionless bool — reset transport over-capacity flag
        gas.transport_saturation_pct = 0.0  # percent — reset pipe capacity used
        gas.transport_binding_cause = 'pipe'
        gas.stage_area_geometry_provenance_notice.clear()

    @staticmethod
    def _compute_partial_pressures(holdup_mol: Mapping[str, float],  # mol by species — gas holdup
                                   volume_m3: float,  # m³ — gas volume
                                   temperature_K: float) -> dict[str, float]:  # K — gas temperature
        if volume_m3 <= 0.0 or temperature_K <= 0.0:
            return {}
        scale = GAS_CONSTANT * temperature_K / (volume_m3 * PA_PER_BAR)  # bar/mol — ideal-gas pressure factor; Pa -> bar
        return {
            str(species): max(0.0, float(mol)) * scale  # bar — species partial pressure
            for species, mol in dict(holdup_mol or {}).items()  # mol — species gas holdup
            if max(0.0, float(mol)) > 0.0
        }

    def _resolve_headspace_volume(self, explicit: Optional[float]) -> float:  # m³ or None — explicit volume override
        if not self._finite_headspace_enabled:
            return 0.0
        if explicit is not None:
            return _required_positive_finite_float(
                explicit,
                'headspace.volume_m3',
            )  # m³ — explicit finite headspace volume
        if self._headspace_volume_m3 is not None:
            return _required_positive_finite_float(
                self._headspace_volume_m3,
                'headspace.volume_m3',
            )  # m³ — configured finite headspace volume
        raise OverheadConfigurationError(
            'finite headspace requires a positive configured volume_m3'
        )

    def _headspace_temperature_K(self, melt: MeltState) -> float:
        melt_T_K = float(melt.temperature_C) + CELSIUS_TO_KELVIN_OFFSET  # K — melt temperature; °C -> K
        offset = self._temperature_offset_K  # K or None — configured headspace temperature offset
        if offset is not None:
            return max(1.0, melt_T_K + float(offset))  # K — offset headspace temperature with 1 K floor
        if self._temperature_model == 'lumped':
            return max(1.0, melt_T_K - 100.0)  # K — lumped headspace 100 K below melt with 1 K floor
        return max(1.0, melt_T_K)  # K — melt-coupled headspace temperature with 1 K floor

    def _resolve_bleed_conductance(self, derived_kg_s: float,  # kg/s — derived mass-flow capacity
                                   explicit: Optional[float]) -> float:  # kg/s or None — explicit mass-flow override
        if explicit is not None:
            return max(0.0, float(explicit))  # kg/s — explicit bleed mass-flow capacity
        if self._conductance_override is not None:
            return max(0.0, float(self._conductance_override))  # kg/s — configured bleed mass-flow capacity
        if self._bleed_model == 'constant':
            return max(0.0, float(derived_kg_s))  # kg/s — constant bleed mass-flow capacity
        return max(0.0, float(derived_kg_s))  # kg/s — derived Poiseuille bleed mass-flow capacity

    def _resolve_downstream_pressure(self, melt: MeltState,
                                     explicit: Optional[float]) -> float:  # bar or None — explicit downstream pressure
        if explicit is not None:
            return self._finite_nonnegative_downstream_pressure_bar(
                explicit, 'p_downstream_bar')  # bar — explicit downstream/reference pressure
        if self._downstream_pressure_override is not None:
            return self._finite_nonnegative_downstream_pressure_bar(
                self._downstream_pressure_override,
                'overhead_headspace.downstream_pressure_bar',
            )  # bar — configured downstream/reference pressure
        atmosphere_name = getattr(melt.atmosphere, 'name', '')
        if atmosphere_name in {
            'CONTROLLED_O2',
            'CONTROLLED_O2_FLOW',
            'O2_BACKPRESSURE',
        }:
            # Without a live flux there is no controlled-flow pressure drop to
            # invert. The zero-flow diagnostic limit is P2=P1; runtime callers
            # receive the derived value from controlled_o2_transport_capacity.
            return max(0.0, float(melt.p_total_mbar) / 1000.0)
        return 0.0  # bar — vacuum downstream/reference pressure

    @staticmethod
    def _finite_nonnegative_downstream_pressure_bar(
        value: Any,
        field: str,
    ) -> float:
        try:
            pressure_bar = float(value)
        except (TypeError, ValueError) as exc:
            raise OverheadConfigurationError(
                f'{field} must be finite, got {value!r}'
            ) from exc
        if not math.isfinite(pressure_bar):
            raise OverheadConfigurationError(
                f'{field} must be finite, got {value!r}'
            )
        return max(0.0, pressure_bar)

    def _pipe_conductance(
        self,
        p_upstream_Pa: float,  # Pa — allowed upstream pipe pressure
        T_C: float,  # °C — pipe gas temperature
        *,
        p_downstream_Pa: float = 0.0,  # Pa — downstream/reference pressure
        species_kg_for_M_avg: Optional[Mapping[str, float]] = None,  # kg or kg/hr by species — M_avg basis
    ) -> float:
        """
        Compressible Poiseuille mass-flow capacity of the collection pipe.

        At millibar pressures and 1400+°C, the flow is in the
        viscous regime (Knudsen number Kn << 0.01).

        Args:
            p_upstream_Pa: Allowed upstream pressure in the pipe (Pa)
            T_C:       Pipe temperature (°C)
            species_kg_for_M_avg: optional mapping of species → mass
                for deriving the live mole-weighted M_avg. Pass the
                evap-flux species mass-rate to track real-recipe
                composition. ``None`` / empty falls back to
                ``DEFAULT_PIPE_M_AVG_KG_MOL`` (~0.040 kg/mol) which
                matches the historical hardcoded value.

        Returns:
            Conductance in kg/s (mass-flow capacity)

        0.5.4 W7 (CW5 historical-audit closure): the mass-conductance
        density used to derive a hardcoded ``M_avg = 0.040 kg/mol``
        "mix of SiO, Fe, Na vapors ~40 g/mol" magic number. Real
        recipes span ~0.023 (alkali sweep, Na ~23 g/mol) to ~0.046
        (Fe vapor, ~56 g/mol mixed with O2 ~32) — a factor-of-2 in
        conductance that pre-W7 was hidden behind the placeholder.
        The mole-weighted average is computed from the passed
        species mixture; legacy callers without the kwarg get the
        documented fallback.
        """
        d = self.pipe_diameter_m  # m — pipe inner diameter
        L = self.pipe_length_m  # m — pipe length

        # Direct-helper invalid-input contract: T_K, L, d, and both pressures
        # must be finite, with T_K/L/d positive. A NaN evades ordinary <=
        # comparisons, while infinite pressure makes the pressure-square law
        # report infinite capacity; either result is a meaningless scientific
        # verdict. Fail closed to 0.0 here (the public transport estimator
        # raises OverheadConfigurationError earlier). Negative pressure remains
        # the existing zero-pressure clamp; this preserves valid arithmetic.
        try:
            T_K = float(T_C) + CELSIUS_TO_KELVIN_OFFSET  # K — pipe gas temperature; °C -> K
            L = float(L)  # m — validated pipe length
            d = float(d)  # m — validated pipe inner diameter
            p_upstream_Pa = float(p_upstream_Pa)  # Pa — candidate upstream pressure
            p_downstream_Pa = float(p_downstream_Pa)  # Pa — candidate downstream pressure
        except (TypeError, ValueError):
            return 0.0
        if (
            not all(math.isfinite(value) for value in (
                T_K, L, d, p_upstream_Pa, p_downstream_Pa,
            ))
            or T_K <= 0.0
            or L <= 0.0
            or d <= 0.0
        ):
            return 0.0
        p_upstream_Pa = max(0.0, p_upstream_Pa)  # Pa — clamped upstream pressure
        p_downstream_Pa = max(0.0, p_downstream_Pa)  # Pa — clamped downstream pressure

        # Provisional N₂-like correlation: η=1.8e-5*(T/300 K)^0.7 Pa·s.
        # The temperature ratio and exponent are dimensionless. It recovers
        # 1.8e-5 Pa·s at 300 K and gives 6.243e-5 Pa·s at 1773.15 K
        # (1500 °C); the positive exponent makes viscosity increase with T.
        eta = self._gas_dynamic_viscosity_Pa_s(T_K)  # Pa·s — dynamic viscosity

        # BH-163 provenance: this closes the finite-headspace pipe-conductance
        # defect. The old path used a legacy constant M_avg = 0.040 kg/mol,
        # mis-weighting light species (pure Na off by ~1.74x); this now uses
        # the real evaporating species mix.
        M_avg = _mean_molar_mass_kg_mol(  # kg/mol — mole-weighted gas molar mass
            species_kg_for_M_avg,
            fallback_engagement_recorder=(
                self._record_pipe_m_avg_fallback_engagement
            ),
            species_formula_registry=self.species_formula_registry,
        )
        # F-112 derivation:
        # premise: compressible laminar pipe mass flow is proportional to
        # (P_up^2 - P_down^2), not P_up^2 unless the downstream reference is
        # vacuum.
        # algebra: capacity = C * max(P_up^2 - P_down^2, 0).
        # unit check: Pa^2 enters the Poiseuille numerator and the remaining
        # constants reduce the result to kg/s.
        # sanity: P_down=0 preserves the legacy vacuum result; P_down>=P_up
        # yields zero forward capacity instead of imaginary/negative flow.
        return compressible_poiseuille_mass_flow(
            d,
            L,
            M_avg,
            eta,
            T_K,
            p_upstream_Pa,
            p_downstream_Pa,
        )

    @staticmethod
    def _gas_dynamic_viscosity_Pa_s(T_K: float) -> float:
        return gas_dynamic_viscosity_Pa_s(T_K)

    def _vapor_pressure_mbar_from_flux(
        self,
        total_evap_kg_s: float,  # kg/s — evaporation mass flow
        T_C: float,  # °C — pipe gas temperature
        *,
        p_downstream_bar: float = 0.0,  # bar — downstream/reference pressure
        species_kg_for_M_avg: Optional[Mapping[str, float]] = None,  # kg or kg/hr by species — M_avg basis
    ) -> float:
        """Invert the shared compressible Poiseuille law."""

        try:
            F_kg_s = float(total_evap_kg_s)  # kg/s — candidate vapor mass throughput
            T_K = float(T_C) + CELSIUS_TO_KELVIN_OFFSET  # K — pipe gas temperature
            d = float(self.pipe_diameter_m)  # m — throat-equivalent diameter
            L = float(self.pipe_length_m)  # m — throat/pipe length
            p_downstream_bar = float(p_downstream_bar)  # bar — candidate downstream pressure
        except (TypeError, ValueError):
            return 0.0
        if (
            not all(math.isfinite(value) for value in (
                F_kg_s, T_K, d, L, p_downstream_bar,
            ))
            or F_kg_s <= 0.0
        ):
            return 0.0
        F_kg_s = max(0.0, F_kg_s)  # kg/s — nonnegative vapor mass throughput
        M_avg = _mean_molar_mass_kg_mol(  # kg/mol — mole-weighted gas molar mass
            species_kg_for_M_avg,
            fallback_engagement_recorder=(
                self._record_pipe_m_avg_fallback_engagement
            ),
            species_formula_registry=self.species_formula_registry,
        )
        if (
            not math.isfinite(M_avg)
            or T_K <= 0.0
            or d <= 0.0
            or L <= 0.0
            or M_avg <= 0.0
        ):
            return 0.0
        eta = self._gas_dynamic_viscosity_Pa_s(T_K)  # Pa·s — dynamic viscosity
        numerator = (
            COMPRESSIBLE_POISEUILLE_DENOMINATOR
            * eta
            * L
            * GAS_CONSTANT
            * T_K
            * F_kg_s
        )
        denominator = math.pi * M_avg * d**4
        if denominator <= 0.0:
            return 0.0
        p_downstream_Pa = max(0.0, p_downstream_bar) * PA_PER_BAR  # Pa — bar -> Pa
        # F-112 inverse derivation:
        # premise: F = C * (P_up^2 - P_down^2).
        # algebra: P_up = sqrt(F / C + P_down^2).
        # unit check: numerator/denominator is Pa^2, and P_down^2 is Pa^2.
        # sanity: zero downstream reproduces the legacy sqrt(F/C); non-zero
        # downstream raises the required upstream pressure for the same flow.
        pressure_Pa = math.sqrt(  # Pa — upstream pressure from pressure-square balance
            max(0.0, numerator / denominator + p_downstream_Pa**2)
        )
        return pressure_Pa / 100.0  # mbar — Pa -> mbar
