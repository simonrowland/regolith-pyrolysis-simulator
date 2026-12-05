"""
Condensation Train Model
=========================

★ TIER 2: SCIENTIST-READABLE ★

Models vapor flow through the 8-stage metals condensation train.
Each stage operates at a fixed temperature range and preferentially
collects species whose condensation temperature falls within that range.

Train topology (metals train, active C2A onward):
    Stage 0  Hot duct (>1400°C)      — IR spectroscopy. ``route()`` still
             walks this stage through ``_condensation_efficiency``. The
             default area map (``STAGE_AREA_KEY_BY_STAGE_NUMBER`` /
             setpoints ``stage_area_ratios``) names stages 1-4 and
             terminal, so Stage 0 has no configured capture area and
             eta takes the no-area zero. A configured Stage-0 area
             admits species whose routing temperature sits in the
             default 1400-1600°C band (Ti at 1500°C in
             ``CONDENSATION_TEMPS_C``).
    Stage 1  Fe condenser (1100°C wall) — designated Fe stage. This
             module does not model Fe phase or a sump. Equal band
             endpoints are that wall. Elemental Fe melts at 1538°C
             (1811 K), above this wall.
    Stage 2  Cr oxide harvester (1100-1300°C) — Cr2O3 product cartridge
    Stage 3  SiO zone (900-1200°C)   — fused silica on removable baffles.
             SiO capture here is *operator-controlled*.
             ``stir_state.radial`` is mapped to a heuristic
             Sherwood multiplier. The shared wall-pressure owner supplies
             the reactive Si/SiO2 product limit at or below the declared
             SiO routing temperature; unavailable inputs remain refusals.
             Stage-3 capture has no axial stirring suppression gate.
    Stage 4  Na collector (250°C wall) — Na/Mg. The alkali freeze-out
             cartridge is stage 4 sub_order 1 (key stage_4b_k_trap).
    Stage 5  Vortex dust filter (200-350°C) — entrained particle capture
    Stage 6  Turbine-compressor      — pressure regulation, pO₂ control
    Stage 7  Turbine outlet monitor — terminal ledger owns O2 storage

A separate volatiles train handles C0/C0b products and is sealed
by a gate valve after devolatilisation.

Key physics:
    Each band strip has its own conductance and saturation pressure. The
    shared inventory follows dp/dt = -(RT/V)*sum_i(k_i*A_i*max(p-P_sat,i,0));
    _condensation_efficiency integrates the piecewise-exponential segments.
    N_stage is the residence-sized inventory from molar throughput, not
    an hourly mass. Equal strip saturation pressures reduce to the former
    single-exponential capture balance exactly.
    Walls and stages remove vapor in physical order; every capture stays
    at its location and the remainder goes to terminal offgas.
    Designation does not decide capture. Each stage applies the same
    saturation law to every condensable species that reaches it. A
    species with no saturation model at that temperature stays a typed
    pass-through. Off-design mass is that stage's impurity. Product
    routing stays the designated-stage registry.

The Fe → SiO separation (Stage 1 → Stage 3):
    Default Stage 1 wall is 1100°C; Stage 3 is 900-1200°C
    (``CondensationTrain.create_default``). Whether vapor lands on a
    stage is the wall saturation pressure on that band, not a species
    allow-list. SiO's designated product stage remains Stage 3.
    This module does not model Fe melting, a sump, a chevron droplet
    separator, or a radiation-gap thermal break.
    A Stage-1 wall at or above 1100°C keeps SiO off the Fe tap. The
    live gate is the point routing temperature plus the midpoint
    P_sat contract.
    Capture and impurity fractions are outputs of flux, physical area,
    residence time, pressure, and inlet rate; this module does not impose
    fixed Fe-carryover or early-SiO percentages.
"""

from __future__ import annotations

from simulator.condensation_routing import (
    STAGE3_BYPASS_SEGMENT_NAME,
    active_collector_stage_number,
    pipe_segment_name,
)

import copy
import math
import warnings
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from functools import lru_cache
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict

import yaml

from engines.antoine import (
    _AntoineCoefficientRefusal,
    _antoine_log10_pressure,
    _read_antoine_coefficients,
)
from simulator.alpha_kinetics import (
    ALPHA_AUTHORITY_STATUS_FIELD,
    ANALYTICAL_UPPER_BOUND_ALPHA_STATUS,
    AlphaSpecError,
    parse_alpha_value,
)
from simulator.backend_names import (
    ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
    canonical_backend_name,
)
from simulator.transport_constants import (
    CARRIER_GAS_PROPERTIES,
    CarrierGasProperties,
    COLLISION_DIAMETERS_M,
    FREE_MOLECULAR_KNUDSEN_MIN,
    N2_COLLISION_DIAMETER_M,
    VISCOUS_KNUDSEN_MAX,
)
from simulator.transport_regime import (
    KnudsenRegime,
    _minimum_pressure_pa_for_knudsen,
    _single_species_mean_free_path_m_unchecked,
    classify_knudsen_regime,
    dynamic_viscosity_sutherland_pa_s,
    single_species_mean_free_path_m,
)
from simulator.physical_constants import (
    AVOGADRO,
    BOLTZMANN,
    CELSIUS_TO_KELVIN_OFFSET,
    GAS_CONSTANT_10SIG,
    STANDARD_ATMOSPHERE_PA,
    PA_PER_BAR,
)
from simulator.nucleation import (
    ETA_ROLE_UPPER_BOUND,
    NOTICE_FOG,
    NOTICE_UNEVALUABLE,
    NucleationInputError,
    fog_capture_code,
    nucleation_rate,
)
from simulator.accounting.queries import (
    wall_deposit_candidate_for_surface_kg as query_wall_deposit_candidate_for_surface_kg,
    wall_deposit_candidate_kg as query_wall_deposit_candidate_kg,
    wall_deposit_candidates_by_segment_kg as query_wall_deposit_candidates_by_segment_kg,
)
from simulator.config import load_config_bundle
from simulator.accounting.formulas import resolve_species_formula
from simulator.coating_rate import continuous_wall_deposition_flux
from simulator.scalar_boundary import is_declared_real_scalar
from simulator.yaml_cache import load_cached_safe_yaml
from simulator.core import (
    CondensationTrain, CondensationStage, EvaporationFlux, MeltState,
)
from simulator.lab_geometry import (
    LAB_GEOMETRY_SCALE,
    LabGeometry,
    LabGeometryError,
    parse_lab_geometry,
    require_lab_pipe_diameter,
)
from simulator.condensation_routing import (
    K_TRAP_STAGE_KEY,
    K_TRAP_STAGE_NUMBER,
    K_TRAP_SUB_ORDER,
    STAGE_KEY_BY_NUMBER,
    accepted_species_for_stage_key,
    accepted_species_for_stage_number,
    coproduct_species_for_stage_number,
    designated_stage_number,
    species_accepted_on_stage,
    stage_key_for_stage,
)
from simulator.state import (
    CampaignPhase,
    MAX_STIR_FACTOR,
    MOLAR_MASS,
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
    PipeSegment,
    clamp_stir_factor,
)


# Single-sourced from the physical_constants leaf (SC-CONST pass-B); byte-identical
# to the prior local literals (1.380649e-23 / 6.02214076e23).
BOLTZMANN_CONSTANT_J_K = BOLTZMANN
AVOGADRO_MOL = AVOGADRO
DATA_DIR = Path(__file__).resolve().parent.parent / 'data'
WALL_DEPOSIT_ACCOUNT = 'process.wall_deposit'
WALL_DEPOSIT_SEGMENT_ACCOUNTS = PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS
DEFAULT_PIPE_TEMPERATURE_C = 1500.0
DEFAULT_PIPE_DIAMETER_M = 0.12
# Equal-width center samples retained from the production band integral.
HKL_BAND_SAMPLES = 33
# N2_COLLISION_DIAMETER_M and the Knudsen flow-regime thresholds
# (VISCOUS_KNUDSEN_MAX / FREE_MOLECULAR_KNUDSEN_MIN) are single-sourced in
# simulator/transport_constants.py (shared with simulator/transport_regime.py) so
# the MFP/Knudsen path and the binary-diffusion path can never diverge
# (BUG-013 / BUG-023 / BUG-027). The Chapman-Enskog Lennard-Jones table below
# still derives its N2 sigma from N2_COLLISION_DIAMETER_M.
CONTINUUM_BUFFER_KN = VISCOUS_KNUDSEN_MAX
KNUDSEN_REFUSAL_REASON = 'knudsen_outside_viscous_flow'
KNUDSEN_TRANSITION_REASON = 'knudsen_transitional_flow'
INVALID_PIPE_DIAMETER_REASON = 'invalid_pipe_diameter'
COLD_SPOT_MARGIN_C = 25.0
LAB_EXPOSED_MELT_AREA_BASIS = 'gram_lab_exposed_melt'

# Viscous-regime wall mass-transfer model (post-F3 follow-on, 2026-05-27).
# F3 added wall-side regime_factor = Kn/(Kn + 0.01): f -> 0 in viscous flow
# and f -> 1 in free-molecular flow. This is the cold-wall deposition gate;
# do not conflate it with the source-side continuum evaporation
# correction. The current wall flux composes HKL surface uptake and
# Bird/Stewart/Lightfoot gas-side mass transfer as series resistances:
#
#    1/k_total = 1/(alpha_s*k_HKL) + (1 - f)/k_MT
#
# So at Kn -> 0 (deep viscous) the boundary-layer resistance participates at
# full weight; whichever of the gas-side and HKL coefficients is smaller
# controls the series rate. At Kn -> inf (free molecular) the mass-transfer
# resistance drops out and HKL surface uptake applies. The transition regime
# is a smooth resistance handoff.
#
# Sherwood number for laminar pipe flow with constant wall concentration
# (Bird/Stewart/Lightfoot 2007 "Transport Phenomena" 2nd ed., Eq 14.4-9):
#     Sh = 3.66 (asymptotic, fully developed laminar)
#
# For the simulator's overhead piping at C2A_continuous typical
# operating point (pN2 ~10 mbar, T_gas ~1700 C, D_pipe = 0.12 m), the
# Reynolds number Re = rho * v * D / mu is well below 2100 (laminar),
# so Sh = 3.66 is the right anchor. Mass-transfer coefficient:
#     k_c = Sh * D_AB / D_pipe   (m/s)
# And the deposition flux is:
#     J_mass = k_c * (P_local - P_sat) / (R * T_gas)   (mol/m^2/s)
#
# D_AB (binary diffusion coefficient of vapor A in carrier gas B) is
# pressure-inverse and weakly T-dependent. Premise: Chapman-Enskog
# D_AB ∝ T^{1.5}/P. At the C2A point used as the historical fallback
# anchor (10 mbar = 1000 Pa, 1700 C = 1973.15 K, N2 carrier), this
# module's ``_chapman_enskog_d_ab_m2_s`` returns D_AB = 0.0491 (SiO),
# 0.0425 (Na), 0.0336 (K) m^2/s — several times
# DEFAULT_BINARY_DIFFUSION_M2_S = 1.0e-2 m^2/s. Unit check: the helper
# returns m^2/s. Sanity: 100x drop from 1 bar to 10 mbar scales a
# ~1e-4 m^2/s atmospheric diffusivity to ~1e-2 m^2/s; the live
# species-specific result at this T is several times that scaled
# anchor. The 1.0e-2 constant is the legacy fallback when Chapman-
# Enskog is not used, not a recomputed CE value.
DEFAULT_SHERWOOD_LAMINAR = 3.66
# Per-species Chapman-Enskog diffusion is preferred when pressure and collision
# data produce a finite positive value. This constant remains the live fallback
# when pressure is absent/invalid or that computation fails, anchored to the
# historical SiO/N2 operating point at 10 mbar and 1700 C.
DEFAULT_BINARY_DIFFUSION_M2_S = 1.0e-2
# 10-significant-figure R. Not the full CODATA leaf (relative −1.843e-11).
GAS_CONSTANT_J_MOL_K = GAS_CONSTANT_10SIG


def _finite_nonnegative_value(value: Any, *, label: str) -> float:
    if not is_declared_real_scalar(value, allow_numeric_str=True):
        raise ValueError(f'{label} must be finite and non-negative')
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f'{label} must be finite and non-negative')
    return numeric


def _carrier_collision_diameter_angstrom(species: str) -> float:
    return round(COLLISION_DIAMETERS_M[species] * 1e10, 3)


def _carrier_lennard_jones_params(species: str) -> tuple[float, float, float]:
    properties = CARRIER_GAS_PROPERTIES[species]
    sigma_angstrom = (
        properties.collision_diameter_m * 1e10
        if species == 'N2'
        else _carrier_collision_diameter_angstrom(species)
    )
    return (
        sigma_angstrom,
        properties.lennard_jones_epsilon_over_k_K,
        properties.lennard_jones_molar_mass_g_mol,
    )


# Chapman-Enskog Lennard-Jones parameters (vapor species + carrier gas).
# Species: collision diameter (Angstrom), ε/k_B (K), molecular mass (g/mol).
# Primary source: Bird/Stewart/Lightfoot "Transport Phenomena" 2nd ed.
# Table E.1 for noble gases + Na/K/Ca; remaining species use the Svehla
# 1962 (NASA TR R-132) or Hirschfelder/Curtiss/Bird canonical estimates.
# Vapor-phase Fe/Cr/Mn/Al/Ti are proxy estimates because direct kinetic-
# theory measurements for transition-metal vapor are sparse. Their exact
# derivation is not established here: in particular, the stored epsilon/k_B
# rows do not reproduce ``1.3 * T_boiling`` and must not be described as if
# they do. The Chapman-Enskog result is moderately sensitive to sigma (Ω_D
# ~constant in the high-T limit, D_AB ∝ 1/σ_AB²) and weakly sensitive
# to ε (collision integral Ω_D varies <30% across the simulator's T
# range). At the typical C2A operating point (10 mbar = 1000 Pa,
# 1973.15 K) ``_chapman_enskog_d_ab_m2_s('SiO', ...)`` returns
# 0.0491 m²/s vs the legacy 0.01 constant (about 5×). The previously
# quoted ~0.042 m²/s is the same formula at 1773 K (1500 C), not at
# 1973 K.
_LENNARD_JONES_PARAMS: dict[str, tuple[float, float, float]] = {
    # (sigma Angstrom, eps/k_B K, M g/mol)
    # N2 sigma derives from N2_COLLISION_DIAMETER_M (one grounded source, BUG-013)
    'N2':  _carrier_lennard_jones_params('N2'),  # BSL Table E.1
    'Ar':  _carrier_lennard_jones_params('Ar'),  # BSL Table E.1
    'Kr':  _carrier_lennard_jones_params('Kr'),  # BSL Table E.1 (t-395)
    'CO2': _carrier_lennard_jones_params('CO2'),  # BSL Table E.1
    'O2':  _carrier_lennard_jones_params('O2'),  # BSL Table E.1
    'He':  _carrier_lennard_jones_params('He'),  # BSL Table E.1
    'Na':  (3.567, 1375.0, 22.990),  # Svehla 1962 vapor
    'K':   (3.987, 1305.0, 39.098),  # Svehla 1962 vapor
    'Ca':  (3.880, 1224.0, 40.078),  # BSL extension
    'Fe':  (2.940, 6026.0, 55.845),  # Estimated (transition-metal vapor)
    'Mg':  (3.060, 1614.0, 24.305),  # Estimated
    'Mn':  (2.950, 1100.0, 54.938),  # Estimated
    'Cr':  (2.880, 6000.0, 51.996),  # Estimated
    'Al':  (2.940, 3093.0, 26.982),  # Estimated
    'Ti':  (2.890, 6000.0, 47.867),  # Estimated
    'Si':  (2.910, 3036.0, 28.085),  # Svehla 1962 NASA TR R-132 Table I, p. 24
    'SiO': (3.374, 71.4,   44.085),  # Estimated; sparse direct data
}

_LENNARD_JONES_PROVENANCE: dict[str, dict[str, str]] = {
    'N2': {
        'status': 'sourced',
        'source': 'Bird/Stewart/Lightfoot Table E.1',
    },
    'Ar': {
        'status': 'sourced',
        'source': 'Bird/Stewart/Lightfoot Table E.1',
    },
    'Kr': {
        'status': 'sourced',
        'source': 'Bird/Stewart/Lightfoot Table E.1',
    },
    'CO2': {
        'status': 'sourced',
        'source': 'Bird/Stewart/Lightfoot Table E.1',
    },
    'O2': {
        'status': 'sourced',
        'source': 'Bird/Stewart/Lightfoot Table E.1',
    },
    'He': {
        'status': 'sourced',
        'source': 'Bird/Stewart/Lightfoot Table E.1',
    },
    'Na': {
        'status': 'sourced',
        'source': 'Svehla 1962 vapor transport table',
    },
    'K': {
        'status': 'sourced',
        'source': 'Svehla 1962 vapor transport table',
    },
    'Ca': {
        'status': 'proxy',
        'source': 'Bird/Stewart/Lightfoot extension; review before certification',
    },
    'Fe': {
        'status': 'proxy',
        'source': 'estimated transition-metal vapor Lennard-Jones row',
    },
    'Mg': {
        'status': 'proxy',
        'source': 'estimated vapor Lennard-Jones row',
    },
    'Mn': {
        'status': 'proxy',
        'source': 'estimated transition-metal vapor Lennard-Jones row',
    },
    'Cr': {
        'status': 'proxy',
        'source': 'estimated transition-metal vapor Lennard-Jones row',
    },
    'Al': {
        'status': 'proxy',
        'source': 'estimated transition-metal vapor Lennard-Jones row',
    },
    'Ti': {
        'status': 'proxy',
        'source': 'estimated transition-metal vapor Lennard-Jones row',
    },
    'Si': {
        'status': 'sourced',
        'source': 'Svehla 1962 NASA TR R-132 Table I, p. 24',
    },
    'SiO': {
        'status': 'proxy',
        'source': 'estimated sparse-data SiO vapor Lennard-Jones row',
    },
    # CrO2 deliberately has NO provenance row: condensation/deposition transport
    # for CrO2 uses the documented DEFAULT_BINARY_DIFFUSION_M2_S fallback (pinned
    # by test_cro2_condensation_transport_uses_documented_default_fallback). The
    # SiO-based CLASS-PROXY exists only on the evaporation path
    # (engines/builtin/evaporation_flux.py::_EVAPORATION_LJ_PROXY_PARAMS); a row
    # here would falsely report proxy authority for deposition transport.
}

DEFAULT_CARRIER_GAS = 'N2'  # Default carrier; CO2 for Mars feedstocks
STAGE_AREA_KEY_BY_STAGE_NUMBER = {
    1: 'fe_stage1',
    2: 'cr_stage2',
    3: 'sio_stage3',
    4: 'alkali_stage4',
    7: 'terminal',
}
# The K trap shares stage number 4, so it cannot use the integer area map.
STAGE_AREA_KEY_BY_STAGE_KEY = {
    K_TRAP_STAGE_KEY: 'k_stage4b',
}


@dataclass(frozen=True)
class CarrierGasCatalogEntry:
    token: str
    aliases: tuple[str, ...]
    label: str
    legacy: bool
    physical_selection_reason: str
    alias_patterns: tuple[str, ...] = ()


CARRIER_GAS_CATALOG = (
    CarrierGasCatalogEntry(
        'He', ('He', 'pHe'), 'He', False,
        'Configured inert carrier with sourced transport properties.',
    ),
    CarrierGasCatalogEntry(
        'N2', ('N2', 'pN2', 'N2Sweep', 'pN2Sweep'), 'N₂ (default)', False,
        'Default operator carrier; unset selection preserves current N₂ behavior.',
    ),
    CarrierGasCatalogEntry(
        'Kr', ('Kr', 'pKr'), 'Kr', False,
        'Recommended inert: condenses about 30 K above LOX and drops out first.',
    ),
    CarrierGasCatalogEntry(
        'Ar', ('Ar', 'pAr'), 'Ar (legacy)', True,
        'Boiling point about 87.3 K is about 3 K from LOX, complicating cryogenic separation.',
    ),
    CarrierGasCatalogEntry(
        'O2', ('O2', 'pO2', 'O2Backpressure', 'controlledO2'), 'O₂', False,
        'Configured oxygen carrier for controlled-oxygen conditions.',
    ),
    CarrierGasCatalogEntry(
        'CO2', ('CO2', 'pCO2', 'CO2Backpressure'), 'CO₂', False,
        'Configured carbon-dioxide carrier for Mars feedstocks.',
        alias_patterns=('{percentage}%CO2',),
    ),
)


def carrier_gas_catalog_payload() -> list[dict[str, Any]]:
    return [
        {
            'token': entry.token,
            'aliases': list(entry.aliases),
            'alias_patterns': list(entry.alias_patterns),
            'label': entry.label,
            'legacy': entry.legacy,
            'physical_selection_reason': entry.physical_selection_reason,
            'collision_diameter_m': CARRIER_GAS_PROPERTIES[
                entry.token
            ].collision_diameter_m,
        }
        for entry in CARRIER_GAS_CATALOG
    ]


_CARRIER_GAS_KEY_BY_ALIAS = {
    alias.upper().replace(' ', '').replace('_', '').replace('-', ''): entry.token
    for entry in CARRIER_GAS_CATALOG
    for alias in entry.aliases
}

SUPPORTED_CARRIER_GAS_LABELS = ', '.join(
    f'{entry.aliases[0]}/{entry.aliases[1]}'
    + (' (legacy)' if entry.legacy else '')
    for entry in CARRIER_GAS_CATALOG
)
STICKING_DATA_PATH = DATA_DIR / 'literature' / 'vacuum_pyrolysis_sticking.yaml'
WALL_REACTIVITY_MATRIX_PATH = (
    DATA_DIR / 'literature' / 'wall_reactivity_matrix.yaml'
)
STICKING_VALUE_REF_PREFIX = (
    'data/literature/vacuum_pyrolysis_sticking.yaml::species.'
)
STICKING_FE_CONDENSATION_VALUE_REF = (
    f'{STICKING_VALUE_REF_PREFIX}Fe.condensation.value'
)
STICKING_UNKNOWN_REF = (
    'data/literature/vacuum_pyrolysis_sticking.yaml::unknown_species_default'
)
STICKING_STATUSES = {'CITED', 'UNCERTIFIED'}
STICKING_REACTIVITY_CLASSES = {'reactive', 'physisorbing'}
STICKING_WALL_PRODUCT_CLASSES = {'stable_condensation_product'}
C4B_WALL_ROUTE_ORDER = ('SiO', 'Mg', 'Fe', 'Na', 'K')


def _load_sticking_data(path: Path = STICKING_DATA_PATH) -> dict[str, Any]:
    raw = load_cached_safe_yaml(path.read_text(encoding='utf-8')) or {}
    if not isinstance(raw, Mapping):
        raise ValueError(f'{path}: sticking data must be a mapping')
    species = raw.get('species')
    if not isinstance(species, Mapping) or not species:
        raise ValueError(f'{path}: missing species sticking table')
    for species_name, entry in species.items():
        _validate_sticking_entry(path, f'species.{species_name}', entry)
    reactivity_classes = raw.get('reactivity_class_by_species')
    if not isinstance(reactivity_classes, Mapping) or not reactivity_classes:
        raise ValueError(f'{path}: missing reactivity_class_by_species')
    for species_name, reactivity_class in reactivity_classes.items():
        if not isinstance(species_name, str) or not species_name:
            raise ValueError(f'{path}: reactivity_class species names must be strings')
        _validate_sticking_reactivity_class(
            path,
            f'reactivity_class_by_species.{species_name}',
            reactivity_class,
        )
    wall_product_classes = raw.get('wall_product_class_by_species') or {}
    if wall_product_classes and not isinstance(wall_product_classes, Mapping):
        raise ValueError(f'{path}: wall_product_class_by_species must be a mapping')
    if isinstance(wall_product_classes, Mapping):
        for species_name, product_class in wall_product_classes.items():
            if not isinstance(species_name, str) or not species_name:
                raise ValueError(
                    f'{path}: wall_product_class species names must be strings'
                )
            _validate_sticking_wall_product_class(
                path,
                f'wall_product_class_by_species.{species_name}',
                product_class,
            )
    _validate_sticking_entry(
        path,
        'unknown_species_default',
        raw.get('unknown_species_default'),
    )
    return dict(raw)


def _validate_sticking_entry(path: Path, name: str, entry: Any) -> None:
    if not isinstance(entry, Mapping):
        raise ValueError(f'{path}: {name} must be a mapping')
    _validate_sticking_spec(path, f'{name}.value', entry.get('value'))
    condensation = entry.get('condensation')
    if condensation is not None:
        if not isinstance(condensation, Mapping):
            raise ValueError(f'{path}: {name}.condensation must be a mapping')
        condensation_value = condensation.get('value')
        if (
            not isinstance(condensation_value, Mapping)
            or condensation_value.get('form') != 'arrhenius'
        ):
            raise ValueError(
                f'{path}: {name}.condensation.value must be arrhenius'
            )
        _validate_sticking_spec(
            path,
            f'{name}.condensation.value',
            condensation_value,
        )
    cold_wall = entry.get('cold_wall_condensation')
    if cold_wall is not None:
        _validate_cold_wall_condensation_spec(
            path,
            f'{name}.cold_wall_condensation',
            cold_wall,
        )
    if str(entry.get('status', '')).upper() not in STICKING_STATUSES:
        raise ValueError(f'{path}: {name}.status must be CITED or UNCERTIFIED')
    for key in ('source', 'source_class', 'temperature_range_K', 'uncertainty_flag'):
        if entry.get(key) in (None, ''):
            raise ValueError(f'{path}: {name}.{key} is required')


def _validate_sticking_reactivity_class(path: Path, name: str, value: Any) -> None:
    if value not in STICKING_REACTIVITY_CLASSES:
        allowed = ', '.join(sorted(STICKING_REACTIVITY_CLASSES))
        raise ValueError(f'{path}: {name} must be one of {allowed}')


def _validate_sticking_wall_product_class(path: Path, name: str, value: Any) -> None:
    if value not in STICKING_WALL_PRODUCT_CLASSES:
        allowed = ', '.join(sorted(STICKING_WALL_PRODUCT_CLASSES))
        raise ValueError(f'{path}: {name} must be one of {allowed}')


def _validate_sticking_value(path: Path, name: str, value: Any) -> None:
    if isinstance(value, bool):
        raise ValueError(f'{path}: {name} must be numeric, not boolean')
    try:
        alpha_s = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{path}: {name} must be numeric') from exc
    if not math.isfinite(alpha_s) or not 0.0 <= alpha_s <= 1.0:
        raise ValueError(f'{path}: {name} must be finite and within [0, 1]')


def _validate_sticking_spec(path: Path, name: str, value: Any) -> None:
    if not isinstance(value, Mapping):
        _validate_sticking_value(path, name, value)
        return
    if value.get('form') != 'arrhenius':
        raise ValueError(f'{path}: {name}.form must be arrhenius')
    for key in ('A', 'B'):
        try:
            coeff = float(value.get(key))
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{path}: {name}.{key} must be numeric') from exc
        if not math.isfinite(coeff) or coeff <= 0.0:
            raise ValueError(f'{path}: {name}.{key} must be finite and > 0')
    _validate_range_pair(path, f'{name}.valid_range_K',
                         value.get('valid_range_K'))
    _validate_range_pair(path, f'{name}.uncertainty_envelope',
                         value.get('uncertainty_envelope'),
                         lower_bound=0.0,
                         upper_bound=1.0)
    if 'edge_hold_values' in value:
        edge_values = value.get('edge_hold_values')
        if not isinstance(edge_values, (list, tuple)) or len(edge_values) != 2:
            raise ValueError(
                f'{path}: {name}.edge_hold_values must be two probabilities'
            )
        for index, edge_value in enumerate(edge_values):
            edge_name = f'{name}.edge_hold_values[{index}]'
            _validate_sticking_value(path, edge_name, edge_value)
            if float(edge_value) <= 0.0:
                raise ValueError(f'{path}: {edge_name} must be in (0, 1]')
    if str(value.get('status', '')).upper() not in STICKING_STATUSES:
        raise ValueError(f'{path}: {name}.status must be CITED or UNCERTIFIED')
    if not value.get('cite'):
        raise ValueError(f'{path}: {name}.cite is required')


def _validate_cold_wall_condensation_spec(
    path: Path,
    name: str,
    value: Any,
) -> None:
    if not isinstance(value, Mapping):
        raise ValueError(f'{path}: {name} must be a mapping')
    _validate_sticking_value(path, f'{name}.value', value.get('value'))
    if str(value.get('status', '')).upper() not in STICKING_STATUSES:
        raise ValueError(f'{path}: {name}.status must be CITED or UNCERTIFIED')
    for key in ('source', 'source_url', 'source_class', 'uncertainty_flag'):
        if value.get(key) in (None, ''):
            raise ValueError(f'{path}: {name}.{key} is required')
    _validate_range_pair(
        path,
        f'{name}.uncertainty_envelope',
        value.get('uncertainty_envelope'),
        lower_bound=0.0,
        upper_bound=1.0,
    )


def _validate_range_pair(
    path: Path,
    name: str,
    value: Any,
    *,
    lower_bound: float | None = None,
    upper_bound: float | None = None,
) -> None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f'{path}: {name} must be a two-value range')
    try:
        low = float(value[0])
        high = float(value[1])
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{path}: {name} must be numeric') from exc
    if not (math.isfinite(low) and math.isfinite(high) and low <= high):
        raise ValueError(f'{path}: {name} must be finite and ascending')
    if lower_bound is not None and low < lower_bound:
        raise ValueError(f'{path}: {name} lower bound below {lower_bound}')
    if upper_bound is not None and high > upper_bound:
        raise ValueError(f'{path}: {name} upper bound above {upper_bound}')


def _validate_wall_reaction(
    path: Path,
    name: str,
    entry: Any,
    *,
    species: str,
    status: str,
) -> None:
    if not isinstance(entry, Mapping):
        raise ValueError(f'{path}: reactions.{name} must be a mapping')
    if entry.get('vapor_species') != species:
        raise ValueError(
            f'{path}: reactions.{name}.vapor_species must be {species!r}'
        )
    if entry.get('status') != status:
        raise ValueError(f'{path}: reactions.{name} missing status {status!r}')
    refs = entry.get('source_refs')
    if not isinstance(refs, list) or not refs:
        raise ValueError(f'{path}: reactions.{name} missing source_refs')


def _validate_alkali_activity_entry(path: Path, species: str, entry: Any) -> None:
    if not isinstance(entry, Mapping):
        raise ValueError(
            f'{path}: alkali_activity_depression.{species} must be a mapping'
        )
    if entry.get('ledger_species') != species:
        raise ValueError(
            f'{path}: alkali_activity_depression.{species}.ledger_species '
            f'must be {species!r}'
        )
    if entry.get('authoritative_ledger') is not False:
        raise ValueError(
            f'{path}: alkali_activity_depression.{species} must be diagnostic-only'
        )
    if entry.get('ledger_credit_species') != species:
        raise ValueError(
            f'{path}: alkali_activity_depression.{species}.ledger_credit_species '
            f'must be {species!r}'
        )
    saturation = entry.get('saturation')
    if not isinstance(saturation, Mapping):
        raise ValueError(
            f'{path}: alkali_activity_depression.{species} missing saturation'
        )
    nominal = saturation.get('nominal_cold_wall')
    if (
        not is_declared_real_scalar(nominal)
        or not isinstance(nominal, (int, float))
        or float(nominal) <= 0.0
    ):
        raise ValueError(
            f'{path}: alkali_activity_depression.{species} missing numeric '
            'nominal_cold_wall saturation'
        )
    anchor = saturation.get('primary_anchor')
    if not isinstance(anchor, Mapping) or not anchor.get('citation'):
        raise ValueError(
            f'{path}: alkali_activity_depression.{species} missing cited '
            'primary_anchor'
        )
    if not entry.get('status'):
        raise ValueError(
            f'{path}: alkali_activity_depression.{species} missing status'
        )
    forbidden = entry.get('ledger_forbidden')
    if not isinstance(forbidden, list) or not forbidden:
        raise ValueError(
            f'{path}: alkali_activity_depression.{species} missing ledger_forbidden'
        )


def _load_wall_reactivity_matrix(
    path: Path = WALL_REACTIVITY_MATRIX_PATH,
) -> dict[str, Any]:
    raw = load_cached_safe_yaml(path.read_text(encoding='utf-8')) or {}
    if not isinstance(raw, Mapping):
        raise ValueError(f'{path}: wall reactivity matrix must be a mapping')
    if raw.get('version') != 1:
        raise ValueError(f'{path}: unsupported wall reactivity matrix version')
    reactions = raw.get('reactions')
    if not isinstance(reactions, Mapping):
        raise ValueError(f'{path}: missing reactions table')
    _validate_wall_reaction(
        path,
        'Mg_silica_reduction',
        reactions.get('Mg_silica_reduction'),
        species='Mg',
        status='GROUNDED_STOICHIOMETRY_RATE_GAP',
    )
    _validate_wall_reaction(
        path,
        'Fe_silicide',
        reactions.get('Fe_silicide'),
        species='Fe',
        status='OWNER_CONFIRMED_PRODUCT_RATE_GAP',
    )
    alkali = raw.get('alkali_activity_depression')
    if not isinstance(alkali, Mapping):
        raise ValueError(f'{path}: missing alkali_activity_depression')
    for species in ('Na', 'K'):
        _validate_alkali_activity_entry(path, species, alkali.get(species))
    return dict(raw)


def _wall_route_species_order(species_names: Any) -> tuple[str, ...]:
    names = tuple(str(species) for species in species_names)
    present = set(names)
    ordered = [species for species in C4B_WALL_ROUTE_ORDER if species in present]
    ordered.extend(sorted(
        (species for species in names if species not in C4B_WALL_ROUTE_ORDER),
        key=str,
    ))
    return tuple(ordered)


STICKING_DATA = _load_sticking_data()
WALL_REACTIVITY_MATRIX = _load_wall_reactivity_matrix()


def _sticking_species_entries() -> Mapping[str, Any]:
    entries = STICKING_DATA.get('species', {})
    return entries if isinstance(entries, Mapping) else {}


def _sticking_species_entry(species: str) -> Mapping[str, Any]:
    entries = _sticking_species_entries()
    entry = entries.get(species)
    if isinstance(entry, Mapping):
        return entry
    fallback = STICKING_DATA.get('unknown_species_default', {})
    return fallback if isinstance(fallback, Mapping) else {}


def _cold_wall_condensation_spec(species: str) -> Mapping[str, Any] | None:
    if str(species) != 'SiO':
        return None
    block = _sticking_species_entry(species).get('cold_wall_condensation')
    return block if isinstance(block, Mapping) else None


def _sio_cold_wall_condensation_override(
    species: str,
    T_K: float,
    spec: Any,
    evaluation: Mapping[str, Any],
) -> tuple[float, dict[str, Any]] | None:
    if str(species) != 'SiO' or not isinstance(spec, Mapping):
        return None
    valid_range = spec.get('valid_range_K')
    if not isinstance(valid_range, (list, tuple)) or len(valid_range) != 2:
        return None
    try:
        valid_low = float(valid_range[0])
        T_value = float(T_K)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(valid_low) or not math.isfinite(T_value):
        return None
    if T_value >= valid_low:
        return None
    block = _cold_wall_condensation_spec(species)
    if block is None:
        return None
    value = float(block.get('value'))
    envelope = block.get('uncertainty_envelope')
    override = dict(evaluation)
    override.update({
        'alpha_s': value,
        'alpha_s_form': 'cold_wall_condensation',
        'alpha_s_raw_arrhenius': evaluation.get('alpha_s'),
        'alpha_s_extrapolated': True,
        'alpha_s_temperature_below_valid_range': True,
        'alpha_s_condensation_regime': 'cold_wall_high_supersaturation',
        'alpha_s_cold_wall_condensation': True,
        'alpha_s_cold_wall_validity_floor_K': valid_low,
        'alpha_s_cold_wall_source': str(block.get('source', '')),
        'alpha_s_cold_wall_source_url': block.get('source_url'),
        'alpha_s_cold_wall_source_class': str(block.get('source_class', '')),
        'alpha_s_cold_wall_uncertainty_envelope': (
            list(envelope) if isinstance(envelope, (list, tuple)) else None
        ),
        'alpha_s_cold_wall_uncertainty_flag': block.get('uncertainty_flag'),
        'alpha_s_cold_wall_status': str(block.get('status', '')).upper(),
    })
    return value, override


def _fe_condensation_edge_hold(
    T_K: float,
    spec: Any,
) -> tuple[float, dict[str, Any]] | None:
    if not isinstance(spec, Mapping) or 'edge_hold_values' not in spec:
        return None
    try:
        temperature = float(T_K)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(temperature) or temperature <= 0.0:
        return None
    valid_low, valid_high = (float(value) for value in spec['valid_range_K'])
    low_alpha, high_alpha = (float(value) for value in spec['edge_hold_values'])
    if temperature < valid_low:
        held_alpha = low_alpha
        side = 'below'
        executable_temperature = valid_low
    elif temperature > valid_high:
        held_alpha = high_alpha
        side = 'above'
        executable_temperature = valid_high
    else:
        return None

    # Check the Arrhenius implementation at the band edge being held. Evaluating
    # the raw fit farther out could underflow or exceed one even though the
    # declared edge hold remains a valid flagged extension.
    _alpha_s_evaluation('Fe', executable_temperature, spec)

    # Tachibana et al. inferred pure-Fe condensation from Fe-vapour backreaction,
    # assuming alpha_c = alpha_e at that same interface and temperature. The
    # record stores their ln(alpha) = a - b/T fit as alpha = A*exp(-B/T), with
    # A = exp(a) and B = b. A has no units and B/T is K/K, so alpha is
    # dimensionless. An in-band check at 1523.15 K gives 0.878170956. That
    # temperature is not the Stage-1 wall. The equal-endpoint wall is 1100 C
    # (1373.15 K), 69.85 K below the certified floor 1443 K, where the
    # continued curve is A*exp(-1127/1373.15) = 0.809984123. The downward
    # Arrhenius limit is zero, contrary to Tatsumi et al.'s direct ~0.8 growth
    # coefficient at 688 K (the fit gives ~0.36), so outside the certified band
    # this resolver holds the nearest measured edge and flags it.
    evaluation = {
        'species': 'Fe',
        'alpha_s': held_alpha,
        'alpha_s_form': 'arrhenius_edge_hold',
        'alpha_s_temperature_K': temperature,
        'alpha_s_valid_range_K': [valid_low, valid_high],
        'alpha_s_extrapolated': True,
        'alpha_s_uncertainty_envelope': list(spec['uncertainty_envelope']),
        'alpha_s_cite': str(spec['cite']),
        'alpha_s_status': str(spec['status']).upper(),
        f'alpha_s_temperature_{side}_valid_range': True,
        'alpha_s_extrapolation_method': 'hold_nearest_certified_band_edge',
    }
    return held_alpha, evaluation


def _condensation_alpha_s(
    species: str,
    T_K: float,
    context: MutableMapping[str, Any],
) -> float:
    species_name = str(species)
    spec = (
        context.get('coefficient_spec')
        if 'coefficient_spec' in context
        else None
    )
    if species_name == 'Fe' and isinstance(spec, Mapping) and (
        spec.get('form') == 'arrhenius' or 'edge_hold_values' in spec
    ):
        _validate_sticking_spec(
            STICKING_DATA_PATH,
            'species.Fe.condensation.value',
            spec,
        )
        edge_hold = _fe_condensation_edge_hold(T_K, spec)
        if edge_hold is not None:
            value, evaluation = edge_hold
            context['alpha_s_evaluation'] = evaluation
            return value
    try:
        value = alpha_s(species_name, T_K, context)
    except _ArrheniusAlphaUnderflow:
        # The SiO cold-wall override owns T below its documented validity
        # floor; everywhere else the underflow refusal propagates.
        override = _sio_cold_wall_condensation_override(
            species_name,
            T_K,
            spec,
            {'alpha_s': None},
        )
        if override is None:
            raise
        value, evaluation = override
        context['alpha_s_evaluation'] = dict(evaluation)
        return value
    evaluation = dict(context.get('alpha_s_evaluation', {}))
    override = _sio_cold_wall_condensation_override(
        species_name,
        T_K,
        spec,
        evaluation,
    )
    if override is not None:
        value, evaluation = override
        context['alpha_s_evaluation'] = dict(evaluation)
    return value


def _sticking_reactivity_class(species: str) -> str | None:
    classes = STICKING_DATA.get('reactivity_class_by_species')
    if not isinstance(classes, Mapping):
        raise ValueError(f'{STICKING_DATA_PATH}: missing reactivity_class_by_species')
    species_name = str(species)
    if species_name not in classes:
        return None
    reactivity_class = classes.get(species_name)
    _validate_sticking_reactivity_class(
        STICKING_DATA_PATH,
        f'reactivity_class_by_species.{species_name}',
        reactivity_class,
    )
    return str(reactivity_class)


def _sticking_wall_product_class(species: str) -> str | None:
    """Declared wall condensation-product class, or None when reversible."""

    classes = STICKING_DATA.get('wall_product_class_by_species') or {}
    if not isinstance(classes, Mapping):
        raise ValueError(
            f'{STICKING_DATA_PATH}: wall_product_class_by_species must be a mapping'
        )
    species_name = str(species)
    if species_name not in classes:
        return None
    product_class = classes.get(species_name)
    _validate_sticking_wall_product_class(
        STICKING_DATA_PATH,
        f'wall_product_class_by_species.{species_name}',
        product_class,
    )
    return str(product_class)


def _reactive_product_backstop_authorized(species: str) -> bool:
    return _sticking_reactivity_class(species) == 'reactive'


def reactive_product_backstop_enabled(
    species: str,
    wall_temperature_C: float,
    condensation_temperature_C: float,
) -> bool:
    """Whether a reactive product may materialize on this wall.

    Premise: SiO disproportionation is the reactive class, and the wall
    model materializes that product only at or below the declared
    condensation temperature. A hotter wall stays on reversible p_sat.
    Algebra: authorized and wall_C <= T_cond_C. Unit check: both
    temperatures are Celsius. Sanity: a reactive species above T_cond
    returns False, and a non-reactive species returns False at any T.
    """

    return (
        _reactive_product_backstop_authorized(species)
        and float(wall_temperature_C) <= float(condensation_temperature_C)
    )


def _stable_condensation_product_backstop_authorized(species: str) -> bool:
    return _sticking_wall_product_class(species) == 'stable_condensation_product'


def _sticking_ref_record(species: str, ref: Any) -> Mapping[str, Any] | None:
    if not isinstance(ref, str):
        return None
    if ref == STICKING_UNKNOWN_REF:
        fallback = STICKING_DATA.get('unknown_species_default')
        return fallback if isinstance(fallback, Mapping) else None
    if not ref.startswith(STICKING_VALUE_REF_PREFIX):
        return None
    suffix = ref.removeprefix(STICKING_VALUE_REF_PREFIX)
    if species == 'Fe' and suffix == 'Fe.condensation.value':
        condensation = _sticking_species_entry(species).get('condensation')
        return condensation if isinstance(condensation, Mapping) else None
    if not suffix.endswith('.value'):
        return None
    ref_species = suffix[:-len('.value')]
    if ref_species != species:
        return None
    return _sticking_species_entry(species)


def _sticking_entry_ref_record(species: str, entry: Any) -> Mapping[str, Any] | None:
    if isinstance(entry, Mapping):
        return _sticking_ref_record(species, entry.get('value_ref'))
    return None


def _alpha_certification_source_class_token(value: Any) -> str:
    return str(value or '').strip().lower().replace('_', '-')


def _alpha_source_class_cannot_certify(value: Any) -> bool:
    return canonical_backend_name(_alpha_certification_source_class_token(value)) == (
        ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    )


def _sticking_record_payload(record: Mapping[str, Any]) -> dict[str, Any]:
    status = str(record.get('status', '')).upper()
    denied = _alpha_source_class_cannot_certify(record.get('source_class'))
    cited = status == 'CITED' and not denied
    output_status = str(record.get('output_status') or (
        'sourced_with_surface_proxy'
        if cited
        else 'status_bearing'
    ))
    if not cited:
        output_status = 'status_bearing'
    payload = {
        'source': str(record.get('source', '')),
        'source_url': record.get('source_url'),
        'source_class': str(record.get('source_class', '')),
        'status': 'sourced' if cited else 'UNCERTIFIED',
        'citation_status': 'CITED' if cited else 'UNCERTIFIED',
        'temperature_range_K': record.get('temperature_range_K'),
        'envelope': record.get('envelope'),
        'uncertainty_flag': record.get('uncertainty_flag'),
        'output_status': output_status,
    }
    if denied:
        payload['certification_status_reason'] = (
            'sticking alpha_s source_class '
            f'{_alpha_certification_source_class_token(record.get("source_class"))} '
            'cannot certify'
        )
    return payload


def _material_alpha_source_label(source: str) -> str | None:
    if source.startswith('data/materials.yaml::stages.'):
        return 'materials.yaml per-stage alpha_s'
    if source.startswith('data/materials.yaml::wall_surfaces.'):
        return 'materials.yaml wall alpha_s'
    if source.startswith('data/materials.yaml::liner_materials.'):
        return 'materials.yaml liner alpha_s'
    return None


def _material_alpha_certification_payload(
    entry: Any,
    record: Mapping[str, Any],
    *,
    source: str,
) -> dict[str, Any]:
    label = _material_alpha_source_label(source)
    if label is None:
        return {}
    if isinstance(entry, Mapping):
        raw_status_value = (
            entry.get('citation_status')
            or entry.get('status')
        )
        source_class_value = entry.get('source_class')
        entry_output_status = entry.get('output_status')
    else:
        raw_status_value = None
        source_class_value = None
        entry_output_status = None

    if raw_status_value in (None, ''):
        raw_status_value = (
            record.get('citation_status')
            or record.get('status')
            or ''
        )
    if source_class_value in (None, ''):
        source_class_value = record.get('source_class') or ''
    if entry_output_status in (None, ''):
        entry_output_status = record.get('output_status')

    raw_status = str(raw_status_value or '').upper()
    denied = _alpha_source_class_cannot_certify(source_class_value)
    cited = raw_status == 'CITED' and not denied
    output_status = (
        str(entry_output_status)
        if entry_output_status not in (None, '')
        else (
            'sourced_with_surface_proxy'
            if cited
            else 'status_bearing'
        )
    )
    if not cited:
        output_status = 'status_bearing'

    payload = {
        'citation_status': 'CITED' if cited else 'UNCERTIFIED',
        'status': 'sourced' if cited else 'UNCERTIFIED',
        'output_status': output_status,
    }
    if denied:
        payload['certification_status_reason'] = (
            f'{label} source_class '
            f'{_alpha_certification_source_class_token(source_class_value)} '
            'cannot certify'
        )
    elif raw_status not in {'CITED', 'UNCERTIFIED'}:
        payload['certification_status_reason'] = (
            f'{label} override lacks '
            'CITED/UNCERTIFIED certification status'
        )
    return payload


def _cold_wall_condensation_record_payload(
    species: str,
    evaluation: Mapping[str, Any],
) -> dict[str, Any]:
    block = _cold_wall_condensation_spec(species)
    if block is None:
        return {}
    status = str(block.get('status', '')).upper()
    denied = _alpha_source_class_cannot_certify(block.get('source_class'))
    cited = status == 'CITED' and not denied
    output_status = str(block.get('output_status') or (
        'sourced_with_surface_proxy'
        if cited
        else 'status_bearing'
    ))
    if not cited:
        output_status = 'status_bearing'
    payload = {
        'source': str(block.get('source', '')),
        'source_url': block.get('source_url'),
        'source_class': str(block.get('source_class', '')),
        'status': 'sourced' if cited else 'UNCERTIFIED',
        'citation_status': 'CITED' if cited else 'UNCERTIFIED',
        'envelope': block.get('uncertainty_envelope'),
        'uncertainty_flag': block.get('uncertainty_flag'),
        'output_status': output_status,
        'cold_wall_condensation': True,
        'cold_wall_condensation_temperature_rule': (
            'T_K < alpha_s_valid_range_K[0]'
        ),
    }
    if denied:
        payload['certification_status_reason'] = (
            'cold-wall condensation source_class '
            f'{_alpha_certification_source_class_token(block.get("source_class"))} '
            'cannot certify'
        )
    floor = evaluation.get('alpha_s_cold_wall_validity_floor_K')
    if floor is not None:
        payload['cold_wall_condensation_validity_floor_K'] = floor
    return payload


_ANTOINE_TELEMETRY_CONTEXT: ContextVar[
    tuple[MutableMapping[str, Dict[str, Any]] | None, list[str] | None] | None
] = ContextVar('condensation_antoine_telemetry_context', default=None)


def _valid_temperature_range_K(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    try:
        low = float(value[0])
        high = float(value[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(low) and math.isfinite(high) and low <= high):
        return None
    return [low, high]


def _scalar_alpha_s_spec(value: Any, temperature_range_K: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value
    valid_range = _valid_temperature_range_K(temperature_range_K)
    if valid_range is None:
        return value
    return {
        'form': 'scalar',
        'value': value,
        'temperature_range_K': valid_range,
    }


def _alpha_s_extrapolation_warning(
    species: str,
    form: str,
    T_K: float,
    valid_low: float,
    valid_high: float,
) -> str:
    return (
        f'{species} alpha_s {form} coefficient extrapolated beyond '
        f'valid_range_K [{valid_low:g}, {valid_high:g}] at {T_K:.2f} K'
    )


def _alpha_s_scalar_evaluation(
    species: str,
    T_K: float,
    spec: Mapping[str, Any],
) -> tuple[float, dict[str, Any]]:
    try:
        value = float(spec.get('value'))
    except (TypeError, ValueError) as exc:
        raise ValueError(f'alpha_s({species}): scalar coefficient required') from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError(f'alpha_s({species}): scalar outside [0, 1]')

    valid_range = _valid_temperature_range_K(spec.get('temperature_range_K'))
    extrapolated = False
    result: dict[str, Any] = {
        'species': str(species),
        'alpha_s': value,
        'alpha_s_form': 'scalar',
        'alpha_s_temperature_K': T_K,
        'alpha_s_extrapolated': False,
    }
    if (
        spec.get(ALPHA_AUTHORITY_STATUS_FIELD)
        == ANALYTICAL_UPPER_BOUND_ALPHA_STATUS
    ):
        result[ALPHA_AUTHORITY_STATUS_FIELD] = (
            ANALYTICAL_UPPER_BOUND_ALPHA_STATUS
        )
    if valid_range is not None:
        valid_low, valid_high = valid_range
        extrapolated = not (valid_low <= T_K <= valid_high)
        result.update({
            'alpha_s_valid_range_K': [valid_low, valid_high],
            'alpha_s_temperature_range_K': [valid_low, valid_high],
            'alpha_s_extrapolated': extrapolated,
        })
        if extrapolated:
            result['alpha_s_extrapolation_warning'] = (
                _alpha_s_extrapolation_warning(
                    species,
                    'scalar',
                    T_K,
                    valid_low,
                    valid_high,
                )
            )
            result[
                'alpha_s_temperature_below_valid_range'
                if T_K < valid_low
                else 'alpha_s_temperature_above_valid_range'
            ] = True
    return value, result


def _alpha_s_extrapolation_warnings_from_provenance(
    provenance_by_species: Mapping[str, Any],
) -> list[str]:
    warnings_out: list[str] = []
    for by_record in provenance_by_species.values():
        if not isinstance(by_record, Mapping):
            continue
        for record in by_record.values():
            if not isinstance(record, Mapping):
                continue
            warning = record.get('alpha_s_extrapolation_warning')
            if warning is not None:
                text = str(warning)
                if text and text not in warnings_out:
                    warnings_out.append(text)
    return warnings_out


def _with_antoine_telemetry_context(
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None,
    antoine_extrapolation_warnings: list[str] | None,
) -> Any:
    if antoine_extrapolations is None and antoine_extrapolation_warnings is None:
        return None
    return _ANTOINE_TELEMETRY_CONTEXT.set((
        antoine_extrapolations,
        antoine_extrapolation_warnings,
    ))


def _reset_antoine_telemetry_context(token: Any) -> None:
    if token is not None:
        _ANTOINE_TELEMETRY_CONTEXT.reset(token)


def _resolve_antoine_telemetry(
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None,
    antoine_extrapolation_warnings: list[str] | None,
) -> tuple[MutableMapping[str, Dict[str, Any]] | None, list[str] | None]:
    if antoine_extrapolations is not None or antoine_extrapolation_warnings is not None:
        return antoine_extrapolations, antoine_extrapolation_warnings
    context = _ANTOINE_TELEMETRY_CONTEXT.get()
    if context is None:
        return None, None
    return context


def _alpha_s_spec_from_entry(species: str, entry: Any) -> Any:
    if isinstance(entry, Mapping):
        if 'value_ref' in entry:
            ref_record = _sticking_entry_ref_record(
                str(entry.get('species', species)),
                entry,
            )
            if ref_record is None:
                raise ValueError(
                    f'alpha_s({species}): unresolved value_ref '
                    f'{entry.get("value_ref")!r}'
                )
            return _scalar_alpha_s_spec(
                ref_record.get('value'),
                ref_record.get('temperature_range_K'),
            )
        for key in ('value', 'alpha_s', 'alpha_s_value'):
            if key in entry:
                return _scalar_alpha_s_spec(
                    entry.get(key),
                    entry.get('temperature_range_K'),
                )
        return None
    return entry


class _ArrheniusAlphaUnderflow(ValueError):
    """Arrhenius alpha_s underflowed to exact 0.0 below its valid domain.

    ValueError subclass so the module's invalid-input contract is unchanged;
    the distinct type lets the SiO cold-wall override claim temperatures
    below its documented validity floor without masking the refusal.
    """


def _alpha_s_evaluation(
    species: str,
    T_K: float,
    spec: Any,
) -> tuple[float, dict[str, Any]]:
    try:
        T_K = float(T_K)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'alpha_s({species}): T_K must be numeric') from exc
    if not math.isfinite(T_K) or T_K <= 0.0:
        raise ValueError(f'alpha_s({species}): T_K must be finite and > 0')

    try:
        spec = parse_alpha_value(spec)
    except AlphaSpecError as exc:
        detail = str(exc)
        if detail == 'arrhenius A and B must be finite and positive':
            detail = 'arrhenius A/B must be finite and > 0'
        else:
            detail = f'malformed coefficient spec: {detail}'
        raise ValueError(f'alpha_s({species}): {detail}') from exc

    if isinstance(spec, Mapping):
        form = spec.get('form')
        if form == 'scalar':
            return _alpha_s_scalar_evaluation(species, T_K, spec)
        if form != 'arrhenius':
            raise ValueError(f'alpha_s({species}): malformed coefficient spec')
        required_fields = (
            'A',
            'B',
            'valid_range_K',
            'uncertainty_envelope',
            'cite',
            'status',
        )
        missing_fields = [field for field in required_fields if field not in spec]
        if missing_fields:
            raise ValueError(
                f'alpha_s({species}): malformed arrhenius coefficient spec; '
                f"missing {', '.join(missing_fields)}"
            )
        try:
            A = float(spec['A'])
            B = float(spec['B'])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f'alpha_s({species}): malformed arrhenius coefficient spec'
            ) from exc
        if (
            not math.isfinite(A)
            or not math.isfinite(B)
            or A <= 0.0
            or B <= 0.0
        ):
            raise ValueError(
                f'alpha_s({species}): arrhenius A/B must be finite and > 0'
            )
        cite = str(spec.get('cite') or '').strip()
        status = str(spec.get('status') or '').upper()
        if not cite or status not in {'CITED', 'UNCERTIFIED'}:
            raise ValueError(
                f'alpha_s({species}): malformed arrhenius coefficient metadata'
            )
        valid_range = spec.get('valid_range_K')
        if not isinstance(valid_range, (list, tuple)) or len(valid_range) != 2:
            raise ValueError(f'alpha_s({species}): malformed valid_range_K')
        try:
            valid_low = float(valid_range[0])
            valid_high = float(valid_range[1])
        except (TypeError, ValueError) as exc:
            raise ValueError(f'alpha_s({species}): malformed valid_range_K') from exc
        if (
            not math.isfinite(valid_low)
            or not math.isfinite(valid_high)
            or valid_low <= 0.0
            or valid_high < valid_low
        ):
            raise ValueError(f'alpha_s({species}): malformed valid_range_K')
        envelope = spec.get('uncertainty_envelope')
        if not isinstance(envelope, (list, tuple)) or len(envelope) != 2:
            raise ValueError(
                f'alpha_s({species}): malformed uncertainty_envelope'
            )
        try:
            envelope_low = float(envelope[0])
            envelope_high = float(envelope[1])
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f'alpha_s({species}): malformed uncertainty_envelope'
            ) from exc
        if (
            not math.isfinite(envelope_low)
            or not math.isfinite(envelope_high)
            or not 0.0 <= envelope_low <= envelope_high <= 1.0
        ):
            raise ValueError(
                f'alpha_s({species}): malformed uncertainty_envelope'
            )
        extrapolated = not (valid_low <= T_K <= valid_high)
        value = A * math.exp(-B / T_K)
        raw_value = value
        if species == 'Fe' and extrapolated:
            # b-808: extend the published Fe fit, rather than holding a band
            # edge. Alpha is a probability: its high-T limit A > 1 is capped
            # at unity. Its positive low-T tail can underflow numerically;
            # nextafter keeps (0,1] without claiming a measured zero.
            value = min(1.0, max(math.nextafter(0.0, 1.0), value))
        if not math.isfinite(value) or value > 1.0:
            raise ValueError(f'alpha_s({species}): evaluated value outside [0, 1]')
        if value <= 0.0:
            # A*exp(-B/T) > 0 mathematically; an exact 0.0 is floating-point
            # underflow far below valid_range_K. That is out-of-domain, not
            # a measured perfectly non-sticking zero (b-311 secondary).
            raise _ArrheniusAlphaUnderflow(
                f'alpha_s({species}): arrhenius evaluation underflowed to '
                f'0.0 at {T_K:g} K (domain floor {valid_low:g} K); '
                'out-of-domain, not a non-sticking measurement'
            )
        result = {
            'species': str(species),
            'alpha_s': value,
            'alpha_s_form': 'arrhenius',
            'alpha_s_temperature_K': T_K,
            'alpha_s_A': A,
            'alpha_s_B': B,
            'alpha_s_valid_range_K': (
                [valid_low, valid_high]
                if valid_low is not None and valid_high is not None
                else None
            ),
            'alpha_s_extrapolated': extrapolated,
            'alpha_s_uncertainty_envelope': [envelope_low, envelope_high],
            'alpha_s_cite': cite,
            'alpha_s_status': status,
        }
        if T_K > valid_high or (species == 'Fe' and extrapolated):
            result[
                'alpha_s_temperature_above_valid_range'
                if T_K > valid_high
                else 'alpha_s_temperature_below_valid_range'
            ] = True
            result['alpha_s_extrapolation_warning'] = (
                _alpha_s_extrapolation_warning(
                    species,
                    'arrhenius',
                    T_K,
                    valid_low,
                    valid_high,
                )
            )
        if species == 'Fe' and extrapolated:
            result.update({
                'alpha_s_raw_arrhenius': raw_value,
                'alpha_s_extrapolation_method': 'bounded_arrhenius',
                'alpha_s_authority_level': 'extrapolated',
                'alpha_s_extrapolation_reason': 'temperature_outside_certified_band',
            })
        return value, result

    try:
        value = float(spec)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'alpha_s({species}): scalar coefficient required') from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError(f'alpha_s({species}): scalar outside [0, 1]')
    return value, {
        'species': str(species),
        'alpha_s': value,
        'alpha_s_form': 'scalar',
        'alpha_s_temperature_K': T_K,
        'alpha_s_extrapolated': False,
    }


def alpha_s(
    species: str,
    T_K: float,
    context: MutableMapping[str, Any] | Mapping[str, Any] | None = None,
) -> float:
    species_name = str(species)
    spec = None
    if isinstance(context, Mapping):
        if 'coefficient_spec' in context:
            spec = context.get('coefficient_spec')
        elif 'entry' in context:
            spec = _alpha_s_spec_from_entry(species_name, context.get('entry'))
    if spec is None:
        spec = _alpha_s_spec_from_entry(
            species_name,
            _sticking_species_entry(species_name),
        )
    value, evaluation = _alpha_s_evaluation(species_name, T_K, spec)
    if isinstance(context, MutableMapping):
        context['alpha_s_evaluation'] = dict(evaluation)
    return value


def _nominal_sticking_value(value: Any) -> float:
    if isinstance(value, Mapping):
        prior = value.get('prior_scalar')
        if isinstance(prior, Mapping) and 'value' in prior:
            value = prior.get('value')
        else:
            return 0.0
    try:
        alpha_value = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(alpha_value):
        return 0.0
    return max(0.0, min(1.0, alpha_value))


STICKING_COEFF = {
    str(species): _nominal_sticking_value(entry.get('value'))
    for species, entry in _sticking_species_entries().items()
    if isinstance(entry, Mapping)
}


# ``MAX_STIR_FACTOR`` + ``clamp_stir_factor`` are canonical in
# ``simulator/state.py`` (where ``MeltState.stir_factor`` lives). They
# are imported here so the condensation Sherwood-enhancement honours the
# same ceiling as the evaporation diagnostic clamp at
# ``engines/builtin/evaporation_flux.py``. See ``StirState``
# doc for the consumer mapping and the codex/gstack reviewer
# trail that surfaced the clamp-asymmetry P1.


def _stirring_enhanced_sherwood(
    stir_factor: float | None = None,
    sherwood_laminar: float = DEFAULT_SHERWOOD_LAMINAR,
    *,
    radial_stir_factor: float | None = None,
) -> float:
    """Enhanced Sherwood number for induction-stirred gas-pipe boundary
    layer.

    For an unstirred, fully-developed laminar pipe flow with constant
    wall concentration the asymptotic Sherwood number is 3.66 (Bird/
    Stewart/Lightfoot Eq 14.4-9). The implementation treats the radial
    stir factor as an operator-controlled proxy and increases Sh by its
    square root. It does not model an EM field, vortex, gas velocity, or
    Reynolds number, so it does not establish a causal stirring mechanism.
    The mapping is a mild forced-convection correction in the Frössling style
    (`Sh = 2 + 0.6 Re^0.5 Sc^0.33`) without committing to a particular
    pipe-vs-tank correlation (the geometry is hybrid).

    0.5.3 Phase B (2-axis stirring) — which axis drives Sh:

    The Sherwood enhancement reads the RADIAL stirring axis as the
    configured gas-side transport proxy. The axial axis is diagnostic-only
    in ``engines/builtin/evaporation_flux.py`` and drives the assumed
    metal cross-pool relaxation in ``simulator/metal_stratification.py``.
    Mixing the axes would apply the wrong consumer input.

    Signature contract (post-0.5.3):

    - ``radial_stir_factor`` (kwarg): canonical 2-axis caller path.
      Pass ``melt.stir_state.radial`` through
      ``CondensationModel.configure_operating_conditions`` →
      ``_series_resistance_deposition_flux_mol_m2_s`` → here.
    - ``stir_factor`` (positional): legacy scalar entry point preserved
      for backward-compat with pre-0.5.3 callers AND for direct-call
      unit tests that exercise the BSL Sh = 3.66·√stir_factor relation
      without going through the 2-axis ``StirState``. Historically this
      WAS the Sh driver, so treating it as the radial equivalent when
      no ``radial_stir_factor`` is supplied keeps every legacy caller
      and test green.
    - Precedence: ``radial_stir_factor`` wins if both are supplied
      (the new explicit kwarg cannot be silently overridden by a
      stale positional fallback).
    - Both ``None``: caller didn't drive Sh at all → no-stir laminar
      baseline (``Sh = 3.66``).

    Constrained: the driving factor is clamped to ``[0.0,
    MAX_STIR_FACTOR]`` at the operator boundary, with a Sh physics
    floor at 1.0 (laminar baseline never collapses to zero). The 10×
    input ceiling is an unsourced engineering placeholder (b-1015), not
    a measured gas-side boundary-layer limit.

    Returns: Sh in the range [``sherwood_laminar``, ~11.6] for the
    driving radial factor in [0, MAX_STIR_FACTOR].

    Two-tier clamp (codex /code-review max-effort, Phase B):

    - ``clamp_stir_factor`` is the OPERATOR-facing clamp ``[0, 10]``.
      It maps non-finite/bool/etc. inputs to 0; axial=0 remains an
      evaporation diagnostic value, not an evaporation stop command.
    - This helper applies its OWN physics floor at ``1.0`` so that
      Sherwood never drops below the BSL laminar-pipe asymptote
      ``Sh = 3.66`` regardless of operator value. Without stirring
      the gas-side boundary layer still has finite natural-convection
      transport; ``Sh = 0`` is unphysical.

    Net mapping for the Sherwood path:

    - factor = 0 (radial input floor): Sh = 3.66 (laminar baseline)
    - factor = 1 (no radial stir): Sh = 3.66 (matches)
    - factor = 6 (legacy C2A scalar default): Sh ≈ 9.0
    - factor = 10 (operator ceiling): Sh ≈ 11.6
    - factor = 100: clamped to 10, then Sh ≈ 11.6
    - factor = NaN: sanitised to 0, then Sh = 3.66 (defensive baseline)
    """
    # Precedence: explicit ``radial_stir_factor`` wins over the legacy
    # positional ``stir_factor``. Both None → no-stir baseline (1.0).
    if radial_stir_factor is not None:
        operator_value = clamp_stir_factor(radial_stir_factor)
    elif stir_factor is not None:
        # Legacy scalar caller: pre-0.5.3 ``stir_factor`` historically
        # drove Sh, so map it to the same operator-bounded value as
        # the new radial path would. Pre-Phase-B tests + direct call
        # sites in this module stay green via this fallback.
        operator_value = clamp_stir_factor(stir_factor)
    else:
        operator_value = 1.0
    # Physics floor: Sherwood must not drop below the laminar
    # asymptote. ``operator_value=0`` (minimum radial input) maps here
    # to Sh = sherwood_laminar, not Sh = 0.
    sh_input = max(1.0, operator_value)
    return float(sherwood_laminar) * math.sqrt(sh_input)


def read_gram_lab_exposed_melt_area(
    lab_geometry: Mapping[str, Any] | None,
) -> float | None:
    """Printed gram-lab melt face, or None when this geometry has no sample face.

    None means the mapping is not a gram-lab sample. The scale token is
    ``LAB_GEOMETRY_SCALE``. A gram-lab sample whose area is null or blank
    raises ``exposed_melt_area_not_printed``. A present value that is not
    a finite positive declared scalar raises
    ``invalid_lab_geometry_positive_value``. Numeric strings stay admitted.
    A binary scalar, and an integer that ``float()`` cannot convert, are
    that refusal. ``LabGeometryError`` is a ``ValueError``, so this
    function raises it outside the conversion ``except``.
    """
    if not isinstance(lab_geometry, Mapping):
        return None
    if str(lab_geometry.get('scale') or '').strip() != LAB_GEOMETRY_SCALE:
        return None
    sample = lab_geometry.get('sample')
    if not isinstance(sample, Mapping):
        return None
    raw_area = sample.get('exposed_melt_area_m2', None)
    if raw_area in (None, ''):
        raise LabGeometryError(
            'exposed_melt_area_not_printed',
            'lab_geometry.sample.exposed_melt_area_m2 is null; '
            'size_crucible must not supply the melt face',
        )
    try:
        if is_declared_real_scalar(raw_area, allow_numeric_str=True):
            area: float | None = float(raw_area)
        else:
            area = None
    except (TypeError, ValueError, OverflowError) as exc:
        raise LabGeometryError(
            'invalid_lab_geometry_positive_value',
            'lab_geometry.sample.exposed_melt_area_m2 must be finite positive',
        ) from exc
    if area is None or not math.isfinite(area) or area <= 0.0:
        raise LabGeometryError(
            'invalid_lab_geometry_positive_value',
            'lab_geometry.sample.exposed_melt_area_m2 must be finite positive',
        )
    return area


def gram_lab_exposed_melt_area_bridge(
    lab_geometry: Mapping[str, Any] | None,
) -> dict[str, Any]:
    try:
        area = read_gram_lab_exposed_melt_area(lab_geometry)
    except LabGeometryError as exc:
        if exc.code != 'exposed_melt_area_not_printed':
            raise
        return {}
    if area is None:
        return {}
    return {
        'effective_exposed_area_m2': area,
        'area_basis': LAB_EXPOSED_MELT_AREA_BASIS,
    }


def _neufeld_collision_integral_omega_d(T_star: float) -> float:
    """Neufeld 1972 correlation for the dimensionless collision integral
    ``Ω_D`` as a function of the reduced temperature
    ``T* = k_B * T / ε_AB``.

    Premise: ``T* = T / sqrt((ε_A/k_B)(ε_B/k_B))`` with this module's
    ``_LENNARD_JONES_PARAMS`` and N2 ``ε/k_B = 71.4 K``. At 1500-2000 K
    that gives T* ≈ 2.3-3.1 for Fe/Cr/Ti, ≈ 3.2-4.3 for Al, ≈ 5.4-7.1
    for Mn, and 21-28 for SiO. T* = 50 is unreachable on this table
    (would need ε_AB/k_B ≈ 30-40 K, below N2's own 71.4 K).

    The Neufeld, Janzen & Aziz (1972) correlation interval is
    ``0.3 <= T* <= 100`` (J. Chem. Phys. 57, 1100), with probable error
    below 0.1% inside that interval. This helper still evaluates T* <= 0
    as 1.0 and does not refuse out-of-interval T*.

    Reference: Neufeld, P.D., Janzen, A.R., Aziz, R.A.,
    "Empirical equations to calculate 16 of the transport collision
    integrals for the Lennard-Jones (12-6) potential",
    J. Chem. Phys. 57, 1100 (1972).
    """
    if T_star <= 0.0:
        return 1.0
    return (
        1.06036 / (T_star ** 0.1561)
        + 0.193 / math.exp(0.47635 * T_star)
        + 1.03587 / math.exp(1.52996 * T_star)
        + 1.76474 / math.exp(3.89411 * T_star)
    )


# Bird, Stewart & Lightfoot, Transport Phenomena, 2nd ed., the working
# Chapman–Enskog equation (their Eq. 17.3-10): D_AB in cm²/s with the
# sqrt(1/M_A + 1/M_B) mass grouping and P in atm. The reduced-mass form
# below multiplies by √2. See _chapman_enskog_d_ab_m2_s.
_CHAPMAN_ENSKOG_BSL_SQRT_MASS_PREFACTOR = 0.0018583
_CHAPMAN_ENSKOG_REDUCED_MASS_PREFACTOR = (
    _CHAPMAN_ENSKOG_BSL_SQRT_MASS_PREFACTOR * math.sqrt(2.0)
)


def _chapman_enskog_d_ab_m2_s(
    species: str,
    T_K: float,
    pressure_pa: float,
    carrier: str = DEFAULT_CARRIER_GAS,
    *,
    species_params: tuple[float, float, float] | None = None,
) -> float:
    """Binary diffusion coefficient ``D_AB`` for ``species`` in
    ``carrier`` gas at ``T_K``, ``pressure_pa``. Returns m²/s.

    Premise. Bird, Stewart & Lightfoot, *Transport Phenomena*, 2nd ed.,
    Eq. 17.3-10 (the Hirschfelder / Chapman–Enskog working equation):

        D_AB [cm²/s] = 0.0018583 * T[K]^{3/2} * sqrt(1/M_A + 1/M_B)
                       / (P[atm] * σ_AB[Å]² * Ω_D)

    M_A and M_B are g/mol. Ω_D is the dimensionless Neufeld collision
    integral (Neufeld, Janzen & Aziz, J. Chem. Phys. 57, 1100, 1972).
    The constant 0.0018583 is defined for pressure in atmospheres, not bar.

    Algebra. This function groups the mass as the Reid reduced mass

        M_AB = 2 / (1/M_A + 1/M_B)          [g/mol]

    so sqrt(1/M_A + 1/M_B) = sqrt(2/M_AB) = √2 / sqrt(M_AB). Substituting:

        D_AB [cm²/s] = (0.0018583 * √2) * T^{3/2}
                       / (P[atm] * sqrt(M_AB) * σ_AB² * Ω_D)

        prefactor = 0.0018583 * √2 = 0.002628033

        P[atm] = P[Pa] / 101325
        D_AB [m²/s] = D_AB [cm²/s] * 1e-4

    σ_AB = (σ_A + σ_B) / 2 in Å. Ω_D is evaluated at T* = T / ε_AB.

    Unit check. With T in K, P in atm, M in g/mol and σ in Å, the
    0.0018583 quotient is cm²/s. Multiplying by √2 only rewrites the
    mass grouping; it does not change dimensions. The trailing ×1e-4
    converts cm² to m² (1 m² = 10^4 cm²).

    The constant 0.00266 is that same prefactor rounded for pressure in
    bar: 0.002628033 * (101325/100000) = 0.00266285 ≈ 0.00266 (Reid,
    Prausnitz & Poling, *The Properties of Gases and Liquids*, Eq. 11-3.2).
    Using 0.00266 together with P in atm overstated D_AB by
    0.00266 / 0.002628033 = 1.216%.

    Sanity. O2 self-diffusion at 1 atm from these BSL Table E.1 Lennard-Jones
    parameters (σ = 3.467 Å, ε/k = 106.7 K, M = 31.998 g/mol): 0.2054 cm²/s
    at 298.15 K and 1.630 cm²/s at 1000 K. NIST TN 2279 (Burgess 2024),
    ln(D/cm² s⁻¹) = −10.787 − 44.220/T + 1.649 ln(T), fit to Hellmann's
    O2–O2 ab initio values over 55–2000 K, gives 0.2144 cm²/s and
    1.750 cm²/s. The helper is 4.2% and 6.9% low. That is inside
    Chapman–Enskog accuracy for a Lennard-Jones pair; the collision
    diameter is not adjusted to close the gap.

    ``species_params`` lets a caller supply a path-local proxy without adding
    it to the shared condensation table. Returns 0 on unknown species (caller
    falls back to the legacy constant via the explicit
    ``diffusion_coefficient_m2_s`` parameter on the flux callers).
    """
    if species_params is None:
        species_params = _LENNARD_JONES_PARAMS.get(species)
    carrier_key = _canonical_carrier_gas_key(carrier)
    carrier_params = _LENNARD_JONES_PARAMS.get(carrier_key)
    if species_params is None or carrier_params is None:
        return 0.0
    if T_K <= 0.0 or pressure_pa <= 0.0:
        return 0.0
    sigma_a, eps_a, M_a = species_params
    sigma_b, eps_b, M_b = carrier_params
    sigma_ab = 0.5 * (sigma_a + sigma_b)            # Angstrom
    eps_ab = math.sqrt(eps_a * eps_b)               # K
    M_ab_reduced = 2.0 / (1.0 / M_a + 1.0 / M_b)    # g/mol
    T_star = T_K / eps_ab
    omega_d = _neufeld_collision_integral_omega_d(T_star)
    pressure_atm = pressure_pa / STANDARD_ATMOSPHERE_PA
    if pressure_atm <= 0.0:
        return 0.0
    # cm²/s by the reduced-mass BSL form, then convert to m²/s (1 cm² = 1e-4 m²)
    D_AB_cm2_s = (
        _CHAPMAN_ENSKOG_REDUCED_MASS_PREFACTOR * (T_K ** 1.5)
        / (pressure_atm * math.sqrt(M_ab_reduced)
           * (sigma_ab ** 2) * omega_d)
    )
    return D_AB_cm2_s * 1.0e-4


# Chapman–Enskog viscosity. μ [Pa·s] = 2.6693e-6 * sqrt(M[g/mol] * T[K])
# / (σ[Å]^2 * Ω^(2,2)*). 26.693 micropoise times 1e-7 Pa·s per micropoise
# is 2.6693e-6. Neufeld, Janzen & Aziz, J. Chem. Phys. 57, 1100 (1972),
# give Ω^(2,2)*; the same paper's Ω^(1,1)* is ``_neufeld_collision_integral_omega_d``.
_CHAPMAN_ENSKOG_VISCOSITY_PA_S_PREFACTOR = 2.6693e-6
_MONATOMIC_CARRIER_GASES = frozenset({'He', 'Ar', 'Kr'})
_POLYATOMIC_CARRIER_GASES = frozenset({'N2', 'O2', 'CO2'})
HEAT_TRANSFER_LEWIS_UNITY_ASSUMED = 'heat_transfer_lewis_unity_assumed'
_CEA_CARRIER_EXTRACT = (
    DATA_DIR / 'literature' / 'extracts' / 'nasa-cea-thermo.yaml'
)


def _neufeld_collision_integral_omega_v(T_star: float) -> float:
    """Neufeld 1972 Ω^(2,2)* for viscosity, at reduced temperature T*.

    Premise. The collision integral is dimensionless. T* = T / (ε/k)
    from the carrier Lennard-Jones row. Neufeld, Janzen & Aziz,
    J. Chem. Phys. 57, 1100 (1972), eq. for Ω^(2,2)* over 0.3 <= T* <= 100:

        Ωv = 1.16145 T*^-0.14874
             + 0.52487 exp(-0.77320 T*)
             + 2.16178 exp(-2.43787 T*)

    This helper does not refuse T* outside that interval, matching
    ``_neufeld_collision_integral_omega_d``. T* <= 0 is not a reduced
    temperature; the fit's negative power is undefined there, so the
    helper returns 1.
    """

    if T_star <= 0.0:
        return 1.0
    return (
        1.16145 * T_star ** -0.14874
        + 0.52487 * math.exp(-0.77320 * T_star)
        + 2.16178 * math.exp(-2.43787 * T_star)
    )


def _chapman_enskog_viscosity_pa_s(carrier_gas: str, temperature_K: float) -> float:
    """Carrier viscosity in Pa·s from the Lennard-Jones row and Neufeld Ω^(2,2)*.

    Premise. Chapman–Enskog viscosity for a pure Lennard-Jones gas. The
    working prefactor is 2.6693e-6 when M is g/mol, σ is Å, and T is K
    (26.693 micropoise × 1e-7 Pa·s/μP). Ω^(2,2)* is
    ``_neufeld_collision_integral_omega_v`` (Neufeld 1972).

    Algebra. μ = 2.6693e-6 * sqrt(M T) / (σ^2 Ωv).

    Unit check. sqrt(g/mol * K) / Å^2 is the grouping the micropoise
    prefactor was fitted to. Multiplying by 1e-7 Pa·s/μP yields Pa·s.

    A missing Lennard-Jones row is missing input. The heat path must not
    invent a viscosity.
    """

    carrier_key = _canonical_carrier_gas_key(carrier_gas)
    row = _LENNARD_JONES_PARAMS.get(carrier_key)
    if row is None:
        raise DepositionInputRefusal(
            'lennard_jones',
            carrier_key,
            'carrier has no Lennard-Jones row',
        )
    temperature_K = _deposition_finite_scalar('T_film_K', temperature_K)
    if temperature_K <= 0.0:
        raise DepositionInputRefusal(
            'T_film_K', temperature_K, 'must be above absolute zero',
        )
    sigma_angstrom, epsilon_over_k_K, molar_mass_g_mol = row
    if sigma_angstrom <= 0.0 or epsilon_over_k_K <= 0.0 or molar_mass_g_mol <= 0.0:
        raise DepositionInputRefusal(
            'lennard_jones',
            carrier_key,
            'carrier Lennard-Jones row must be positive',
        )
    omega_v = _neufeld_collision_integral_omega_v(temperature_K / epsilon_over_k_K)
    if not math.isfinite(omega_v) or omega_v <= 0.0:
        raise DepositionInputRefusal(
            'lennard_jones',
            carrier_key,
            'Neufeld viscosity collision integral must be positive',
        )
    return (
        _CHAPMAN_ENSKOG_VISCOSITY_PA_S_PREFACTOR
        * math.sqrt(molar_mass_g_mol * temperature_K)
        / (sigma_angstrom ** 2 * omega_v)
    )


@lru_cache(maxsize=1)
def _polyatomic_carrier_cea_polynomials() -> dict[str, Any]:
    """NASA CEA gas records for N2, O2, and CO2. Missing file → empty map.

    The loader in ``simulator.chemistry.offgas_fo2`` is the other reader of
    this extract. It stays there: it raises ``OffgasFO2Unavailable`` for the
    water-gas-shift species, and this heat path must not import that
    diagnostic to obtain a heat capacity.
    """

    from simulator.vapour_rail.nasa_cea import Nasa9Segment, NasaCeaPolynomial

    if not _CEA_CARRIER_EXTRACT.is_file():
        return {}
    extract = load_cached_safe_yaml(_CEA_CARRIER_EXTRACT.read_text(encoding='utf-8'))
    species = extract.get('species') if isinstance(extract, Mapping) else None
    if not isinstance(species, Mapping):
        return {}
    polynomials: dict[str, Any] = {}
    for name in _POLYATOMIC_CARRIER_GASES:
        entry = species.get(name)
        if not isinstance(entry, Mapping):
            continue
        observations = entry.get('observations')
        if not isinstance(observations, list):
            continue
        observation = next(
            (
                item for item in observations
                if isinstance(item, Mapping) and item.get('type') == 'gibbs_table'
            ),
            None,
        )
        if not isinstance(observation, Mapping):
            continue
        values = observation.get('values')
        if not isinstance(values, Mapping):
            continue
        if values.get('evaluator_family') != 'nasa_cea_9':
            continue
        segments = values.get('segments')
        if not isinstance(segments, list) or not segments:
            continue
        polynomials[name] = NasaCeaPolynomial(
            name=name,
            family='nasa_cea_9',
            standard_state='gas',
            segments=tuple(
                Nasa9Segment(
                    T_min_K=float(segment['T_min_K']),
                    T_max_K=float(segment['T_max_K']),
                    coefficients=tuple(segment['a_coefficients']),
                    b1=float(segment['b1']),
                    b2=float(segment['b2']),
                    exponents=tuple(segment['exponents']),
                )
                for segment in segments
                if isinstance(segment, Mapping)
            ),
        )
    return polynomials


def _carrier_molar_cp_j_per_mol_k(
    carrier_key: str,
    temperature_K: float,
) -> float | None:
    """Molar Cp in J/(mol·K), or None when no segment covers this temperature.

    Monatomic He, Ar, and Kr use Cp = 5/2 R. That is the Eucken premise
    (no internal contribution), not a stand-in for a missing polynomial.
    The CEA records for those three evaluate to Cp/R = 2.5 within 1e-6
    on the segments quoted in ``_stage_heat_exchanger_ntu``.

    N2, O2, and CO2 read the NASA CEA extract. A temperature outside
    every segment, or a carrier with no record, returns None. The caller
    then uses Le = 1 and names the gap. It does not invent a Cp.
    """

    if carrier_key in _MONATOMIC_CARRIER_GASES:
        return 2.5 * GAS_CONSTANT_J_MOL_K
    if carrier_key not in _POLYATOMIC_CARRIER_GASES:
        return None
    polynomial = _polyatomic_carrier_cea_polynomials().get(carrier_key)
    if polynomial is None:
        return None
    from simulator.vapour_rail.nasa_cea import NasaCeaDomainError

    try:
        cp_over_r = polynomial.evaluate(temperature_K).cp_over_R
    except NasaCeaDomainError:
        return None
    if not math.isfinite(cp_over_r) or cp_over_r <= 0.0:
        return None
    return cp_over_r * GAS_CONSTANT_J_MOL_K


def _carrier_self_lewis_number(
    carrier_gas: str,
    temperature_K: float,
    pressure_pa: float,
) -> tuple[float, str | None]:
    """Carrier self-Lewis number Le_self = α / D_self, and a notice if Cp is missing.

    Premise. Chilton–Colburn equates the heat and mass j-factors, so the
    heat NTU on a coefficient already built from carrier self-diffusion is

        NTU_heat = Le_self^(2/3) · k_c · A / Q,
        Le_self = α / D_self,   α = k / (ρ cp).

    A metal-vapour Lewis number is not applied on top of D_self.

    Viscosity. Neufeld 1972 Ω^(2,2)* and

        μ [Pa·s] = 2.6693e-6 sqrt(M[g/mol] T) / (σ[Å]^2 Ωv)

    from ``_chapman_enskog_viscosity_pa_s``. D_self is
    ``_chapman_enskog_d_ab_m2_s`` of the carrier in itself.

    Conductivity. Eucken, Physikalische Zeitschrift 14, 324 (1913),
    for a monatomic gas:

        k = (15/4) (R/M) μ

    with M in kg/mol, so R/M is J/(kg·K) and k is W/(m·K). The polyatomic
    form used for N2, O2, and CO2 is the modified Eucken correction, with
    the internal heat carried by the self-diffusion term:

        k = (μ/M) [ (15/4) R + (ρ D_self / μ) (Cp − 5/2 R) ]

    Cp is the molar heat capacity. ρ = P M / (R T) for an ideal gas.
    cp on a mass basis is Cp / M.

    Algebra. α = k M / (ρ Cp). Substituting k:

        α = (μ /(ρ Cp)) [ (15/4) R + (ρ D_self / μ) (Cp − 5/2 R) ]
        Le_self = α / D_self
                = 1 + (R/Cp) [ (15/4) (μ /(ρ D_self)) − 5/2 ]

    Limit. Cp = 5/2 R (monatomic, or the modified-Eucken internal term
    switched off) cancels the second addend inside k and leaves

        α = (3/2) μ / ρ = 1.5 μ R T / (P M),

    which is k = (15/4) (R/M) μ together with cp = (5/2) R / M.
    Pr = μ / (ρ α) = 2/3. He, Ar, and Kr take this limit because their
    Cp is 5/2 R.

    Units. μ is Pa·s, D_self is m^2/s, ρ is kg/m^3, Cp is J/(mol·K),
    M is kg/mol, k is W/(m·K), α is m^2/s, Le_self is dimensionless.
    D_self scales as 1/P and ρ scales as P, so ρ D_self and Le_self do
    not depend on pressure.

    A carrier with no Cp segment returns Le_self = 1 and
    ``heat_transfer_lewis_unity_assumed``. D_self <= 0 and a missing
    Lennard-Jones row raise ``DepositionInputRefusal``; they are missing
    input, not a unity Lewis number.
    """

    carrier_key = _canonical_carrier_gas_key(carrier_gas)
    temperature_K = _deposition_finite_scalar('T_film_K', temperature_K)
    pressure_pa = _deposition_finite_scalar('overhead_pressure_pa', pressure_pa)
    if temperature_K <= 0.0:
        raise DepositionInputRefusal(
            'T_film_K', temperature_K, 'must be above absolute zero',
        )
    if pressure_pa <= 0.0:
        raise DepositionInputRefusal(
            'overhead_pressure_pa', pressure_pa, 'must be positive',
        )
    molar_mass_kg_mol = carrier_gas_properties(carrier_key).molar_mass_kg_mol
    if molar_mass_kg_mol <= 0.0:
        raise DepositionInputRefusal(
            'molar_mass_kg_mol',
            molar_mass_kg_mol,
            'carrier molar mass must be positive',
        )
    viscosity_pa_s = _chapman_enskog_viscosity_pa_s(carrier_key, temperature_K)
    diffusivity_m2_s = _chapman_enskog_d_ab_m2_s(
        carrier_key,
        temperature_K,
        pressure_pa,
        carrier=carrier_key,
    )
    if not math.isfinite(diffusivity_m2_s) or diffusivity_m2_s <= 0.0:
        raise DepositionInputRefusal(
            'self_diffusion_m2_s',
            diffusivity_m2_s,
            'carrier self-diffusion must be positive',
        )
    if not math.isfinite(viscosity_pa_s) or viscosity_pa_s <= 0.0:
        raise DepositionInputRefusal(
            'viscosity_pa_s',
            viscosity_pa_s,
            'carrier viscosity must be positive',
        )
    cp_j_per_mol_k = _carrier_molar_cp_j_per_mol_k(carrier_key, temperature_K)
    if cp_j_per_mol_k is None:
        return 1.0, HEAT_TRANSFER_LEWIS_UNITY_ASSUMED
    density_kg_m3 = (
        pressure_pa * molar_mass_kg_mol
        / (GAS_CONSTANT_J_MOL_K * temperature_K)
    )
    conductivity_w_m_k = (viscosity_pa_s / molar_mass_kg_mol) * (
        (15.0 / 4.0) * GAS_CONSTANT_J_MOL_K
        + (density_kg_m3 * diffusivity_m2_s / viscosity_pa_s)
        * (cp_j_per_mol_k - 2.5 * GAS_CONSTANT_J_MOL_K)
    )
    alpha_m2_s = conductivity_w_m_k * molar_mass_kg_mol / (
        density_kg_m3 * cp_j_per_mol_k
    )
    return alpha_m2_s / diffusivity_m2_s, None


def _unsupported_carrier_gas_error(carrier_gas: Any) -> ValueError:
    return ValueError(
        f'Unsupported condensation carrier_gas {carrier_gas!r}; '
        f'supported carrier gases: {SUPPORTED_CARRIER_GAS_LABELS}'
    )


def _canonical_carrier_gas_key(
    carrier_gas: Any,
    *,
    allow_unset: bool = False,
) -> str:
    if carrier_gas is None:
        return '' if allow_unset else DEFAULT_CARRIER_GAS
    text = str(carrier_gas).strip()
    if not text:
        if allow_unset:
            return ''
        raise ValueError(
            'condensation carrier_gas must be non-empty when provided'
        )
    upper = text.upper().replace(' ', '').replace('_', '').replace('-', '')
    if upper in _CARRIER_GAS_KEY_BY_ALIAS:
        return _CARRIER_GAS_KEY_BY_ALIAS[upper]
    for entry in CARRIER_GAS_CATALOG:
        for pattern in entry.alias_patterns:
            prefix, suffix = pattern.split('{percentage}', maxsplit=1)
            if upper.startswith(prefix) and upper.endswith(suffix):
                percentage_text = upper[len(prefix):len(upper) - len(suffix)]
                try:
                    percentage = float(percentage_text)
                except ValueError:
                    percentage = 0.0
                if 0.0 < percentage <= 100.0:
                    return entry.token
    raise _unsupported_carrier_gas_error(carrier_gas)


def _carrier_collision_diameter_diagnostic(carrier_gas: str) -> dict[str, Any]:
    requested_key = _canonical_carrier_gas_key(carrier_gas)
    requested = (
        DEFAULT_CARRIER_GAS
        if carrier_gas is None
        else str(carrier_gas).strip()
    )
    properties = CARRIER_GAS_PROPERTIES.get(requested_key)
    if properties is not None:
        provenance = _LENNARD_JONES_PROVENANCE.get(requested_key, {})
        return {
            'requested_carrier_gas': requested,
            'applied_carrier_gas': requested_key,
            'carrier_gas_status': provenance.get('status', 'sourced'),
            'carrier_gas_reason': '',
            'carrier_collision_diameter_m': properties.collision_diameter_m,
            'carrier_collision_diameter_source': provenance.get('source', ''),
        }
    raise _unsupported_carrier_gas_error(carrier_gas)


def carrier_gas_properties(carrier_gas: str | None) -> CarrierGasProperties:
    key = _canonical_carrier_gas_key(carrier_gas)
    try:
        return CARRIER_GAS_PROPERTIES[key]
    except KeyError:
        raise _unsupported_carrier_gas_error(carrier_gas) from None


def _carrier_collision_diameter_m(carrier_gas: str) -> float:
    return carrier_gas_properties(carrier_gas).collision_diameter_m


def _transport_parameter_notice(
    species: str,
    carrier_gas: str,
) -> dict[str, Any]:
    rows: dict[str, dict[str, str]] = {}
    for name in (str(species), str(carrier_gas)):
        provenance = _LENNARD_JONES_PROVENANCE.get(name)
        if provenance is None:
            rows[name] = {
                'status': 'missing_proxy_fallback',
                'source': 'no Lennard-Jones row; diffusion falls back status-bearing',
            }
        else:
            rows[name] = dict(provenance)
    if all(row.get('status') == 'sourced' for row in rows.values()):
        return {}
    return {
        'severity': 'warning',
        'code': 'transport_lennard_jones_proxy_rows',
        'source_class': 'transport_proxy_not_authoritative',
        'carrier_gas': str(carrier_gas),
        'rows': rows,
        'output_status': 'status_bearing',
        'message': (
            'One or more Lennard-Jones transport rows are proxy estimates; '
            'wall deposition transport diagnostics are status-bearing until '
            'species-specific data replaces them.'
        ),
    }


class KnudsenRegimeRefusal(RuntimeError):
    """Module-owned refusal for invalid Knudsen diagnostic inputs."""

    reason = KNUDSEN_REFUSAL_REASON

    def __init__(self, diagnostic: Mapping[str, Any]):
        self.diagnostic = copy.deepcopy(dict(diagnostic))
        self.reason = str(
            self.diagnostic.get('reason_refused')
            or self.diagnostic.get('reason')
            or KNUDSEN_REFUSAL_REASON
        )
        detail = str(self.diagnostic.get('detail') or '').strip()
        message = self.reason if not detail else f'{self.reason}: {detail}'
        super().__init__(message)


def _knudsen_input_refusal(
    *,
    reason: str,
    field: str,
    value: Any,
    detail: str,
) -> KnudsenRegimeRefusal:
    try:
        diagnostic_value = float(value)
    except (TypeError, ValueError):
        diagnostic_value = None
    if diagnostic_value is not None and not math.isfinite(diagnostic_value):
        diagnostic_value = None
    return KnudsenRegimeRefusal({
        'status': 'refused',
        'reason': reason,
        'reason_refused': reason,
        'field': field,
        'value': diagnostic_value,
        'detail': detail,
    })


def _require_knudsen_pipe_diameter(value: Any, field: str) -> float:
    try:
        return require_lab_pipe_diameter(value, field)
    except LabGeometryError as exc:
        raise _knudsen_input_refusal(
            reason=INVALID_PIPE_DIAMETER_REASON,
            field=field,
            value=value,
            detail=str(exc),
        ) from exc


# Condensation temperatures at ~1 mbar partial pressure (°C).
# Used to determine where each species preferentially deposits in the
# routing logic (``_species_condensation_temperature_C``).
#
# Sources (historical cheap-win audit CW3, 2026-05-27 — these had been
# uncited bare numbers, misleading anyone retuning the routing surface):
#   - Fe / SiO / Mg / Na / K / Ca / Mn / Cr default values are the
#     routing setpoints curated in ``data/setpoints.yaml §
#     condensation_temperature_sources`` (operator-tuned for the
#     pressure-vessel-internal pipe-geometry against published P_sat
#     vs T curves).
#   - Al 1180 °C and Ti 1500 °C stay here as capture-threshold
#     fallbacks only. They are not operator condenser overrides and
#     not designated stages: Al leaves as C6 metal and Ti is
#     non-volatile. Removing them from this dict would change the
#     temperature the existing stage/wall law uses if vapour appears.
#   - SiO 1050 °C is the engineering midpoint of the documented
#     900-1200 °C Stage 3 SiO zone, not a literature-derived T_cond.
#     A 2026-05-28 corpus scan (Cardiff 2007 / Matchett 2006 /
#     Tsuchiyama 1998 / Sesko 2022 / Schaefer-Fegley 2004) found no
#     paper independently pinning 1050 °C. The earlier Schick (1960) /
#     Nuth-Donn (1982) attribution in this block was a recalled
#     literature claim; it is not the source of the number. See the
#     inline comment on the SiO row and
#     ``data/setpoints.yaml § condensation_temperature_sources.SiO``.
#   - Future agents: prefer `data/setpoints.yaml` overrides when
#     adjusting these per recipe. This dict is the in-process default
#     when an individual species has no setpoints override.
CONDENSATION_TEMPS_C = {
    'Fe':  1250,
    # SiO: ENGINEERING MIDPOINT of the documented 900-1200 °C Stage 3
    # SiO zone (per ``data/setpoints.yaml § condensation_train.stages
    # [3].temp_range_C`` and ``data/vapor_pressures.yaml § SiO.
    # condensation_T_C: [900, 1200]``), NOT a literature-derived
    # T_cond. 0.5.4.1 B1 (CW3 historical-audit closure, 2026-05-28):
    # corpus scan (Cardiff 2007 / Matchett 2006 / Tsuchiyama 1998 /
    # Sesko 2022 / Schaefer-Fegley 2004) confirms NO paper independently
    # pins 1050 °C as the SiO cold-wall condensation temperature; the
    # 900-1200 °C zone is the engineering target for SiO → amorphous
    # SiO₂ disproportionation per the recipe playbook. Operators
    # retune via setpoints YAML; see worker scan at
    # ``docs-private/reviews/2026-05-28-b1-e2a-scan/codex-scan.txt``.
    'SiO': 1050,   # condenses as amorphous SiO₂ (disproportionation)
    'CrO2': 1250,  # condenses as Cr2O3 + O2 in the dedicated Cr stage
    'Mg':  580,
    'Na':  480,
    'K':   420,
    'Ca':  780,
    'Mn':  1000,
    'Cr':  1280,
    'Al':  1180,   # capture-threshold fallback; not a designated stage
    'Ti':  1500,   # capture-threshold fallback; not a designated stage
}

_CONFIG_BUNDLE = load_config_bundle(DATA_DIR)
from simulator.vapour_rail.catalog import (
    VaporPressureCompatibilityView,
    vapor_pressure_legacy_view,
)

VAPOR_PRESSURE_DATA = vapor_pressure_legacy_view(_CONFIG_BUNDLE.vapor_pressures)
MATERIALS_DATA = _CONFIG_BUNDLE.materials
_ANTOINE_COEFFICIENT_BLOCKS = ('antoine', 'pure_component_antoine')
_ANTOINE_REQUIRED_KEYS = frozenset(('A', 'B', 'C'))


@dataclass(frozen=True)
class OverheadOxygenDraw:
    """Exact O2 draw selected against one live overhead-gas balance."""

    status: str
    factor: float
    reserved_mol_by_key: Dict[str, float]
    committed_mol_by_key: Dict[str, float]
    submitted_mol_by_key: Dict[str, float]
    residual_mol: float
    flag: Dict[str, Any] | None = None
    reason: str | None = None


def draw_overhead_oxygen(
    reserved_mol_by_key: Mapping[str, float],
    live_available_mol: float,
    *,
    maximum_factor: float = 1.0,
    reconstruct: Callable[[float], Mapping[str, float]] | None = None,
    reconstruct_submitted: Callable[[float], Mapping[str, float]] | None = None,
) -> OverheadOxygenDraw:
    """Choose one common extent whose exact O2 vector fits the live balance.

    Premise: D is the reserved net O2 draw in mol for the linked consumers,
    with a same-transition O2 credit represented as a negative reconstructed
    row. All linked legs use one dimensionless extent. For live O2 A in mol,
    the starting extent is ``min(maximum_factor, A / fsum(D))``. For a
    full-rate request (maximum_factor=1), A >= D preserves f=1 exactly; a
    refresh capped by a prior factor cannot increase above that factor. As A
    approaches zero it drives the extent to zero; at A=0 a positive request
    produces a flagged zero draw. In a one-hour tick, projected mol/h values
    are numerically mol per transition. The writer is reconstructed at that
    extent;
    this checks its exact fsum and every positive debit against A. If float
    rounding leaves an overrun, scale by A/S (dimensionless, where S is the
    largest measured total or leg), step down one ULP, and reconstruct.
    Every correction strictly lowers f and never raises it; at most 64
    corrections run, so the loop terminates even if a reconstruction cannot
    fit. At A=0, any positive reconstructed leg sets f=0 directly. Each
    reconstruction walks the consumers once, so draw cost is bounded
    O(number of consumers). If 64 corrections do not fit,
    the function returns a typed refusal instead of looping or overdraw.
    Residual is A minus the reconstructed net draw.
    """

    def refused(reason: str, available: float, requested: float = 0.0):
        return OverheadOxygenDraw(
            status="refused",
            factor=0.0,
            reserved_mol_by_key={},
            committed_mol_by_key={},
            submitted_mol_by_key={},
            residual_mol=available if math.isfinite(available) else 0.0,
            reason=reason,
            flag={
                "code": "overhead_o2_draw_refused",
                "reason": reason,
                "demanded_mol": requested,
                "available_mol": available,
            },
        )

    try:
        available = float(live_available_mol)
        limit = float(maximum_factor)
        raw = {
            str(key): float(value)
            for key, value in reserved_mol_by_key.items()
        }
        requested = math.fsum(raw.values())
    except (TypeError, ValueError, OverflowError):
        return refused("invalid_overhead_o2_draw", 0.0)
    if (
        not math.isfinite(available)
        or available < 0.0
        or not math.isfinite(limit)
        or not 0.0 <= limit <= 1.0
        or not math.isfinite(requested)
        or requested < 0.0
        or any(not math.isfinite(value) for value in raw.values())
    ):
        return refused("invalid_overhead_o2_draw", available, requested)

    factor = min(limit, available / requested) if requested > 0.0 else limit
    gross_requested = math.fsum(max(0.0, value) for value in raw.values())
    has_positive_request = requested > 0.0 or gross_requested > 0.0
    for _ in range(65):
        reserved = {key: amount * factor for key, amount in raw.items()}
        try:
            reconstructed = (
                {
                    str(key): float(value)
                    for key, value in reconstruct(factor).items()
                }
                if reconstruct is not None
                else dict(reserved)
            )
            submitted = (
                {
                    str(key): float(value)
                    for key, value in reconstruct_submitted(factor).items()
                }
                if reconstruct_submitted is not None
                else dict(reconstructed)
            )
            committed = dict(reconstructed)
            reserved_total = math.fsum(reserved.values())
            committed_total = math.fsum(committed.values())
            submitted_total = math.fsum(submitted.values())
        except (TypeError, ValueError, OverflowError):
            return refused("invalid_overhead_o2_reconstruction", available, requested)
        if (
            any(not math.isfinite(value) for value in committed.values())
            or any(
                not math.isfinite(value) or value < 0.0
                for value in submitted.values()
            )
            or not all(math.isfinite(value) for value in (
                reserved_total, committed_total, submitted_total,
            ))
        ):
            return refused("invalid_overhead_o2_reconstruction", available, requested)
        positive_legs = tuple(
            value for value in committed.values() if value > 0.0
        )
        if positive_legs:
            has_positive_request = True
            gross_requested = max(gross_requested, math.fsum(positive_legs))
        if (
            reserved_total <= available
            and committed_total <= available
            and submitted_total <= available
            and all(value <= available for value in committed.values())
            and all(value <= available for value in submitted.values())
        ):
            limited = factor < limit or factor < 1.0
            flag = None
            if has_positive_request and limited:
                flag = {
                    "code": "overhead_o2_supply_limited",
                    "demanded_mol": (
                        requested if requested > 0.0 else gross_requested
                    ),
                    "available_mol": available,
                    "f": factor,
                    "residual_mol": available - committed_total,
                }
            return OverheadOxygenDraw(
                status="ok",
                factor=factor,
                reserved_mol_by_key=reserved,
                committed_mol_by_key=committed,
                submitted_mol_by_key=submitted,
                residual_mol=available - committed_total,
                flag=flag,
            )
        if factor == 0.0:
            return refused("overhead_o2_draw_cannot_fit_live_balance", available, requested)
        measured = max(
            reserved_total,
            committed_total,
            submitted_total,
            *(positive_legs or (0.0,)),
            *(submitted.values() or (0.0,)),
        )
        if measured > available and available == 0.0:
            factor = 0.0
        elif measured > available:
            corrected = factor * (available / measured)
            factor = math.nextafter(min(factor, corrected), 0.0)
        else:
            factor = math.nextafter(factor, 0.0)
    return refused("overhead_o2_draw_ulps_exceeded", available, requested)


@dataclass(frozen=True)
class CondensationRouteResult:
    """Per-hour routing plan; quantities are projections until ledger credit."""

    remaining_by_species: Dict[str, float] = field(default_factory=dict)
    retained_in_source_by_species: Dict[str, float] = field(default_factory=dict)
    condensed_by_stage_species: Dict[str, Dict[str, float]] = field(default_factory=dict)
    # Visit identity (stage_number, sub_order) -> species kg. The public
    # map above is keyed by stage_key. Stage 4 and the K trap share a
    # number, so the identity map says which surface condensed the vapor.
    capture_kg_by_stage_identity: Dict[tuple[int, int], Dict[str, float]] = field(
        default_factory=dict)
    wall_deposit_by_species: Dict[str, float] = field(default_factory=dict)
    wall_deposit_by_segment_species: Dict[str, Dict[str, float]] = field(
        default_factory=dict)
    wall_deposit_fraction_by_species: Dict[str, float] = field(
        default_factory=dict)
    wall_deposit_account_fractions_by_species: Dict[
        str, Dict[str, float]] = field(default_factory=dict)
    wall_route_species_order: tuple[str, ...] = ()
    wall_reaction_products_by_segment_species_mol: Dict[
        str, Dict[str, Dict[str, float]]
    ] = field(default_factory=dict)
    wall_reaction_substrate_debits_by_segment_species_mol: Dict[
        str, Dict[str, Dict[str, float]]
    ] = field(default_factory=dict)
    wall_reaction_diagnostics_by_segment_species: Dict[
        str, Dict[str, Dict[str, Any]]
    ] = field(default_factory=dict)
    wall_alkali_binding_diagnostic_state_by_segment: Dict[
        str, Dict[str, Any]
    ] = field(default_factory=dict)
    impurity_by_stage_species: Dict[str, Dict[str, float]] = field(default_factory=dict)
    antoine_extrapolations: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    antoine_extrapolation_warnings: tuple[str, ...] = ()
    cold_spot_warnings: tuple[str, ...] = ()
    knudsen_regime_diagnostic: Dict[str, Any] = field(default_factory=dict)
    sticking_alpha_provenance_notice: Dict[str, Any] = field(
        default_factory=dict)
    transport_parameter_notice: Dict[str, Any] = field(default_factory=dict)
    capture_budget_regularizer_notice: Dict[str, Any] = field(default_factory=dict)
    condensation_refusals_by_species: Dict[str, Dict[str, Any]] = field(
        default_factory=dict)
    carrier_authority_by_species: Dict[str, Dict[str, Any]] = field(
        default_factory=dict)
    condensation_authority_by_species: Dict[str, Dict[str, Any]] = field(
        default_factory=dict)
    stage_area_geometry_provenance_notice: Dict[str, Any] = field(
        default_factory=dict)
    stage3_reactive_alkali_by_species: Dict[str, Dict[str, Any]] = field(
        default_factory=dict)
    # Winning wall-reaction products for this parcel. Absent means the
    # static condensation map, or the vapour species itself, still applies.
    wall_reaction_booking_by_species: Dict[str, Dict[str, Any]] = field(
        default_factory=dict)
    overhead_o2_reservation: Dict[str, Any] | None = None
    overhead_o2_supply_flags_by_species: Dict[str, tuple[dict[str, Any], ...]] = field(
        default_factory=dict)
    # Stage-4 sub_order 1 only. One record per species that reached the
    # alkali freeze-out cartridge: f_eq, NTU, vapour eta, aerosol eta.
    cartridge_capture_by_species: Dict[str, Dict[str, Any]] = field(
        default_factory=dict)

    def condensed_for_species(self, species: str) -> float:
        return sum(
            stage_species.get(species, 0.0)
            for stage_species in self.condensed_by_stage_species.values()
        )

    def mark_overhead_o2_consumer_committed(
        self, species: str, *, consumer: str,
    ) -> None:
        """Record a committed tick consumer for later reservation checks."""

        reservation = self.overhead_o2_reservation
        if not isinstance(reservation, dict):
            return
        field = {
            "evaporation": "committed_evaporation_species",
            "condensation": "committed_condensation_species",
        }.get(consumer)
        if field is None:
            raise ValueError(f"unsupported overhead O2 consumer: {consumer!r}")
        committed = set(reservation.get(field) or ())
        species = str(species)
        if species in committed:
            return
        committed.add(species)
        reservation[field] = tuple(sorted(committed))
        remaining = reservation.get("remaining_net_demand_mol")
        if isinstance(remaining, (int, float)) and math.isfinite(float(remaining)):
            committed_net = self._committed_overhead_o2_draw_mol(
                reservation, species, consumer,
            )
            reservation["remaining_net_demand_mol"] = max(
                0.0, float(remaining) - committed_net,
            )

    @staticmethod
    def _committed_overhead_o2_draw_mol(
        reservation: Mapping[str, Any], species: str, consumer: str,
    ) -> float:
        """Return the reserved net O2 consumed by one committed consumer."""

        if consumer == "evaporation":
            debits = reservation.get(
                "submitted_evaporation_o2_debit_mol_by_species", {}
            )
            credits = reservation.get(
                "submitted_evaporation_o2_credit_mol_by_species", {}
            )
            debit = float(
                debits.get(species, 0.0)
                if isinstance(debits, Mapping) else 0.0
            )
            credit = float(
                credits.get(species, 0.0)
                if isinstance(credits, Mapping) else 0.0
            )
            return max(0.0, debit - credit)
        route_debits = reservation.get(
            "submitted_o2_debit_mol_by_species", {}
        )
        return float(
            route_debits.get(species, 0.0)
            if isinstance(route_debits, Mapping) else 0.0
        )

    def _submitted_condensation_o2_debits(
        self,
        carriers: Iterable[str],
        scaled_species: set[str],
        factor: float,
        *,
        consumer_debits_by_key: dict[str, float] | None = None,
    ) -> Dict[str, float]:
        """Rebuild the route writer's O2 vector at one common extent."""

        if consumer_debits_by_key is not None:
            consumer_debits_by_key.clear()
        submitted_by_carrier: dict[str, float] = {}
        for carrier in carriers:
            carrier_extent = factor if carrier in scaled_species else 1.0
            reaction = self.stage3_reactive_alkali_by_species.get(carrier, {})
            reactive_debit = float(reaction.get("oxygen_debit_mol") or 0.0) * carrier_extent
            if reactive_debit > 0.0 or float(
                reaction.get("oxygen_debit_mol") or 0.0
            ) > 0.0:
                if consumer_debits_by_key is not None:
                    consumer_debits_by_key[
                        f"stage3:{carrier}"
                    ] = reactive_debit
            booking = self.wall_reaction_booking_by_species.get(carrier)
            booking_debit = 0.0
            if isinstance(booking, Mapping):
                scaled_legs = []
                for leg_index, leg in enumerate(
                    booking.get("reaction_legs") or ()
                ):
                    if not isinstance(leg, Mapping):
                        raise ValueError(
                            "wall-reaction booking leg is not a mapping"
                        )
                    leg_debit = float(
                        leg.get("oxygen_debit_mol") or 0.0
                    ) * carrier_extent
                    if (
                        consumer_debits_by_key is not None
                        and float(leg.get("oxygen_debit_mol") or 0.0) > 0.0
                        and str(leg.get("surface") or "") in {"baffle", "wall"}
                    ):
                        consumer_debits_by_key[
                            f"wall:{carrier}:{leg_index}"
                        ] = leg_debit
                    scaled_legs.append({
                        "surface": leg.get("surface"),
                        "products_mol": {},
                        "oxygen_debit_mol": leg_debit,
                        "oxygen_credit_mol": float(
                            leg.get("oxygen_credit_mol") or 0.0
                        ) * carrier_extent,
                    })
                aggregate = _wall_reaction_booking_aggregates(scaled_legs)
                booking_debit = float(
                    aggregate["baffle_oxygen_debit_mol"]
                )
                if aggregate["wall_oxygen_debit_mol"] > 0.0:
                    booking_debit += float(
                        aggregate["wall_oxygen_debit_mol"]
                    )
            submitted = reactive_debit
            if booking_debit > 0.0:
                submitted += booking_debit
            submitted_by_carrier[carrier] = submitted
        return submitted_by_carrier

    @staticmethod
    def _overhead_o2_consumer_key(row: Mapping[str, Any]) -> str | None:
        """Map one reservation row to its exact reconstructed debit key."""

        species = str(row.get("species") or "")
        consumer = row.get("consumer")
        if consumer == "oxidative_evaporation":
            return f"evaporation:{species}"
        if consumer == "stage3_reactive_alkali":
            return f"stage3:{species}"
        leg_index = row.get("booking_leg_index")
        if leg_index is not None:
            return f"wall:{species}:{int(leg_index)}"
        return None

    def reserve_overhead_oxygen(
        self,
        available_mol: float,
        *,
        species_order: Iterable[str] = (),
        evaporation_o2_debit_mol_by_species: Mapping[str, float] | None = None,
        evaporation_o2_credit_mol_by_species: Mapping[str, float] | None = None,
        condensation_o2_credit_mol_by_species: Mapping[str, float] | None = None,
        committed_evaporation_species: Iterable[str] = (),
    ) -> Dict[str, Any]:
        """Reserve one exact overhead O2 balance across this route result."""

        return self._reserve_overhead_oxygen(
            available_mol,
            species_order=species_order,
            evaporation_o2_debit_mol_by_species=(
                evaporation_o2_debit_mol_by_species
            ),
            evaporation_o2_credit_mol_by_species=(
                evaporation_o2_credit_mol_by_species
            ),
            condensation_o2_credit_mol_by_species=(
                condensation_o2_credit_mol_by_species
            ),
            committed_evaporation_species=committed_evaporation_species,
        )

    def _reserve_overhead_oxygen(
        self,
        available_mol: float,
        *,
        species_order: Iterable[str] = (),
        evaporation_o2_debit_mol_by_species: Mapping[str, float] | None = None,
        evaporation_o2_credit_mol_by_species: Mapping[str, float] | None = None,
        condensation_o2_credit_mol_by_species: Mapping[str, float] | None = None,
        committed_evaporation_species: Iterable[str] = (),
        _evaporation_o2_debit_credit_at_extent: (
            Callable[[str, float], tuple[float, float]] | None
        ) = None,
    ) -> Dict[str, Any]:
        """Build a reservation, optionally reconstructing source O2 at f."""

        def store(reservation: Dict[str, Any]) -> Dict[str, Any]:
            if roundoff_zeroed is not None:
                reservation["o2_roundoff_flag"] = dict(roundoff_zeroed)
            object.__setattr__(self, "overhead_o2_reservation", reservation)
            return reservation

        available = float(available_mol)
        existing = self.overhead_o2_reservation
        roundoff_zeroed = None
        if math.isfinite(available) and available < 0.0 and isinstance(
            existing, Mapping,
        ):
            prior_draw_flag = existing.get("o2_supply_flag")
            prior_draw_available = (
                prior_draw_flag.get("available_mol")
                if isinstance(prior_draw_flag, Mapping)
                else None
            )
            if prior_draw_available is None:
                roundoff_flag = existing.get("o2_roundoff_flag")
                prior_draw_available = (
                    roundoff_flag.get("available_mol")
                    if isinstance(roundoff_flag, Mapping)
                    else existing.get("available_mol")
                )
            try:
                prior_draw_available = float(prior_draw_available)
            except (TypeError, ValueError, OverflowError):
                prior_draw_available = math.nan
            if math.isfinite(prior_draw_available) and prior_draw_available > 0.0:
                # The preceding fsum draw reserved n consumers summing to A;
                # sequential ledger subtraction accumulates about n*eps*A
                # error. 16*eps (eps=2.22e-16) provides margin in mol and
                # covers the captured 6.6e-17*A and 7.7e-17*A residues, while
                # a 1e-12*A overdraw remains a typed invalid balance.
                roundoff_bound_mol = 16.0 * math.ulp(1.0) * max(
                    prior_draw_available,
                    abs(available),
                )
                if -available <= roundoff_bound_mol:
                    roundoff_zeroed = {
                        "code": "overhead_o2_roundoff_zeroed",
                        "residue_mol": available,
                        "available_mol": prior_draw_available,
                        "bound_mol": roundoff_bound_mol,
                    }
                    available = 0.0
        pre_batch_available = available
        if not math.isfinite(available) or available < 0.0:
            return store({
                "status": "invalid",
                "available_mol": available,
                "reason": "invalid_overhead_o2_balance",
            })

        carriers = tuple(species_order) or tuple(
            self.wall_route_species_order or sorted(
                set(self.stage3_reactive_alkali_by_species)
                | set(self.wall_reaction_booking_by_species)
                | set(evaporation_o2_debit_mol_by_species or {})
            )
        )
        evaporation_demands = {
            str(species): float(raw_demand)
            for species, raw_demand in (
                evaporation_o2_debit_mol_by_species or {}
            ).items()
        }
        if any(
            not math.isfinite(demand) or demand < 0.0
            for demand in evaporation_demands.values()
        ):
            return store({
                "status": "invalid",
                "available_mol": available,
                "reason": "invalid_overhead_o2_demand",
            })
        evaporation_credits = {
            str(species): float(raw_credit)
            for species, raw_credit in (
                evaporation_o2_credit_mol_by_species or {}
            ).items()
        }
        condensation_credits = {
            str(species): float(raw_credit)
            for species, raw_credit in (
                condensation_o2_credit_mol_by_species or {}
            ).items()
        }
        if any(
            not math.isfinite(credit) or credit < 0.0
            for credit in (*evaporation_credits.values(),
                           *condensation_credits.values())
        ):
            return store({
                "status": "invalid",
                "available_mol": available,
                "reason": "invalid_overhead_o2_credit",
            })
        requested_committed_evaporation = {
            str(species) for species in committed_evaporation_species
        }
        committed_evaporation = set(requested_committed_evaporation)
        committed_condensation: set[str] = set()
        # Keep the common batch extent while this carrier's reserved debit
        # still fits. A stale refresh replaces it with a single-carrier plan,
        # so a later O2 consumer missing from that plan is refreshed as well.
        if isinstance(existing, Mapping):
            if existing.get("status") != "ok":
                return existing
            if roundoff_zeroed is not None:
                existing["o2_roundoff_flag"] = dict(roundoff_zeroed)
                existing["available_mol"] = available
            already_committed_evaporation = {
                str(species)
                for species in existing.get("committed_evaporation_species", ())
            }
            committed_evaporation.update(already_committed_evaporation)
            newly_committed_evaporation = (
                requested_committed_evaporation
                - already_committed_evaporation
            )
            committed_condensation.update(
                str(species)
                for species in existing.get("committed_condensation_species", ())
            )
            planned = existing.get("submitted_o2_debit_mol_by_species")
            if isinstance(planned, Mapping):
                planned_evaporation = existing.get(
                    "submitted_evaporation_o2_debit_mol_by_species", {},
                )
                existing_consumers = tuple(existing.get("consumers") or ())
                existing_evaporation_demands = existing.get(
                    "evaporation_demand_mol_by_species", {},
                )
                if not isinstance(existing_evaporation_demands, Mapping):
                    existing_evaporation_demands = {}
                refresh_transition = None
                unlisted_consumer = False
                try:
                    allocation_fits = True
                    for carrier in carriers:
                        reaction = self.stage3_reactive_alkali_by_species.get(
                            carrier, {},
                        )
                        booking = self.wall_reaction_booking_by_species.get(
                            carrier,
                        )
                        requires_reservation = (
                            float(reaction.get("oxygen_debit_mol") or 0.0) > 0.0
                        )
                        if isinstance(booking, Mapping):
                            requires_reservation = requires_reservation or any(
                                float(booking.get(key) or 0.0) > 0.0
                                for key in (
                                    "baffle_oxygen_debit_mol",
                                    "wall_oxygen_debit_mol",
                                )
                            )
                        existing_evap_demand = float(
                            existing_evaporation_demands.get(carrier, 0.0)
                            or 0.0
                        )
                        listed_evaporation = existing_evap_demand > 0.0
                        requires_evaporation = (
                            evaporation_demands.get(carrier, 0.0) > 0.0
                            or listed_evaporation
                        )
                        listed = (
                            (not requires_reservation or carrier in planned)
                            and (
                                not requires_evaporation
                                or (
                                    isinstance(planned_evaporation, Mapping)
                                    and carrier in planned_evaporation
                                )
                            )
                        )
                        current_evap_demand = evaporation_demands.get(
                            carrier, 0.0,
                        )
                        if current_evap_demand > 0.0:
                            if existing_evap_demand != current_evap_demand:
                                listed = False
                        if (
                            (requires_reservation or requires_evaporation)
                            and not listed
                        ):
                            allocation_fits = False
                            unlisted_consumer = True
                            refresh_transition = f"condense_{carrier}"
                            break
                except (TypeError, ValueError):
                    allocation_fits = False
                    if carriers:
                        refresh_transition = f"condense_{carriers[0]}"
                if unlisted_consumer:
                    # This route added a consumer after the saved vector was
                    # built. Drop that partial plan and reserve the new writer
                    # input from the live balance; the next caller refreshes
                    # any other omitted consumer. Clearing first bounds this
                    # one recursive retry to exactly one extra reservation.
                    object.__setattr__(self, "overhead_o2_reservation", None)
                    refreshed = self._reserve_overhead_oxygen(
                        available,
                        species_order=carriers,
                        evaporation_o2_debit_mol_by_species=evaporation_demands,
                        evaporation_o2_credit_mol_by_species=evaporation_credits,
                        condensation_o2_credit_mol_by_species=condensation_credits,
                        committed_evaporation_species=committed_evaporation,
                        _evaporation_o2_debit_credit_at_extent=(
                            _evaporation_o2_debit_credit_at_extent
                        ),
                    )
                    if refreshed.get("status") == "ok":
                        if roundoff_zeroed is not None:
                            refreshed["o2_roundoff_flag"] = dict(
                                roundoff_zeroed,
                            )
                        refreshed["committed_condensation_species"] = tuple(
                            sorted(committed_condensation)
                        )
                        refreshed[
                            "reservation_refreshed_unlisted_consumer"
                        ] = {
                            "code": "reservation_refreshed_unlisted_consumer",
                            "transition": refresh_transition,
                        }
                    return refreshed
                remaining_net = existing.get("remaining_net_demand_mol")
                if allocation_fits and isinstance(remaining_net, (int, float)):
                    remaining_net = float(remaining_net)
                    for species in sorted(newly_committed_evaporation):
                        remaining_net = max(
                            0.0,
                            remaining_net
                            - self._committed_overhead_o2_draw_mol(
                                existing, species, "evaporation",
                            ),
                        )
                    if remaining_net > available:
                        allocation_fits = False
                    else:
                        if remaining_net == 0.0:
                            existing["f"] = 1.0
                        # The caller supplies this species only after its
                        # EVAPORATION_TRANSITION has committed. Store that
                        # fact before the route commit so its post-commit
                        # refresh does not count the same source debit twice.
                        existing["committed_evaporation_species"] = tuple(
                            sorted(committed_evaporation)
                        )
                        existing["remaining_net_demand_mol"] = remaining_net
                if allocation_fits:
                    return existing

                if not allocation_fits:
                    remaining_rows: list[dict[str, Any]] = []
                    existing_rows: list[dict[str, Any]] = []
                    for raw_row in existing_consumers:
                        if not isinstance(raw_row, Mapping):
                            continue
                        row = dict(raw_row)
                        species = str(row.get("species") or "")
                        committed = (
                            species in committed_evaporation
                            if row.get("consumer") == "oxidative_evaporation"
                            else species in committed_condensation
                        )
                        if not committed:
                            remaining_rows.append(row)
                        existing_rows.append(row)
                    remaining_reserved = math.fsum(
                        float(row.get("reserved_mol") or 0.0)
                        for row in remaining_rows
                    )
                    remaining_route_species = tuple(dict.fromkeys(
                        str(row.get("species") or "")
                        for row in remaining_rows
                        if row.get("consumer") != "oxidative_evaporation"
                    ))
                    remaining_evaporation = {
                        species: math.fsum(
                            float(row.get("demanded_mol") or 0.0)
                            for row in remaining_rows
                            if row.get("species") == species
                            and row.get("consumer") == "oxidative_evaporation"
                        )
                        for species in dict.fromkeys(
                            str(row.get("species") or "")
                            for row in remaining_rows
                            if row.get("consumer") == "oxidative_evaporation"
                        )
                    }
                    remaining_scaled_species = {
                        str(row.get("species") or "")
                        for row in remaining_rows
                    }
                    remaining_carriers = tuple(dict.fromkeys(
                        str(row.get("species") or "")
                        for row in remaining_rows
                    ))
                    remaining_evaporation_credits = {
                        species: float(
                            (existing.get(
                                "evaporation_o2_credit_mol_by_species", {}
                            ) or {}).get(species, 0.0)
                            or 0.0
                        )
                        for species in remaining_evaporation
                    }

                    def remaining_evaporation_components(
                        species: str, extent: float,
                    ) -> tuple[float, float]:
                        if _evaporation_o2_debit_credit_at_extent is None:
                            return (
                                remaining_evaporation.get(species, 0.0)
                                * extent,
                                remaining_evaporation_credits.get(species, 0.0)
                                * extent,
                            )
                        return _evaporation_o2_debit_credit_at_extent(
                            species, extent,
                        )

                    def remaining_evaporation_net(
                        species: str, extent: float,
                    ) -> float:
                        debit, credit = remaining_evaporation_components(
                            species, extent,
                        )
                        return max(0.0, float(debit) - float(credit))

                    remaining_route_raw = self._submitted_condensation_o2_debits(
                        remaining_route_species,
                        remaining_scaled_species,
                        1.0,
                    )
                    remaining_net_by_species = {
                        species: max(
                            0.0,
                            float(remaining_route_raw.get(species, 0.0))
                            + remaining_evaporation_net(species, 1.0),
                        )
                        for species in remaining_carriers
                    }

                    remaining_components: dict[str, dict[str, float]] = {}

                    def reconstruct_remaining_rows(
                        extent: float,
                    ) -> dict[str, float]:
                        route_consumer_debits: dict[str, float] = {}
                        route_at_extent = self._submitted_condensation_o2_debits(
                            remaining_route_species,
                            remaining_scaled_species,
                            extent,
                            consumer_debits_by_key=route_consumer_debits,
                        )
                        evaporation_debits: dict[str, float] = {}
                        evaporation_credits: dict[str, float] = {}
                        reconstructed_rows = dict(route_consumer_debits)
                        submitted_by_species: dict[str, float] = {}
                        for species in remaining_carriers:
                            if species in remaining_evaporation:
                                debit, credit = (
                                    remaining_evaporation_components(
                                        species, extent,
                                    )
                                )
                                evaporation_debits[species] = float(debit)
                                evaporation_credits[species] = float(credit)
                                reconstructed_rows[f"evaporation:{species}"] = (
                                    float(debit)
                                )
                                if float(credit) > 0.0:
                                    reconstructed_rows[
                                        f"evaporation_credit:{species}"
                                    ] = -float(credit)
                            else:
                                debit = credit = 0.0
                            submitted_by_species[species] = max(
                                0.0,
                                math.fsum((
                                    float(route_at_extent.get(species, 0.0)),
                                    max(0.0, float(debit) - float(credit)),
                                )),
                            )
                        remaining_components.clear()
                        remaining_components.update({
                            "route": route_at_extent,
                            "route_consumers": route_consumer_debits,
                            "evaporation_debits": evaporation_debits,
                            "evaporation_credits": evaporation_credits,
                            "submitted": submitted_by_species,
                        })
                        return reconstructed_rows

                    def reconstruct_remaining_submitted(
                        _extent: float,
                    ) -> Mapping[str, float]:
                        return remaining_components.get("submitted", {})

                    draw = draw_overhead_oxygen(
                        remaining_net_by_species,
                        available,
                        maximum_factor=float(existing.get("f", 1.0)),
                        reconstruct=reconstruct_remaining_rows,
                        reconstruct_submitted=(
                            reconstruct_remaining_submitted
                        ),
                    )
                    if draw.status != "ok":
                        return store({
                            "status": "refused",
                            "available_mol": available,
                            "demanded_mol": remaining_reserved,
                            "reason": draw.reason,
                            "flag": dict(draw.flag or {}),
                            "o2_draw": draw,
                        })
                    for row in existing_rows:
                        species = str(row.get("species") or "")
                        committed = (
                            species in committed_evaporation
                            if row.get("consumer") == "oxidative_evaporation"
                            else species in committed_condensation
                        )
                        if not committed:
                            key = self._overhead_o2_consumer_key(row)
                            if key is None or key not in draw.committed_mol_by_key:
                                return store({
                                    "status": "refused",
                                    "available_mol": available,
                                    "reason": (
                                        "missing_overhead_o2_consumer_draw"
                                    ),
                                    "species": species,
                                })
                            if row.get("consumer") == "oxidative_evaporation":
                                row["reserved_mol"] = float(
                                    remaining_components.get(
                                        "evaporation_debits", {},
                                    ).get(species, 0.0)
                                )
                            else:
                                row["reserved_mol"] = (
                                    draw.committed_mol_by_key[key]
                                )
                    route_debits = dict(planned)
                    route_debits.update(
                        remaining_components.get("route", {})
                    )
                    evaporation_debits = dict(planned_evaporation)
                    evaporation_debits.update(
                        remaining_components.get("evaporation_debits", {})
                    )
                    evaporation_credit_debits = dict(
                        existing.get(
                            "submitted_evaporation_o2_credit_mol_by_species", {}
                        ) or {}
                    )
                    evaporation_credit_debits.update(
                        remaining_components.get("evaporation_credits", {})
                    )
                    existing["consumers"] = existing_rows
                    existing["committed_evaporation_species"] = tuple(
                        sorted(committed_evaporation)
                    )
                    if not committed_evaporation and not committed_condensation:
                        existing["available_mol"] = available
                    existing["submitted_o2_debit_mol_by_species"] = route_debits
                    existing[
                        "submitted_evaporation_o2_debit_mol_by_species"
                    ] = evaporation_debits
                    existing[
                        "submitted_evaporation_o2_credit_mol_by_species"
                    ] = evaporation_credit_debits
                    existing["f"] = draw.factor
                    existing["o2_draw_residual_mol"] = draw.residual_mol
                    existing["remaining_net_demand_mol"] = max(
                        0.0,
                        math.fsum(draw.committed_mol_by_key.values()),
                    )
                    if draw.flag is not None:
                        supply_flag = dict(existing.get("o2_supply_flag") or {})
                        supply_flag.update(draw.flag)
                        supply_flag["consumers"] = [
                            dict(row) for row in existing_rows
                        ]
                        existing["o2_supply_flag"] = supply_flag
                    if refresh_transition is not None:
                        existing["reservation_refreshed_unlisted_consumer"] = {
                            "code": "reservation_refreshed_unlisted_consumer",
                            "transition": refresh_transition,
                        }
                    return existing
            else:
                refresh_transition = (
                    f"condense_{carriers[0]}" if carriers else None
                )
        else:
            refresh_transition = None

        consumers: list[dict[str, Any]] = []
        for carrier in carriers:
            evaporation_debit = evaporation_demands.get(carrier, 0.0)
            if evaporation_debit > 0.0:
                # These rates are molecular O2: Cr2O3 + 1/2 O2 -> 2 CrO2
                # consumes 1/4 mol O2/mol CrO2; Cr2O3 + 3/2 O2 -> 2 CrO3
                # consumes 3/4 mol O2/mol CrO3. The source projection
                # converts kg vapor/h × kg O2/kg vapor ÷ M(O2) to mol O2/h;
                # the one-hour tick makes each row a mol O2 draw.
                consumers.append({
                    "consumer": "oxidative_evaporation",
                    "species": carrier,
                    "surface": "evaporation",
                    "demanded_mol": evaporation_debit,
                })
            reaction = self.stage3_reactive_alkali_by_species.get(carrier, {})
            reactive_debit = float(reaction.get("oxygen_debit_mol") or 0.0)
            if reactive_debit > 0.0:
                consumers.append({
                    "consumer": "stage3_reactive_alkali",
                    "species": carrier,
                    "surface": "baffle",
                    "demanded_mol": reactive_debit,
                })
            booking = self.wall_reaction_booking_by_species.get(carrier)
            if not isinstance(booking, Mapping):
                continue
            for leg_index, leg in enumerate(booking.get("reaction_legs") or ()):
                if not isinstance(leg, Mapping):
                    continue
                demanded = float(leg.get("oxygen_debit_mol") or 0.0)
                if demanded <= 0.0:
                    continue
                surface = str(leg.get("surface") or "")
                if surface not in {"baffle", "wall"}:
                    continue
                row = {
                    "consumer": str(
                        leg.get("reaction_id") or f"reaction_{leg_index}"
                    ),
                    "species": carrier,
                    "surface": surface,
                    "demanded_mol": demanded,
                    "booking_leg_index": leg_index,
                }
                if leg.get("account") is not None:
                    row["account"] = leg["account"]
                consumers.append(row)

        gross_demand_terms_by_species: dict[str, list[float]] = {}
        for row in consumers:
            species = str(row["species"])
            gross_demand_terms_by_species.setdefault(species, []).append(
                float(row["demanded_mol"])
            )
        gross_demanded_by_species = {
            species: math.fsum(terms)
            for species, terms in gross_demand_terms_by_species.items()
        }

        # An evaporation credit shares the scaled extent when its source draw
        # also consumes O2. A no-draw credit raises A only when that carrier
        # has no planned condensation draw: otherwise it has not been selected
        # for precommit and cannot fund its own later condensation debit.
        # Condensation credits still commit after their O2 debit and cannot
        # fund it without an atomic, per-leg commit.
        scaled_evaporation_credits = {
            species: credit
            for species, credit in evaporation_credits.items()
            if evaporation_demands.get(species, 0.0) > 0.0
        }
        unscaled_evaporation_credits = {
            species: credit
            for species, credit in evaporation_credits.items()
            if (
                evaporation_demands.get(species, 0.0) == 0.0
                and gross_demanded_by_species.get(species, 0.0) == 0.0
            )
        }
        net_demanded_by_species = {
            species: max(
                0.0,
                gross_demand
                - scaled_evaporation_credits.get(species, 0.0),
            )
            for species, gross_demand in gross_demanded_by_species.items()
        }
        unscaled_condensation_credits = {
            species: credit
            for species, credit in condensation_credits.items()
            if gross_demanded_by_species.get(species, 0.0) == 0.0
        }
        unscaled_o2_credits = dict(unscaled_evaporation_credits)
        for species, credit in unscaled_condensation_credits.items():
            unscaled_o2_credits[species] = (
                unscaled_o2_credits.get(species, 0.0) + credit
            )
        available = math.fsum((
            available,
            *unscaled_evaporation_credits.values(),
            *unscaled_condensation_credits.values(),
        ))
        if not math.isfinite(available):
            return store({
                "status": "invalid",
                "available_mol": available,
                "reason": "invalid_overhead_o2_balance",
            })
        demanded = math.fsum(net_demanded_by_species.values())
        if not math.isfinite(demanded) or demanded < 0.0:
            return store({
                "status": "invalid",
                "demanded_mol": demanded,
                "available_mol": available,
                "reason": "invalid_overhead_o2_demand",
            })

        scaled_evaporation_species = {
            species for species, demand in evaporation_demands.items()
            if demand > 0.0
        }
        scaled_condensation_species = {
            str(row["species"])
            for row in consumers
            if float(row["demanded_mol"]) > 0.0
        }
        scaled_species = (
            scaled_evaporation_species | scaled_condensation_species
        )

        def evaporation_components_at_extent(
            species: str, extent: float,
        ) -> tuple[float, float]:
            if _evaporation_o2_debit_credit_at_extent is None:
                return (
                    evaporation_demands.get(species, 0.0) * extent,
                    evaporation_credits.get(species, 0.0) * extent,
                )
            return _evaporation_o2_debit_credit_at_extent(
                species, extent,
            )

        initial_components: dict[str, dict[str, float]] = {}

        def reconstructed_net_by_species(extent: float) -> dict[str, float]:
            route_consumer_debits: dict[str, float] = {}
            route_debits = self._submitted_condensation_o2_debits(
                carriers,
                scaled_species,
                extent,
                consumer_debits_by_key=route_consumer_debits,
            )
            evaporation_debits: dict[str, float] = {}
            evaporation_credit_debits: dict[str, float] = {}
            reconstructed_rows = dict(route_consumer_debits)
            submitted_by_species: dict[str, float] = {}
            for carrier in carriers:
                if evaporation_demands.get(carrier, 0.0) > 0.0:
                    source_debit, source_credit = (
                        evaporation_components_at_extent(carrier, extent)
                    )
                    evaporation_debits[carrier] = float(source_debit)
                    evaporation_credit_debits[carrier] = float(source_credit)
                else:
                    source_debit = source_credit = 0.0
                source_net = max(
                    0.0, float(source_debit) - float(source_credit),
                )
                if carrier in evaporation_demands:
                    reconstructed_rows[f"evaporation:{carrier}"] = float(
                        source_debit
                    )
                    if float(source_credit) > 0.0:
                        reconstructed_rows[
                            f"evaporation_credit:{carrier}"
                        ] = -float(source_credit)
                submitted_by_species[carrier] = max(
                    0.0,
                    math.fsum((
                        float(route_debits.get(carrier, 0.0) or 0.0),
                        source_net,
                    )),
                )
            initial_components.clear()
            initial_components.update({
                "route": route_debits,
                "route_consumers": route_consumer_debits,
                "evaporation_debits": evaporation_debits,
                "evaporation_credits": evaporation_credit_debits,
                "submitted": submitted_by_species,
            })
            return reconstructed_rows

        def reconstructed_submitted_by_species(
            _extent: float,
        ) -> Mapping[str, float]:
            return initial_components.get("submitted", {})

        draw = draw_overhead_oxygen(
            net_demanded_by_species,
            available,
            reconstruct=reconstructed_net_by_species,
            reconstruct_submitted=reconstructed_submitted_by_species,
        )
        if draw.status != "ok":
            return store({
                "status": "refused",
                "demanded_mol": demanded,
                "available_mol": available,
                "reason": draw.reason,
                "flag": dict(draw.flag or {}),
                "o2_draw": draw,
            })
        factor = draw.factor
        planned = dict(initial_components.get("route", {}))
        planned_evaporation = dict(
            initial_components.get("evaporation_debits", {})
        )
        planned_evaporation_credits = dict(
            initial_components.get("evaporation_credits", {})
        )
        for row in consumers:
            key = self._overhead_o2_consumer_key(row)
            if row.get("consumer") == "oxidative_evaporation":
                row["reserved_mol"] = float(
                    planned_evaporation.get(
                        str(row.get("species") or ""), 0.0,
                    )
                )
            elif key is not None and key in draw.committed_mol_by_key:
                row["reserved_mol"] = draw.committed_mol_by_key[key]
            else:
                return store({
                    "status": "refused",
                    "available_mol": available,
                    "reason": "missing_overhead_o2_consumer_draw",
                    "species": str(row.get("species") or ""),
                })
        supply_flag = dict(draw.flag) if draw.flag is not None else None
        if supply_flag is not None:
            supply_flag.update({
                "net_demanded_mol_by_species": dict(
                    net_demanded_by_species
                ),
                "consumers": [dict(row) for row in consumers],
            })
        reservation = {
            "status": "ok",
            "demanded_mol": demanded,
            "available_mol": available,
            "pre_batch_available_mol": pre_batch_available,
            "f": factor,
            "o2_draw_residual_mol": draw.residual_mol,
            "remaining_net_demand_mol": max(
                0.0,
                math.fsum(draw.committed_mol_by_key.values()),
            ),
            "consumers": consumers,
            "gross_demanded_mol": math.fsum(
                gross_demanded_by_species.values()
            ),
            "net_demanded_mol_by_species": dict(
                net_demanded_by_species
            ),
            "evaporation_o2_credit_mol_by_species": dict(
                evaporation_credits
            ),
            "evaporation_demand_mol_by_species": dict(
                evaporation_demands
            ),
            "condensation_o2_credit_mol_by_species": dict(
                condensation_credits
            ),
            "unscaled_o2_credit_mol_by_species": dict(
                unscaled_o2_credits
            ),
            "scaled_species": tuple(sorted(scaled_species)),
            "scaled_evaporation_species": tuple(
                sorted(scaled_evaporation_species)
            ),
            "submitted_o2_debit_mol_by_species": planned,
            "submitted_evaporation_o2_debit_mol_by_species": (
                planned_evaporation
            ),
            "submitted_evaporation_o2_credit_mol_by_species": (
                planned_evaporation_credits
            ),
            "committed_evaporation_species": tuple(
                sorted(committed_evaporation)
            ),
            "committed_condensation_species": tuple(
                sorted(committed_condensation)
            ),
            "o2_supply_flag": supply_flag,
        }
        remaining_net = float(reservation["remaining_net_demand_mol"])
        for species in sorted(committed_evaporation):
            remaining_net = max(
                0.0,
                remaining_net
                - self._committed_overhead_o2_draw_mol(
                    reservation, species, "evaporation",
                ),
            )
        reservation["remaining_net_demand_mol"] = remaining_net
        if refresh_transition is not None:
            reservation["reservation_refreshed_unlisted_consumer"] = {
                "code": "reservation_refreshed_unlisted_consumer",
                "transition": refresh_transition,
            }
        return store(reservation)

    def silica_capture_kg(self, stage_number: int | None = None) -> float:
        """SiO2 product from the existing 2SiO -> Si + SiO2 split."""
        booking = self.wall_reaction_booking_by_species.get('SiO')
        if booking:
            # The booked SiO2 mol is the winner's product, not the static
            # 0.5 factor. MOLAR_MASS is g/mol, so mol * g/mol / 1000 is kg.
            if stage_number is None:
                sio2_mol = float(
                    booking.get('baffle_products_mol', {}).get('SiO2', 0.0)
                )
            else:
                stage_key = STAGE_KEY_BY_NUMBER.get(int(stage_number))
                sio2_mol = float(
                    (booking.get('baffle_products_mol_by_stage') or {})
                    .get(stage_key, {})
                    .get('SiO2', 0.0)
                )
            return sio2_mol * MOLAR_MASS['SiO2'] / 1000.0
        if stage_number is None:
            sio_condensed_kg = self.condensed_for_species('SiO')
        else:
            stage_key = STAGE_KEY_BY_NUMBER.get(int(stage_number))
            sio_condensed_kg = (
                self.condensed_by_stage_species.get(stage_key, {}).get('SiO', 0.0)
                if stage_key is not None else 0.0
            )
        return sio_condensed_kg * 0.5 * MOLAR_MASS['SiO2'] / MOLAR_MASS['SiO']

    def silica_fume_fraction_of_feedstock(self, feedstock_kg: float) -> float:
        """Return SiO-derived SiO2 condensate mass divided by feedstock mass."""

        if feedstock_kg <= 0.0:
            return 0.0
        return self.silica_capture_kg() / feedstock_kg


class CondensationModel:
    """
    Routes evaporated species through the condensation train.

    For each species in the evaporation flux, calculates the
    fraction that condenses in each stage based on the stage
    temperature relative to the species' condensation temperature.
    """

    def __init__(
        self,
        train: CondensationTrain,
        vapor_pressure_data: MutableMapping[str, Any] | None = None,
        wall_surface_area_m2: float | None = None,
        wall_temperature_C: float = DEFAULT_PIPE_TEMPERATURE_C,
        materials: Mapping[str, Any] | None = None,
        species_formula_registry: Mapping[str, Any] | None = None,
    ):
        self.train = train
        # Owner-boundary projection: schema-v2 → legacy view once so the
        # per-species hot path never re-digests/recompiles the full catalog
        # (content-digest identity is correct but ~3 ms/hit on production
        # payloads; 72 species × 2 loops reintroduced the ~151 ms class).
        if vapor_pressure_data is None:
            self.vapor_pressure_data = None
        else:
            raw = copy.deepcopy(vapor_pressure_data)
            owned_catalog_payload = getattr(raw, "catalog_payload", None)
            if (
                isinstance(raw, Mapping)
                and raw.get("schema_version") == 2
                and "families" in raw
            ):
                compatibility_view = VaporPressureCompatibilityView(
                    vapor_pressure_legacy_view(raw), raw
                )
                # The route cache relies on payload identity after this point.
                # Freeze the owned copy at construction so a cached compiled
                # catalog cannot outlive a silent in-place payload mutation.
                compatibility_view.catalog_payload = _freeze_catalog_value(
                    compatibility_view.catalog_payload
                )
                self.vapor_pressure_data = compatibility_view
            elif (
                isinstance(owned_catalog_payload, Mapping)
                and owned_catalog_payload.get("schema_version") == 2
                and "families" in owned_catalog_payload
            ):
                # Session callers may already provide the legacy facade; its
                # authoritative schema-v2 payload still needs the same owner
                # boundary freeze before route-local identity caching.
                raw.catalog_payload = _freeze_catalog_value(
                    owned_catalog_payload
                )
                self.vapor_pressure_data = raw
            else:
                self.vapor_pressure_data = raw
        self.materials = copy.deepcopy(
            materials if materials is not None else MATERIALS_DATA
        )
        self.species_formula_registry = species_formula_registry or {}
        self.retained_vapor_mol: dict[str, float] = {}
        self.retained_supply_projection: dict[str, Any] = {}
        self.stage3_bypass: Mapping[str, Any] = {}
        self.last_stage3_route_diagnostic: dict[str, Any] = {}
        self.hard_stage3_gate = False  # Explicit opt-in for terminal constraints.

        for label, value in (
            ('wall_surface_area_m2', wall_surface_area_m2),
            ('wall_temperature_C', wall_temperature_C),
        ):
            if value is not None and not is_declared_real_scalar(
                value,
                allow_numeric_str=True,
            ):
                raise ValueError(f'{label} must be numeric')

        # 0.5.4.1 review-cluster-C (P2 #1, evening-4commits review):
        # per-instance per-species condensation temperatures so each
        # CondensationModel can carry its own setpoints overrides
        # without cross-contaminating the module-level
        # ``CONDENSATION_TEMPS_C`` dict. Multi-tenant servers
        # (``web/events.py`` per-SID, ``runner.py`` per-run
        # setpoints_path) need this isolation. Initialised from the
        # module-level fallback; ``apply_setpoints_overrides`` later
        # merges YAML values into this instance dict only — the
        # module dict is no longer the canonical production-path
        # source-of-truth (it remains the fallback for callers
        # that don't pass an instance).
        self.condensation_temperatures_C: dict[str, float] = dict(
            CONDENSATION_TEMPS_C
        )
        self.wall_surface_area_m2 = (
            float(wall_surface_area_m2)
            if wall_surface_area_m2 is not None
            else _default_pipe_surface_area_m2()
        )
        self.wall_temperature_C = float(wall_temperature_C)
        self.overhead_pressure_mbar = 0.0
        self.species_partial_pressures_mbar: dict[str, float] = {}
        self._species_partial_pressures_configured = False
        self.wall_species_partial_pressures_pa: dict[str, float] = {}
        self.wall_species_partial_pressures_pa_by_segment: dict[
            str, dict[str, float]
        ] = {}
        self.pipe_diameter_m = DEFAULT_PIPE_DIAMETER_M
        self.stage_area_m2_by_stage: dict[str, float] = {}
        self.stage_hydraulic_diameter_m_by_stage: dict[str, float] = {}
        self.stage_area_geometry_provenance_notice: dict[str, Any] = {}
        self.alkali_cartridge_geometry: dict[str, Any] = {}
        self.gas_temperature_C = float(wall_temperature_C)
        self.carrier_gas = DEFAULT_CARRIER_GAS
        # Induction-stirring intensity — recipe-controlled per
        # ``setpoints.yaml § induction_stirring``. Constructor default
        # is ``1.0`` (no-stir laminar baseline, ``Sh = 3.66``), NOT the
        # ``MeltState.stir_factor = 6.0`` default. The two are
        # intentionally different: ``MeltState`` is the operator-facing
        # field carrying the C2A recipe value, ``CondensationModel`` is
        # a transport object whose flux helpers reduce to honest
        # no-stir physics until ``configure_operating_conditions(
        # stir_factor=...)`` pushes the recipe value through. Direct-
        # construction callers (typically unit tests) MUST call
        # ``configure_operating_conditions`` before ``route()`` for the
        # series-resistance branch to engage; otherwise ``regime_factor
        # = 1.0`` (free-molecular default) collapses the form back to
        # pure HKL. gstack /review subagent flagged this Phase B P3 as
        # a footgun for future direct-construction tests; documenting
        # rather than coupling here avoids importing state.py for what
        # is properly an operator-boundary concern.
        self.stir_factor = 1.0
        # 0.5.3 Phase B (2-axis stirring): the radial axis is the
        # canonical Sh driver. Constructor default ``None`` is the
        # explicit "not configured" sentinel — the deposition helper
        # (``_stirring_enhanced_sherwood``) falls back to the legacy
        # ``stir_factor`` when ``radial_stir_factor is None``, which
        # preserves pre-Phase-B Sh-enhancement semantics for legacy
        # callers that only pass ``stir_factor`` to
        # ``configure_operating_conditions``.
        #
        # Phase B chunk-review P1 (codex 2026-05-28): the previous
        # default of ``1.0`` made the radial axis ALWAYS take precedence
        # in the deposition call (per helper precedence: explicit
        # radial wins over stir_factor) so a legacy
        # ``configure_operating_conditions(stir_factor=6)`` call left
        # Sh stuck at the laminar 3.66 baseline — silently broke the
        # documented 0.5.2 backward-compat. The ``None`` sentinel lets
        # the helper's fallback fire.
        self.radial_stir_factor: float | None = None
        self.knudsen_number = math.inf
        self.regime_factor = 1.0
        self.knudsen_regime = KnudsenRegime.FREE_MOLECULAR
        self._knudsen_policy_configured = False
        self._viscous_flow_required = True
        self.lab_geometry: LabGeometry | None = None
        self.stage3_bypass = dict(_CONFIG_BUNDLE.setpoints[
            'condensation_train']['stage3_bypass'])
        self.pipe_segments = self._build_default_pipe_segments(
            float(wall_temperature_C))
        self.cold_spot_margin_C = COLD_SPOT_MARGIN_C
        self.last_cold_spot_diagnostic: dict[str, Any] = {
            'has_cold_spot': False,
            'warnings': [],
            'findings': [],
            'has_upstream_hot_wall_violation': False,
            'upstream_hot_wall_warnings': [],
            'upstream_hot_wall_findings': [],
            'upstream_hot_wall_judgements': [],
            'upstream_hot_wall_extrapolations': [],
            'upstream_hot_wall_min_C': None,
            'upstream_hot_wall_refused': False,
            'upstream_hot_wall_refusals': [],
        }
        self.last_knudsen_regime_diagnostic: dict[str, Any] = {}
        self.last_knudsen_pressure_adjustment: dict[str, Any] = {}
        self.last_sticking_alpha_provenance_notice: dict[str, Any] = {}
        self.wall_temperature_input_refusals: dict[str, str] = {}
        self.last_transport_parameter_notice: dict[str, Any] = {}
        self.last_capture_budget_regularizer_notice: dict[str, Any] = {}
        # VR-11 / B2: consumer-facing condensation refusal channel.
        self.last_condensation_refusals_by_species: dict[str, dict[str, Any]] = {}
        self.last_condensation_authority_by_species: dict[str, dict[str, Any]] = {}
        # Fog is a flag on the molecular eta. It is not a condensation refusal
        # and it is not copied onto operating_history or the route result.
        self.last_vapour_fog_notice: list[dict[str, Any]] = []
        self.vapour_fog_history: list[dict[str, Any]] = []
        self._pending_vapour_fog_notice: list[dict[str, Any]] | None = None
        # One row per visited stage of the last route, plus the run history.
        # Ducts are not rows: a hot pipe does not change this temperature.
        self.last_stage_bulk_gas: list[dict[str, Any]] = []
        self.stage_bulk_gas_history: list[dict[str, Any]] = []
        self.last_wall_deposition_rate_shadow_candidate: dict[
            str, dict[str, Any]
        ] = {}
        self.wall_alkali_binding_diagnostic_state_by_account: dict[
            str, dict[str, Any]
        ] = {}
        self.cold_spot_history: list[dict[str, Any]] = []
        self.operating_history: list[dict[str, Any]] = []

        # Default residence time per stage (seconds)
        # In a real design, this comes from equipment sizing
        self.residence_time_s = {
            0: 0.5,    # Hot duct — fast transit
            1: 5.0,    # Fe condenser — baffles slow the flow
            2: 240.0,  # Cr oxide harvester — dedicated hot cartridge
            3: 4.0,    # SiO zone — removable baffles
            4: 3.0,    # Cyclone — vortex residence
            5: 2.0,    # Dust filter
            6: 0.2,    # Turbine — very fast
            7: 0.0,    # Accumulator — no condensation
        }

    @property
    def wall_deposit_accounts(self) -> tuple[str, ...]:
        return tuple(segment.wall_deposit_account for segment in self.active_pipe_segments)

    def reset_run_sticking_authority(self) -> None:
        """Reset route-accumulated sticking authority at a run boundary."""

        self.last_sticking_alpha_provenance_notice = {}
        self.last_condensation_refusals_by_species = {}
        self.last_stage3_route_diagnostic = {}
        self.last_condensation_authority_by_species = {}
        self.last_vapour_fog_notice = []
        self.vapour_fog_history = []
        self._pending_vapour_fog_notice = None
        self.last_stage_bulk_gas = []
        self.stage_bulk_gas_history = []

    def configure_operating_conditions(
        self,
        *,
        wall_temperature_C: float | None = None,
        overhead_pressure_mbar: float | None = None,
        species_partial_pressures_mbar: Mapping[str, float] | None = None,
        pipe_diameter_m: float | None = None,
        gas_temperature_C: float | None = None,
        stage_area_m2_by_stage: Mapping[str, float] | None = None,
        stage_hydraulic_diameter_m_by_stage: Mapping[str, float] | None = None,
        stage_area_geometry_provenance_notice: Mapping[str, Any] | None = None,
        pipe_segment_temperatures_C: Mapping[str, float] | None = None,
        stir_factor: float | None = None,
        radial_stir_factor: float | None = None,
        carrier_gas: str | None = None,
        campaign_name: str | None = None,
        campaign_hour: float | None = None,
    ) -> None:
        """Update tick-local wall and Knudsen conditions for cached models.

        ``stir_factor`` (when provided): legacy 0.5.2 single-axis input.
        Kept for backward-compat with direct callers and pre-Phase-B
        test fixtures. Pre-0.5.3 this WAS the Sh driver; post-0.5.3 it
        is preserved as an audit-history record (``operating_history``
        snapshots it alongside ``radial_stir_factor``).

        ``radial_stir_factor`` (when provided, 0.5.3 Phase B): canonical
        2-axis input. Drives the series-resistance flux's heuristic
        Sherwood multiplier; the route does not resolve a gas-side vortex
        or establish an EM-field-to-mass-transfer mechanism. Defaults to
        ``1.0`` (no-stir laminar baseline, ``Sh = 3.66``) when unset; recipes wire
        ``melt.stir_state.radial`` through
        ``core._configure_condensation_operating_conditions``. The
        AXIAL axis lives on ``melt.stir_state.axial`` and is
        diagnostic-only in ``engines/builtin/evaporation_flux.py``; its
        live numerical effect is metal cross-pool relaxation. It is not
        consumed here.

        ``stage_hydraulic_diameter_m_by_stage`` is the capture-law
        gas-side length. It is stored beside the stage areas and is
        not written onto duct ``inner_diameter_m``. Stages absent from
        the map keep ``pipe_diameter_m`` (the throat).
        """

        # Validate the complete candidate first. A late invalid pressure,
        # campaign, area, or segment must not leave earlier fields mutated.
        for label, raw_temperature in (
            ('wall_temperature_C', wall_temperature_C),
            ('gas_temperature_C', gas_temperature_C),
        ):
            if raw_temperature is None:
                continue
            if not is_declared_real_scalar(
                raw_temperature,
                allow_numeric_str=True,
            ):
                raise ValueError(f'{label} must be numeric')
            value = float(raw_temperature)
            if not math.isfinite(value) or value <= -CELSIUS_TO_KELVIN_OFFSET:
                raise ValueError(
                    f'{label} must be finite and above absolute zero'
                )
        if pipe_diameter_m is not None:
            require_lab_pipe_diameter(pipe_diameter_m, 'pipe_diameter_m')
        if stage_area_m2_by_stage is not None:
            for stage, raw_area in stage_area_m2_by_stage.items():
                if isinstance(raw_area, bool):
                    raise ValueError(f'stage area {stage!r} must be finite and non-negative')
                area = float(raw_area)
                if not math.isfinite(area) or area < 0.0:
                    raise ValueError(f'stage area {stage!r} must be finite and non-negative')
        if stage_hydraulic_diameter_m_by_stage is not None:
            for stage, raw_diameter in stage_hydraulic_diameter_m_by_stage.items():
                if isinstance(raw_diameter, bool):
                    raise ValueError(
                        f'stage hydraulic diameter {stage!r} must be finite and positive'
                    )
                try:
                    diameter = float(raw_diameter)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f'stage hydraulic diameter {stage!r} must be finite and positive'
                    ) from exc
                if not math.isfinite(diameter) or diameter <= 0.0:
                    raise ValueError(
                        f'stage hydraulic diameter {stage!r} must be finite and positive'
                    )
        if overhead_pressure_mbar is not None:
            if not is_declared_real_scalar(
                overhead_pressure_mbar,
                allow_numeric_str=True,
            ):
                raise ValueError('overhead_pressure_mbar must be numeric')
            pressure = float(overhead_pressure_mbar)
            if not math.isfinite(pressure) or pressure < 0.0:
                raise ValueError(
                    'overhead_pressure_mbar must be finite and non-negative'
                )
            _campaign_requires_viscous_flow(campaign_name)
        candidate_total_pressure_mbar = (
            float(overhead_pressure_mbar)
            if overhead_pressure_mbar is not None
            else self.overhead_pressure_mbar
        )
        if species_partial_pressures_mbar is not None:
            _flowing_species_partial_pressures_pa(
                {},
                candidate_total_pressure_mbar * 100.0,
                reported_partial_pressures_mbar=species_partial_pressures_mbar,
            )
        if carrier_gas is not None:
            _canonical_carrier_gas_key(carrier_gas)
        if campaign_hour is not None:
            if isinstance(campaign_hour, bool):
                raise ValueError('campaign_hour must be finite and non-negative')
            try:
                hour = float(campaign_hour)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    'campaign_hour must be finite and non-negative'
                ) from exc
            if not math.isfinite(hour) or hour < 0.0:
                raise ValueError('campaign_hour must be finite and non-negative')
        if pipe_segment_temperatures_C is not None:
            for segment in self.pipe_segments:
                raw_temperature = pipe_segment_temperatures_C.get(
                    segment.name, self.wall_temperature_C
                )
                if not is_declared_real_scalar(
                    raw_temperature,
                    allow_numeric_str=True,
                ):
                    raise ValueError(
                        f'{segment.name} wall temperature must be numeric'
                    )
                raw_temperature = float(raw_temperature)
                if (
                    not math.isfinite(raw_temperature)
                    or raw_temperature <= -CELSIUS_TO_KELVIN_OFFSET
                ):
                    raise ValueError(
                        f'{segment.name} wall temperature must be finite '
                        'and above absolute zero'
                    )

        if wall_temperature_C is not None:
            wall_temperature = float(wall_temperature_C)
            if not math.isfinite(wall_temperature) or wall_temperature <= -CELSIUS_TO_KELVIN_OFFSET:
                raise ValueError('wall_temperature_C must be finite and above absolute zero')
            self.wall_temperature_C = wall_temperature
        if pipe_diameter_m is not None:
            self.pipe_diameter_m = require_lab_pipe_diameter(
                pipe_diameter_m, 'pipe_diameter_m')
            self.pipe_segments = [
                replace(segment, inner_diameter_m=self.pipe_diameter_m)
                for segment in self.pipe_segments
            ]
        if gas_temperature_C is not None:
            gas_temperature = float(gas_temperature_C)
            if not math.isfinite(gas_temperature) or gas_temperature <= -CELSIUS_TO_KELVIN_OFFSET:
                raise ValueError('gas_temperature_C must be finite and above absolute zero')
            self.gas_temperature_C = gas_temperature
        elif wall_temperature_C is not None:
            self.gas_temperature_C = float(wall_temperature_C)
        if stage_area_m2_by_stage is not None:
            self.stage_area_m2_by_stage = {
                str(stage): float(area_m2)
                for stage, area_m2 in stage_area_m2_by_stage.items()
            }
            self._apply_stage_area_m2_to_pipe_segments()
        if stage_hydraulic_diameter_m_by_stage is not None:
            self.stage_hydraulic_diameter_m_by_stage = {
                str(stage): float(diameter_m)
                for stage, diameter_m in stage_hydraulic_diameter_m_by_stage.items()
            }
        if stage_area_geometry_provenance_notice is not None:
            self.stage_area_geometry_provenance_notice = dict(
                stage_area_geometry_provenance_notice)
        if carrier_gas is not None:
            self.carrier_gas = _canonical_carrier_gas_key(carrier_gas)
        # Track requested vs applied stir for the operating-history audit.
        # Codex + gstack reviewers (Phase B P3): the canonical clamp at
        # ``clamp_stir_factor`` is silent — a downstream auditor reading
        # the history can't otherwise tell "operator chose 10.0" from
        # "operator chose 100, got clamped". Record both.
        _stir_factor_requested: float | None = None
        _stir_factor_clamped: bool = False
        if stir_factor is not None:
            # Capture the as-requested numeric value if it's coercible.
            # Non-finite (NaN/+/-inf), bool, and non-numeric inputs all
            # land at ``_stir_factor_requested = None`` so the snapshot
            # explicitly says "no numeric request" rather than lying
            # about it.
            if not isinstance(stir_factor, bool):
                try:
                    _coerced = float(stir_factor)
                except (TypeError, ValueError):
                    _coerced = None
                if _coerced is not None and math.isfinite(_coerced):
                    _stir_factor_requested = _coerced
            # Canonical clamp from ``simulator/state.py``. The operator
            # override paths in ``simulator/campaigns.py`` and
            # ``simulator/session.py`` use the SAME helper, so the value
            # carried on ``melt.stir_factor`` and the value reflected
            # here are consistent.
            self.stir_factor = clamp_stir_factor(stir_factor)
            # ``_stir_factor_clamped`` MUST be True whenever
            # ``clamp_stir_factor`` modified the input — including
            # non-finite/bool/non-numeric cases where the sanitisation
            # IS the clamp event. Pre-0.5.2 code-review max-effort
            # caught the earlier short-circuit that hid these from
            # auditors.
            if _stir_factor_requested is None:
                # Non-finite / bool / non-numeric / None all hit the
                # defensive 0.0 path; report as clamped.
                _stir_factor_clamped = True
            else:
                _stir_factor_clamped = not math.isclose(
                    _stir_factor_requested,
                    self.stir_factor,
                    rel_tol=1e-12,
                    abs_tol=0.0,
                )
        # 0.5.3 Phase B: radial axis capture + clamp + audit. Mirrors
        # the stir_factor block above, since the same defensive
        # contract applies (operator boundary clamp, non-finite/bool
        # fail-closed, requested-vs-applied audit trail). Kept as a
        # parallel block (not refactored into a shared helper) because
        # the operating_history snapshot keys are different
        # (radial_stir_factor / radial_stir_factor_clamped /
        # radial_stir_factor_requested) and inlining keeps the audit
        # surface explicit for a downstream auditor scanning the file.
        _radial_stir_factor_requested: float | None = None
        _radial_stir_factor_clamped: bool = False
        if radial_stir_factor is not None:
            if not isinstance(radial_stir_factor, bool):
                try:
                    _coerced = float(radial_stir_factor)
                except (TypeError, ValueError):
                    _coerced = None
                if _coerced is not None and math.isfinite(_coerced):
                    _radial_stir_factor_requested = _coerced
            self.radial_stir_factor = clamp_stir_factor(radial_stir_factor)
            if _radial_stir_factor_requested is None:
                _radial_stir_factor_clamped = True
            else:
                _radial_stir_factor_clamped = not math.isclose(
                    _radial_stir_factor_requested,
                    self.radial_stir_factor,
                    rel_tol=1e-12,
                    abs_tol=0.0,
                )
        if overhead_pressure_mbar is not None:
            pressure_mbar = float(overhead_pressure_mbar)
            if not math.isfinite(pressure_mbar) or pressure_mbar < 0.0:
                raise ValueError('overhead_pressure_mbar must be finite and non-negative')
            self.overhead_pressure_mbar = pressure_mbar
            self._knudsen_policy_configured = True
            self._viscous_flow_required = _campaign_requires_viscous_flow(
                campaign_name)
        if species_partial_pressures_mbar is not None:
            self.species_partial_pressures_mbar = {
                str(species): float(partial_pressure)
                for species, partial_pressure in species_partial_pressures_mbar.items()
            }
            self._species_partial_pressures_configured = True
        pressure_pa = self.overhead_pressure_mbar * 100.0
        gas_temperature_K = max(
            self.gas_temperature_C + CELSIUS_TO_KELVIN_OFFSET,
            1.0,
        )
        self.knudsen_number = _knudsen_number(
            pressure_pa,
            gas_temperature_K,
            self.pipe_diameter_m,
            carrier_gas=self.carrier_gas,
        )
        self.regime_factor = _knudsen_regime_factor(self.knudsen_number)
        self.knudsen_regime = classify_knudsen_regime(self.knudsen_number)
        if pipe_segment_temperatures_C is not None:
            self._apply_pipe_segment_temperatures(pipe_segment_temperatures_C)
        elif wall_temperature_C is not None:
            self._apply_pipe_segment_temperatures({
                segment.name: float(wall_temperature_C)
                for segment in self.pipe_segments
            })
        self.last_knudsen_regime_diagnostic = copy.deepcopy(
            self._current_knudsen_diagnostic()
        )
        # gstack reviewer Phase B P2: previously this snapshot was gated
        # ONLY on ``overhead_pressure_mbar is not None``, so a caller that
        # tweaked wall temperatures or stir_factor without supplying a
        # pressure (e.g. ``runner._apply_sio_wall_sweep_controls``) left
        # zero audit trail. Broadened to fire when any operating-condition
        # input changed this call. Mass-balance closure stays honest by
        # the same path.
        _snapshot_inputs_changed = any(
            x is not None
            for x in (
                overhead_pressure_mbar,
                species_partial_pressures_mbar,
                stir_factor,
                radial_stir_factor,
                wall_temperature_C,
                pipe_diameter_m,
                gas_temperature_C,
                stage_area_m2_by_stage,
                stage_hydraulic_diameter_m_by_stage,
                stage_area_geometry_provenance_notice,
                pipe_segment_temperatures_C,
                carrier_gas,
            )
        )
        if _snapshot_inputs_changed:
            snapshot: dict[str, Any] = {
                "campaign": str(campaign_name or ""),
                "campaign_hour": (
                    0.0 if campaign_hour is None
                    else float(campaign_hour)
                ),
                "wall_temperature_C": float(self.wall_temperature_C),
                "pipe_segment_temperatures_C": {
                    segment.name: float(segment.wall_temperature_C)
                    for segment in self.active_pipe_segments
                },
                "stage_area_m2_by_stage": dict(self.stage_area_m2_by_stage),
                "stage_hydraulic_diameter_m_by_stage": dict(
                    self.stage_hydraulic_diameter_m_by_stage
                ),
                "stage_area_geometry_provenance_notice": dict(
                    self.stage_area_geometry_provenance_notice),
                "overhead_pressure_mbar": float(self.overhead_pressure_mbar),
                "species_partial_pressures_mbar": dict(
                    self.species_partial_pressures_mbar
                ),
                "stir_factor": float(self.stir_factor),
                "stir_factor_clamped": bool(_stir_factor_clamped),
                # 0.5.3 Phase B: radial axis carried in the snapshot
                # alongside the legacy ``stir_factor`` field so a
                # downstream auditor can read both axes' applied values.
                # ``radial_stir_factor_requested`` is added below ONLY
                # when the caller explicitly supplied it, mirroring the
                # ``stir_factor_requested`` convention. The applied
                # ``radial_stir_factor`` is ``None`` (not 0.0) when the
                # caller never configured radial — distinguishes "no-
                # configure, falls back to legacy stir_factor for Sh"
                # from "explicit radial=0 halt signal" in the audit
                # trail. Phase B chunk-review P1 fix (codex 2026-05-28).
                "radial_stir_factor": (
                    float(self.radial_stir_factor)
                    if self.radial_stir_factor is not None
                    else None
                ),
                "radial_stir_factor_clamped": bool(
                    _radial_stir_factor_clamped),
                "knudsen_number": float(self.knudsen_number),
                "knudsen_regime": self.knudsen_regime.value,
                "regime_factor": float(self.regime_factor),
                "carrier_gas": self.carrier_gas,
                "knudsen_warnings": tuple(
                    self.last_knudsen_regime_diagnostic.get(
                        "warnings", ())),
                "knudsen_regime_diagnostic": copy.deepcopy(
                    self.last_knudsen_regime_diagnostic),
            }
            # Record the as-requested stir_factor only when it was passed
            # this call; otherwise the field is intentionally omitted so
            # downstream auditors can distinguish "no override this tick"
            # from "override that survived the clamp" from "override that
            # got clamped down".
            if _stir_factor_requested is not None:
                snapshot["stir_factor_requested"] = (
                    float(_stir_factor_requested)
                    if math.isfinite(_stir_factor_requested)
                    else None
                )
            # 0.5.3 Phase B: mirror the requested-record convention on
            # the radial axis. Omission semantics: no record → operator
            # did not touch the radial axis this tick (which is the
            # majority case for pre-Phase-B campaign overrides that
            # only carry the legacy scalar ``stir_factor``).
            if _radial_stir_factor_requested is not None:
                snapshot["radial_stir_factor_requested"] = (
                    float(_radial_stir_factor_requested)
                    if math.isfinite(_radial_stir_factor_requested)
                    else None
                )
            self.operating_history.append(snapshot)

    def apply_setpoints_overrides(
        self, setpoints: Mapping[str, Any] | None,
    ) -> None:
        """0.5.4.1 review-cluster-C (P2 #1): instance-isolated
        version of the module-level ``apply_setpoints_condensation_
        temperature_overrides``. Reads per-species condensation
        temperatures from
        ``setpoints['condensation_train']['condensation_temperatures_C']``
        and merges into ``self.condensation_temperatures_C`` —
        WITHOUT touching the process-global
        ``CONDENSATION_TEMPS_C`` fallback dict.

        This is the canonical production seam: each
        ``CondensationModel`` instance carries its own setpoints
        overrides, so multi-tenant servers (``web/events.py`` per-
        SID, ``runner.py`` per-run setpoints_path) can build sims
        with different setpoints in the same Python interpreter
        without cross-contamination.

        Same parse contract as the legacy module-level helper:
        non-finite / non-coercible entries skipped; idempotent;
        partial overrides keep other species at the fallback.
        """
        train_config = (setpoints or {}).get('condensation_train', {})
        if 'stage3_bypass' in train_config:
            self.stage3_bypass = dict(train_config['stage3_bypass'])

        if not setpoints:
            return
        self.alkali_cartridge_geometry = _alkali_cartridge_geometry_from_setpoints(
            setpoints,
        )
        block = (
            (setpoints.get('condensation_train', {}) or {})
            .get('condensation_temperatures_C', {}) or {}
        )
        if not isinstance(block, Mapping):
            return
        # b-195. This loop used to accept ANY key in the YAML and silently
        # `continue` past any value it could not parse. Two holes in six lines.
        #
        # The unknown-key hole: an operator typo like 'Sio' or a species the
        # rail does not model became a live entry that nothing ever reported.
        # The consumer is cold_spot_diagnostic (called below), the mandate
        # section 4 hot-wall check deciding whether a species condenses BEFORE
        # reaching its designated stage - so a bogus entry can fabricate or
        # suppress a cold-spot warning, which is the coating failure mode.
        #
        # The silent-skip hole: a malformed temperature vanished instead of
        # refusing, leaving the operator believing a setpoint was applied when
        # it was not. Both are fail-closed CATEGORY 1 - missing or unusable
        # input refuses; it does not get quietly dropped.
        #
        # NOTE the correction to b-195 as filed: this does NOT reach
        # condensation ADMISSION. _condensation_admission_refusal gates on
        # _assert_condensation_applicable and _species_has_compiled_or_legacy_
        # pressure, i.e. the vapour-pressure catalogue, which setpoints cannot
        # write. The blast radius is the coating diagnostic, not the b-189 seam.
        #
        # MEASURED GOLDEN-NEUTRAL: data/setpoints.yaml ships 9 entries under
        # condensation_train.condensation_temperatures_C and all 9 are known
        # species with parseable values, so nothing in the shipped config
        # trips either branch. Al and Ti are absent on purpose.
        known_species = set(self.condensation_temperatures_C)
        for species, value in block.items():
            name = str(species)
            if name not in known_species:
                raise ValueError(
                    f"setpoints condensation_temperatures_C names {name!r}, "
                    "which the condensation train does not model. Known "
                    f"species: {sorted(known_species)}. Refusing rather than "
                    "accepting the key, because an unmodelled entry silently "
                    "feeds the cold-spot diagnostic and nothing reports it."
                )
            try:
                T_C = float(value)
            except (TypeError, ValueError):
                raise ValueError(
                    f"setpoints condensation temperature for {name!r} is not "
                    f"numeric ({value!r}); refusing rather than skipping, so a "
                    "mistyped setpoint cannot look like an applied one."
                ) from None
            if not math.isfinite(T_C):
                raise ValueError(
                    f"setpoints condensation temperature for {name!r} is not "
                    f"finite ({value!r}); refusing rather than skipping."
                )
            self.condensation_temperatures_C[name] = T_C

    @property
    def active_pipe_segments(self) -> list[PipeSegment]:
        if self.train.collection_route['stage3_route'] == 'through':
            return list(self.pipe_segments)
        if self.lab_geometry is not None:
            # Explicit laboratory geometry has its own declared surfaces.
            return list(self.pipe_segments)
        cfg = self.stage3_bypass
        try:
            liner = cfg['liner_material']
            # Partial material overrides inherit the shipped liner declarations;
            # species sticking overrides still resolve through _wall_alpha_record.
            material = self.materials.get(
                'liner_materials', MATERIALS_DATA['liner_materials'])[liner]
            if liner == 'fused_silica_baffles' or not material:
                raise ValueError('bypass must have a non-silica liner')
            length = _deposition_finite_scalar('bypass.length_m', cfg['length_m'])
            diameter = _deposition_finite_scalar('bypass.inner_diameter_m', cfg['inner_diameter_m'])
            temperature = _deposition_finite_scalar('bypass.wall_temperature_C', cfg['wall_temperature_C'])
            if not all(math.isfinite(v) and v > 0 for v in (length, diameter)):
                raise ValueError('bypass dimensions must be finite and positive')
            if not math.isfinite(temperature) or temperature <= -CELSIUS_TO_KELVIN_OFFSET:
                raise ValueError('bypass temperature must exceed absolute zero')
        except (KeyError, TypeError, ValueError) as exc:
            raise DepositionInputRefusal('stage3_bypass', cfg, str(exc)) from exc
        # Both cartridge ends are isolated. No silica segment remains in
        # parallel; this declared refractory duct participates in wall physics.
        bypass = PipeSegment(
            name=STAGE3_BYPASS_SEGMENT_NAME,
            upstream_stage='stage_2', downstream_stage='stage_4',
            wall_temperature_C=temperature, length_m=length,
            inner_diameter_m=diameter, liner_material=liner)
        return [bypass if segment.downstream_stage == 'stage_3' else segment
                for segment in self.pipe_segments
                if segment.upstream_stage != 'stage_3']

    def _admit_stage3_route(self, evap_flux: EvaporationFlux, melt: MeltState):
        from simulator.condensation_routing import STAGE3_PURITY_FIELDS, validate_stage3_purity
        route = dict(self.train.collection_route)
        diagnostic: dict[str, Any] = {
            **route, 'findings': [],
            'retained_supply_projection': copy.deepcopy(self.retained_supply_projection)}
        self.last_stage3_route_diagnostic = diagnostic
        if route['stage3_route'] == 'divert':
            result = self._route(evap_flux, melt)
            self._commit_vapour_fog_notice()
            return result
        if route['stage3_route'] != 'through':
            raise DepositionInputRefusal('stage3_route', route, 'unknown route')
        purities = {field: validate_stage3_purity(route.get(field,
            _CONFIG_BUNDLE.setpoints['condensation_train'][field]), field)
            for field in STAGE3_PURITY_FIELDS}
        # Conservative interim: until chunk 4 owns cumulative product purity
        # and committed receipts, each parcel must meet p_product by itself.
        # Chunk 4 then activates p_inst as the separate burst ceiling.
        purity = purities['stage3_product_purity']
        # Conservative reactive-sink interlock: 4Na(g)+O2 -> 2Na2O(silicate),
        # Q<K when pO2 > a_Na2O^2/(K*p_Na^4), ON at realistic pO2 (same
        # standard pressure as K). Credit only live Stage-3 SiO2 capture S.
        # Purity P=S/(S+A) >= p gives A <= S*(1-p)/p. S and A are kg/h,
        # on a SiO2 vs Na2O+K2O equivalent mass basis, not atomic alkali mass.
        # Each two Na/K atoms supply one oxide formula unit. Retained mol are
        # conservatively charged over this model's one-hour parcel interval.
        # p -> 1 gives strict zero; S=0 gives zero allowance. Incoming alkali
        # is an upper bound, without credit for uncommitted upstream removal.
        carriers = {}
        unknown = []
        oxide_rate = 0.0
        for source, supplies in (('fresh_kg_hr', evap_flux.species_kg_hr),
                                 ('retained_mol', self.retained_vapor_mol)):
            for species, raw in supplies.items():
                try:
                    formula = resolve_species_formula(species, self.species_formula_registry)
                    atoms = formula.elements.get('Na', 0) + formula.elements.get('K', 0)
                    if not atoms:
                        continue  # Known non-alkali roundoff is not alkali exposure.
                    amount = _finite_nonnegative_value(raw, label=species)
                    if amount == 0.0:
                        continue
                    mol_hr = (amount / formula.molar_mass_kg_per_mol()
                              if source == 'fresh_kg_hr' else amount)
                    equivalent_kg_hr = sum(
                        formula.elements.get(atom, 0) * mol_hr * 0.5
                        * resolve_species_formula(oxide, self.species_formula_registry).molar_mass_kg_per_mol()
                        for atom, oxide in (('Na', 'Na2O'), ('K', 'K2O')))
                    record = carriers.setdefault(species, {})
                    record[source] = amount
                    record['alkali_oxide_kg_hr'] = record.get('alkali_oxide_kg_hr', 0.0) + equivalent_kg_hr
                    if source == 'fresh_kg_hr':
                        record['alkali_atom_mol_s'] = atoms * mol_hr / 3600.0
                    else:
                        record['retained_alkali_atom_mol'] = atoms * amount
                    oxide_rate += equivalent_kg_hr
                except (ValueError, TypeError) as exc:
                    unknown.append({'species': species, 'source': source, 'detail': str(exc)})
        # _route proposes allocation only; the ledger owner commits after this
        # method returns. A refused proposal cannot deposit onto the cartridge.
        # The mass probe below does not publish the accumulated sticking
        # notice and does not mutate it, so the pre-proposal object is the
        # rollback target. A hard gate still publishes, because that refusal
        # keeps the proposal's notice.
        prior_sticking = self.last_sticking_alpha_provenance_notice
        prior_cold_spots = len(self.cold_spot_history)
        prior_bulk_spots = len(self.stage_bulk_gas_history)
        prior_operating = (copy.deepcopy(self.operating_history[-1])
                           if self.operating_history else None)
        probe_mass_only = not self.hard_stage3_gate
        if probe_mass_only:
            self._suppress_wall_pressure_notices = True
        try:
            result = (
                self._route(
                    evap_flux,
                    melt,
                    publish_audit=not probe_mass_only,
                )
                if not unknown and evap_flux.species_kg_hr.get('SiO', 0.0) > 0.0
                else None
            )
        finally:
            if probe_mass_only:
                del self._suppress_wall_pressure_notices
        silica_rate = result.silica_capture_kg(3) if result is not None else 0.0
        allowed = silica_rate * (1.0 - purity) / purity
        diagnostic.update({
            **purities,
            'effective_instantaneous_purity': purity,
            'silica_capture_kg_hr': silica_rate,
            'alkali_oxide_kg_hr': oxide_rate,
            'allowed_alkali_oxide_kg_hr': allowed,
            'capture_purity': silica_rate / (silica_rate + oxide_rate)
                if silica_rate + oxide_rate > 0.0 else None,
            'carriers': carriers, 'unavailable': unknown,
            'reactive_alkali_silica': (
                result.stage3_reactive_alkali_by_species if result is not None else {}),
        })
        if oxide_rate > allowed or unknown:
            finding = {**diagnostic,
                'key': 'silica_exposed_to_alkali', 'type': 'silica_exposed_to_alkali'}
            diagnostic['findings'] = [finding]
            diagnostic['silica_exposed_to_alkali_findings'] = [finding]
            if self.hard_stage3_gate or unknown:
                # The through-route above is a rejected proposal. Do not keep
                # its fog notices; the divert re-route is the parcel that lands.
                self._pending_vapour_fog_notice = None
                self.cold_spot_history.append(copy.deepcopy(diagnostic))
                raise Stage3SilicaExposureRefusal(diagnostic)
            self.last_sticking_alpha_provenance_notice = prior_sticking
            del self.cold_spot_history[prior_cold_spots:]
            if prior_operating is not None:
                self.operating_history[-1] = prior_operating
            # Refuse contact, not the representable run. Keep the cartridge
            # isolated for every remaining parcel in this hour; the campaign
            # owner may request another opening on the next hour.
            self.train.collection_route.update(
                stage3_route='divert', opening_refused_hour=melt.hour)
            diagnostic.update(
                event='stage3_opening_refused', hour=melt.hour,
                campaign_hour=melt.campaign_hour,
                reason='alkali_purity_exceeded', resolved_stage3_route='divert')
            self.cold_spot_history.append(copy.deepcopy(diagnostic))
            result = self._route(evap_flux, melt)
            self._commit_vapour_fog_notice()
            return result
        if result is None:
            result = self._route(evap_flux, melt)
        elif probe_mass_only:
            # The accepted through parcel was mass-only. Roll the probe's
            # appends back and publish audit on one landed route. Refusal
            # keeps the probe's bulk-gas rows; acceptance must not duplicate
            # them.
            self._pending_vapour_fog_notice = None
            self.last_sticking_alpha_provenance_notice = prior_sticking
            del self.cold_spot_history[prior_cold_spots:]
            del self.stage_bulk_gas_history[prior_bulk_spots:]
            if prior_operating is not None:
                self.operating_history[-1] = prior_operating
            result = self._route(evap_flux, melt)
        self._commit_vapour_fog_notice()
        return result

    def _commit_vapour_fog_notice(self) -> None:
        """Keep fog notices only for the route that is actually returned."""

        notices = self._pending_vapour_fog_notice
        self._pending_vapour_fog_notice = None
        if notices is None:
            return
        self.last_vapour_fog_notice = list(notices)
        self.vapour_fog_history.extend(notices)

    def _build_default_pipe_segments(
        self,
        wall_temperature_C: float,
    ) -> list[PipeSegment]:
        # Ducts follow public stage numbers. The K trap shares stage 4 and
        # has no duct of its own. Visit order is stage_visit_key in route().
        stages = sorted(
            (stage for stage in self.train.stages if int(stage.sub_order) == 0),
            key=lambda stage: stage.stage_number,
        )
        if len(stages) < 2:
            return []
        diameter_m = require_lab_pipe_diameter(
            self.pipe_diameter_m, 'pipe_diameter_m')
        total_length_m = (
            max(0.0, float(self.wall_surface_area_m2))
            / (math.pi * diameter_m)
        )
        length_m = total_length_m / float(len(stages) - 1)
        segments: list[PipeSegment] = []
        for upstream, downstream in zip(stages, stages[1:]):
            downstream_material = _stage_material_config(downstream, self.materials)
            segments.append(PipeSegment(
                name=pipe_segment_name(
                    upstream.stage_number, downstream.stage_number
                ),
                upstream_stage=f'stage_{upstream.stage_number}',
                downstream_stage=f'stage_{downstream.stage_number}',
                wall_temperature_C=float(wall_temperature_C),
                length_m=length_m,
                inner_diameter_m=diameter_m,
                declared_area_m2=self._stage_area_m2_for_stage_number(
                    downstream.stage_number),
                liner_material=str(
                    downstream_material.get('liner_material') or ''
                ),
            ))
        return segments

    def _stage_area_m2_for_stage_number(self, stage_number: int) -> float | None:
        return self._stage_area_m2_for_keys((
            STAGE_AREA_KEY_BY_STAGE_NUMBER.get(int(stage_number)),
            f'stage_{stage_number}',
            str(stage_number),
        ))

    def _stage_area_m2_for_stage(self, stage: CondensationStage) -> float | None:
        """Area for this stage object. The K trap does not inherit stage 4."""

        stage_key = getattr(stage, 'stage_key', '') or ''
        mapped = STAGE_AREA_KEY_BY_STAGE_KEY.get(stage_key)
        if mapped is not None:
            keys = (mapped, stage_key, str(stage.stage_number))
        else:
            keys = (
                STAGE_AREA_KEY_BY_STAGE_NUMBER.get(int(stage.stage_number)),
                f'stage_{stage.stage_number}',
                str(stage.stage_number),
            )
        return self._stage_area_m2_for_keys(keys)

    def _stage_area_m2_for_keys(self, keys: tuple[object, ...]) -> float | None:
        for key in keys:
            if not isinstance(key, str) or key not in self.stage_area_m2_by_stage:
                continue
            area_m2 = _deposition_finite_scalar(
                'stage_area_m2', self.stage_area_m2_by_stage[key],
            )
            if area_m2 < 0.0:
                raise DepositionInputRefusal(
                    'stage_area_m2', area_m2, 'must be nonnegative',
                )
            return area_m2
        return None

    def _hydraulic_diameter_m_for_stage_number(self, stage_number: int) -> float:
        """Capture-law gas-side length. Absent stages keep the throat."""

        for key in (STAGE_AREA_KEY_BY_STAGE_NUMBER.get(int(stage_number)),
                    f'stage_{stage_number}', str(stage_number)):
            if key is None or key not in self.stage_hydraulic_diameter_m_by_stage:
                continue
            diameter_m = _deposition_finite_scalar(
                'stage_hydraulic_diameter_m',
                self.stage_hydraulic_diameter_m_by_stage[key],
            )
            if diameter_m <= 0.0:
                raise DepositionInputRefusal(
                    'stage_hydraulic_diameter_m',
                    diameter_m,
                    'must be positive',
                )
            return diameter_m
        return self.pipe_diameter_m

    def _apply_stage_area_m2_to_pipe_segments(self) -> None:
        if not self.pipe_segments:
            return
        updated: list[PipeSegment] = []
        for segment in self.pipe_segments:
            downstream_stage = str(segment.downstream_stage or '')
            stage_number = None
            if downstream_stage.startswith('stage_'):
                try:
                    stage_number = int(downstream_stage.removeprefix('stage_'))
                except ValueError:
                    stage_number = None
            declared_area_m2 = (
                self._stage_area_m2_for_stage_number(stage_number)
                if stage_number is not None
                else None
            )
            updated.append(PipeSegment(
                name=segment.name,
                upstream_stage=segment.upstream_stage,
                downstream_stage=segment.downstream_stage,
                wall_temperature_C=segment.wall_temperature_C,
                length_m=segment.length_m,
                inner_diameter_m=segment.inner_diameter_m,
                role=segment.role,
                declared_area_m2=(
                    declared_area_m2
                    if declared_area_m2 is not None
                    else segment.declared_area_m2
                ),
                view_factor_from_melt=segment.view_factor_from_melt,
                line_of_sight_to_melt=segment.line_of_sight_to_melt,
                source_class=segment.source_class,
                sensitivity_marker=segment.sensitivity_marker,
                extraction_note=segment.extraction_note,
                liner_material=segment.liner_material,
            ))
        self.pipe_segments = updated

    def _apply_pipe_segment_temperatures(
        self,
        temperatures_C: Mapping[str, float],
    ) -> None:
        if not self.pipe_segments:
            self.pipe_segments = self._build_default_pipe_segments(
                self.wall_temperature_C)
        updated: list[PipeSegment] = []
        for segment in self.pipe_segments:
            if segment.name in self.wall_temperature_input_refusals:
                updated.append(segment)
                continue
            raw_temperature = float(temperatures_C.get(
                segment.name, self.wall_temperature_C)
            )
            if not math.isfinite(raw_temperature) or raw_temperature <= -CELSIUS_TO_KELVIN_OFFSET:
                raise ValueError(
                    f'{segment.name} wall temperature must be finite and above absolute zero'
                )
            updated.append(PipeSegment(
                name=segment.name,
                upstream_stage=segment.upstream_stage,
                downstream_stage=segment.downstream_stage,
                wall_temperature_C=raw_temperature,
                length_m=segment.length_m,
                inner_diameter_m=segment.inner_diameter_m,
                role=segment.role,
                declared_area_m2=segment.declared_area_m2,
                view_factor_from_melt=segment.view_factor_from_melt,
                line_of_sight_to_melt=segment.line_of_sight_to_melt,
                source_class=segment.source_class,
                sensitivity_marker=segment.sensitivity_marker,
                extraction_note=segment.extraction_note,
                liner_material=segment.liner_material,
            ))
        self.pipe_segments = updated

    def update_pipe_segment_temperatures(
        self,
        temperatures_C: Mapping[str, float],
    ) -> None:
        self._apply_pipe_segment_temperatures(temperatures_C)
        if not self.pipe_segments:
            return
        self.wall_temperature_C = None if self.wall_temperature_input_refusals else min(
            segment.wall_temperature_C for segment in self.pipe_segments
        )
        if self.operating_history:
            self.operating_history[-1]["wall_temperature_C"] = self.wall_temperature_C
            if self.wall_temperature_input_refusals:
                self.operating_history[-1]["wall_temperature_input_refusals"] = dict(
                    self.wall_temperature_input_refusals
                )
            else:
                self.operating_history[-1].pop("wall_temperature_input_refusals", None)
            self.operating_history[-1]["pipe_segment_temperatures_C"] = {
                segment.name: float(segment.wall_temperature_C)
                for segment in self.active_pipe_segments
                if segment.name not in self.wall_temperature_input_refusals
            }

    def configure_lab_geometry(
        self,
        lab_geometry: LabGeometry | Mapping[str, Any],
    ) -> LabGeometry:
        geometry = (
            lab_geometry
            if isinstance(lab_geometry, LabGeometry)
            else parse_lab_geometry(lab_geometry)
        )
        if geometry is None:
            raise ValueError("lab_geometry is required")
        self.pipe_segments = geometry.to_pipe_segments(
            default_diameter_m=require_lab_pipe_diameter(
                self.pipe_diameter_m, 'pipe_diameter_m'),
        )
        self.wall_surface_area_m2 = geometry.total_surface_area_m2
        if self.pipe_segments:
            self.pipe_diameter_m = min(
                segment.inner_diameter_m for segment in self.pipe_segments
            )
            self.wall_temperature_C = min(
                segment.wall_temperature_C for segment in self.pipe_segments
            )
            self.gas_temperature_C = self.wall_temperature_C
        self.lab_geometry = geometry
        return geometry

    def route(self, evap_flux: EvaporationFlux, melt: MeltState):
        """Route one flux batch with mutation-checked catalog reuse."""
        data = self.vapor_pressure_data
        if not isinstance(data, VaporPressureCompatibilityView):
            return self._admit_stage3_route(evap_flux, melt)
        missing = object()
        previous = getattr(data, '_route_catalog', missing)
        data._route_catalog = None
        try:
            return self._admit_stage3_route(evap_flux, melt)
        finally:
            if previous is missing:
                del data._route_catalog
            else:
                data._route_catalog = previous

    def _route(
        self,
        evap_flux: EvaporationFlux,
        melt: MeltState,
        *,
        publish_audit: bool = True,
    ):
        """
        Route all evaporated species through the train.

        For each species, walk every stage in ``self.train.active_stages``
        (the default metals train is stages 0 through 7).  At each stage,
        calculate condensation fraction η.  Whatever condenses is
        added to that stage's collected_kg; the remainder passes
        to the next stage.

        O2 terminal storage is handled by the simulator atom ledger.  Stage
        collection dictionaries are UI projections and are updated only after
        the simulator commits the matching ledger transition.
        """
        for species, raw_rate_kg_hr in evap_flux.species_kg_hr.items():
            _finite_nonnegative_value(
                raw_rate_kg_hr,
                label=f'evaporated mass flow for {species}',
            )

        remaining_by_species = {}
        retained_in_source_by_species: Dict[str, float] = {}
        condensed_by_stage_species: Dict[str, Dict[str, float]] = {}
        capture_kg_by_stage_identity: Dict[tuple[int, int], Dict[str, float]] = {}
        wall_deposit_by_species: Dict[str, float] = {}
        wall_deposit_by_segment_species: Dict[str, Dict[str, float]] = {}
        wall_deposit_fraction_by_species: Dict[str, float] = {}
        wall_deposit_account_fractions_by_species: Dict[
            str, Dict[str, float]] = {}
        self.last_wall_deposition_rate_shadow_candidate = {}
        vapour_fog_notices: list[dict[str, Any]] = []
        cartridge_capture_by_species: dict[str, dict[str, Any]] = {}
        self._pending_vapour_fog_notice = vapour_fog_notices
        impurity_by_stage_species: Dict[str, Dict[str, float]] = {}
        antoine_extrapolations: Dict[str, Dict[str, Any]] = {}
        antoine_extrapolation_warnings: list[str] = []
        wall_sticking_alpha_by_species: dict[str, float] = {}
        wall_sticking_alpha_provenance_by_species: dict[str, Any] = {}
        transport_parameter_notice_by_species: dict[str, Any] = {}
        condensation_refusals_by_species: dict[str, dict[str, Any]] = {}
        from simulator.vapour_rail.instrumentation import (
            VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE,
            VAPOUR_CARRIER_AUTHORITY_MISSING,
            VAPOUR_CARRIER_AUTHORITY_PROVEN_ZERO,
            VAPOUR_CARRIER_AUTHORITY_REFUSED,
            VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING,
            merge_vapour_carrier_lineage,
            vapour_carrier_authority_severity,
            vapour_carrier_authority_status,
        )
        from simulator.vapour_rail.request import REFUSAL_INAPPLICABLE_PREDICATE

        raw_carrier_authority = getattr(
            evap_flux, 'carrier_authority_by_species', {}
        )
        carrier_authority_by_species = {
            str(species): copy.deepcopy(dict(record))
            for species, record in (
                raw_carrier_authority.items()
                if isinstance(raw_carrier_authority, Mapping)
                else ()
            )
            if isinstance(record, Mapping)
        }
        carrier_authority_status_by_species = {
            species: vapour_carrier_authority_status(
                record,
                expected_species_id=species,
            )
            for species, record in carrier_authority_by_species.items()
        }
        for species in evap_flux.species_kg_hr:
            carrier_authority_status_by_species.setdefault(
                str(species), VAPOUR_CARRIER_AUTHORITY_MISSING
            )
        non_debiting_carrier_statuses = {
            VAPOUR_CARRIER_AUTHORITY_REFUSED,
            VAPOUR_CARRIER_AUTHORITY_PROVEN_ZERO,
        }
        # One chokepoint: type admission-refusal and flux_dormant as the
        # refused status the evaporation debit reader already withholds on.
        non_debiting_reason_by_species: dict[str, str] = {}
        cleanup_offgas_authorization: dict[str, dict[str, Any]] = {}
        for species in evap_flux.species_kg_hr:
            current_status = carrier_authority_status_by_species.get(
                species, VAPOUR_CARRIER_AUTHORITY_MISSING
            )
            promoted, reason = _promote_non_debiting_carrier_status(
                species,
                current_status,
                vapor_pressure_data=self.vapor_pressure_data,
            )
            extra = carrier_authority_by_species.get(species, {}).get('extra', {})
            evidence = extra.get('applicability_evidence', {})
            campaign = str(getattr(getattr(melt, 'campaign', None), 'name', ''))
            expected_stage = {'C0': 'stage0_p_carriers', 'C0B': 'c0b_p_cleanup'}.get(campaign)
            if (
                reason == REFUSAL_INAPPLICABLE_PREDICATE
                and current_status in {
                    VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE,
                    VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING,
                }
                and evidence.get('active') is True
                and evidence.get('predicate') == 'stage0_only'
                and expected_stage is not None
                and evidence.get('stage') == expected_stage
                and evidence.get('process_phase') == 'hot_train'
                and 'P2O5' in evidence.get('parent_species_ids', ())
                and not _species_is_flux_dormant(species, vapor_pressure_data=self.vapor_pressure_data)
            ):
                # The source predicate authorizes cleanup evaporation, while
                # hot-train condensation remains inapplicable. Carry vapor
                # through the declared offgas route; never promote a refusal.
                cleanup_offgas_authorization[species] = copy.deepcopy(evidence)
                promoted, reason = current_status, None
            carrier_authority_status_by_species[species] = promoted
            if reason is not None:
                non_debiting_reason_by_species[species] = reason
        condensation_authority_by_species: dict[str, dict[str, Any]] = {
            species: {
                'status': status,
                'authoritative_for_condensation': (
                    status == VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE
                ),
                'carrier_authority': copy.deepcopy(
                    carrier_authority_by_species.get(species, {})
                ),
            }
            for species, status in sorted(
                carrier_authority_status_by_species.items()
            )
        }
        # VR-11 / B3: stage-local efficiency zeros mint typed pass-through
        # outcomes (no longer silent return 0.0 without a consumer channel).
        efficiency_outcomes_by_species: dict[str, list[dict[str, Any]]] = {}
        stage3_through = (
            self.train.collection_route.get('stage3_route') == 'through'
        )
        source_rates = {
            sp: rate for sp, rate in evap_flux.species_kg_hr.items()
            if carrier_authority_status_by_species.get(sp) not in non_debiting_carrier_statuses
            and sp not in cleanup_offgas_authorization
        }
        # This snapshot is supplied by PyrolysisSimulator.condensation_model
        # from committed process.overhead_gas mol. A projected evaporation
        # coproduct is not a reactant: its writer may refuse materialization.
        wall_pO2_known = (
            'O2' in self.retained_vapor_mol
            or 'O2' in self.species_partial_pressures_mbar
        )
        oxygen_mol = _finite_nonnegative_value(
            self.retained_vapor_mol.get('O2', 0.0), label='committed overhead O2 mol',
        )
        inlet_molar_flows: dict[str, float] = {}
        self.wall_species_partial_pressures_pa = (
            _flowing_species_partial_pressures_pa(
                evap_flux.species_kg_hr,
                self.overhead_pressure_mbar * 100.0,
                reported_partial_pressures_mbar=self.species_partial_pressures_mbar,
            )
            if self._species_partial_pressures_configured
            else {}
        )
        if self.wall_species_partial_pressures_pa:
            inlet_partials = self.wall_species_partial_pressures_pa
            total_pa = self.overhead_pressure_mbar * 100.0
            if "O2" not in inlet_partials:
                carrier_mol_s, _ = _inlet_carrier_molar_flow_mol_s(
                    evap_flux.species_kg_hr, inlet_partials, total_pa,
                    vapor_pressure_data=self.vapor_pressure_data,
                )
                # The existing parcel interval is one hour. Committed O2
                # mol / 3600 s and vapour kg/hr / M / 3600 are mol/s.
                # Normalize with the explicit transport carrier once.
                mixture_mol_s = {
                    sp: _species_molar_flow_mol_s(
                        sp, rate, vapor_pressure_data=self.vapor_pressure_data,
                    ) for sp, rate in source_rates.items()
                }
                if wall_pO2_known:
                    mixture_mol_s["O2"] = oxygen_mol / 3600.0
                else:
                    # Evaporation may project O2 before its ledger write. Do
                    # not turn that uncommitted value or an absent key into
                    # a known zero wall pO2.
                    mixture_mol_s.pop("O2", None)
                carrier = self.carrier_gas
                # Oxygen cover is already in the committed O2 snapshot.
                # An inert carrier is an explicit transport flow, including 0.
                mixture_mol_s.setdefault(carrier, 0.0)
                if carrier != "O2":
                    mixture_mol_s[carrier] += carrier_mol_s
                inlet_molar_flows = mixture_mol_s
                self.wall_species_partial_pressures_pa = _molar_flow_partials_pa(
                    mixture_mol_s, total_pa,
                )
                mixture_input_path = "committed_oxygen_with_transport_carrier"
            else:
                # An explicitly supplied full mixture is already on the
                # shared pressure basis. Name its implicit carrier remainder.
                partials = dict(inlet_partials)
                remainder = total_pa - math.fsum(partials.values())
                if abs(remainder) <= _partial_pressure_roundoff_pa(partials, total_pa):
                    remainder = 0.0
                remainder = max(0.0, remainder)
                partials[self.carrier_gas] = partials.get(self.carrier_gas, 0.0) + remainder
                self.wall_species_partial_pressures_pa = partials
                # The supplied full mixture is an equivalent unit-flow basis;
                # keep its explicit carrier component through depletion.
                inlet_molar_flows = dict(partials)
                mixture_input_path = "supplied_full_mixture"
            if wall_pO2_known:
                # The Dalton helper omits zero-flow species. Keep an explicit
                # zero O2 entry distinct from absent O2, which means the wall
                # pO2 is unknown and must use the flagged pO2-free route.
                self.wall_species_partial_pressures_pa.setdefault('O2', 0.0)
            if self.operating_history:
                self.operating_history[-1]["mixture_input_path"] = mixture_input_path
                self.operating_history[-1]["inlet_species_partial_pressures_pa"] = dict(
                    self.wall_species_partial_pressures_pa
                )
        knudsen_diagnostic = self._enforce_knudsen_regime()
        # Hot-wall judgements run after the train walk below. Segment
        # pressures do not exist yet; judging here would broadcast the
        # inlet partial onto every wall (b-282).

        stage_route_by_species: dict[str, dict[str, Any]] = {}
        reactive_alkali: dict[str, dict[str, Any]] = {}
        wall_reaction_bookings: dict[str, dict[str, Any]] = {}
        stream_po2_pa = self.wall_species_partial_pressures_pa.get("O2")
        if stream_po2_pa is None and self.wall_species_partial_pressures_pa:
            # The populated map is a complete mixture; omitted O2 is a known
            # zero partial, while an unavailable mixture remains a refusal.
            stream_po2_pa = 0.0
        stream_po2_bar = (
            None if stream_po2_pa is None else stream_po2_pa / PA_PER_BAR
        )
        for species, rate_kg_hr in evap_flux.species_kg_hr.items():
            if (
                carrier_authority_status_by_species.get(species)
                in non_debiting_carrier_statuses
                or species in cleanup_offgas_authorization
                or not _species_has_antoine_data(
                    species, vapor_pressure_data=self.vapor_pressure_data,
                )
            ):
                continue
            stage_route_by_species[species] = {
                'T_cond_C': _species_condensation_temperature_C(
                    species, temps=self.condensation_temperatures_C,
                    vapor_pressure_data=self.vapor_pressure_data,
                ),
                'hkl_condensed_by_stage_key': {},
                'hkl_condensed_by_identity': {},
                'stage_alpha_records_by_stage': {},
                'reactive_kg': 0.0,
            }

        missing_partial_species = sorted(
            species for species, rate in evap_flux.species_kg_hr.items()
            if rate > 0.0 and species in stage_route_by_species
            and species not in self.wall_species_partial_pressures_pa
        )
        if missing_partial_species:
            raise ValueError(
                'wall species partial pressures are required for every '
                'positive condensable vapor species; missing '
                + ', '.join(missing_partial_species)
            )
        inlet_rates = dict(evap_flux.species_kg_hr)
        flowing_rates = dict(inlet_rates)
        bulk_gas_K = float(self.gas_temperature_C) + CELSIUS_TO_KELVIN_OFFSET
        if bulk_gas_K <= 0.0:
            raise DepositionInputRefusal(
                'T_gas_K', bulk_gas_K, 'must be above absolute zero',
            )
        overhead_pressure_pa = float(self.overhead_pressure_mbar) * 100.0
        carrier_mol_s, vapour_species = _inlet_carrier_molar_flow_mol_s(
            inlet_rates,
            self.wall_species_partial_pressures_pa,
            overhead_pressure_pa,
            vapor_pressure_data=self.vapor_pressure_data,
        )
        stage_sherwood = _stirring_enhanced_sherwood(
            self.stir_factor,
            radial_stir_factor=self.radial_stir_factor,
        )
        self.last_stage_bulk_gas = []
        active_pipe_segments = self.active_pipe_segments
        wall_hkl_by_species: dict[str, dict[str, float]] = {}
        self.wall_species_partial_pressures_pa_by_segment = {}
        # Flow arriving at each wall, copied before that wall deposits.
        # The hot-wall chokepoint reads this with the segment partials.
        arriving_species_kg_hr_by_segment: dict[str, dict[str, float]] = {}
        # The train is causal: each entering wall and then its stage consume
        # one shared inlet mixture. Recompute Dalton partials only AFTER all
        # species at that location have been evaluated, preserving carrier flow.
        # The bulk temperature changes only on a visited stage that has capture
        # area. A hot duct keeps its wall schedule and does not reset the gas.
        for stage in sorted(self.train.active_stages, key=stage_visit_key):
            # Validate this destination's coefficient before its incoming wall
            # can consume the supply; a clean stage cannot hide missing alpha.
            alpha_surface = _stage_alpha_surface_key(stage)
            for species, route in stage_route_by_species.items():
                if flowing_rates.get(species, 0.0) <= 1e-15:
                    continue
                record = _stage_alpha_record(stage, species, self.materials)
                _required_record_alpha_s(record, species=species, site='stage_deposition')
                route['stage_alpha_records_by_stage'][alpha_surface] = record
            for segment in active_pipe_segments:
                # The K trap shares stage number 4 and has no duct. The
                # stage_3_to_stage_4 wall belongs to the Na collector only.
                if int(stage.sub_order) != 0:
                    break
                if (
                    not (
                        _segment_stage_number(segment.downstream_stage) == stage.stage_number
                        or (self.lab_geometry is not None and stage.stage_number == 1
                            and _segment_stage_number(segment.downstream_stage) is None)
                    )
                ):
                    continue
                partials = _segment_species_partial_pressures_pa(
                    self.wall_species_partial_pressures_pa,
                    self.overhead_pressure_mbar * 100.0,
                    inlet_rates, {segment.name: flowing_rates},
                    inlet_molar_flows=inlet_molar_flows,
                )[segment.name]
                if wall_pO2_known:
                    partials.setdefault('O2', 0.0)
                self.wall_species_partial_pressures_pa_by_segment[segment.name] = partials
                if self.operating_history:
                    closure = _partial_pressure_closure_diagnostic(partials, overhead_pressure_pa)
                    self.operating_history[-1].setdefault(
                        "segment_partial_pressure_closure", {},
                    )[segment.name] = closure
                    if closure["reason"] == "no_advective_parcel":
                        history = self.operating_history[-1]
                        history["no_advective_parcel_count"] = (
                            history.get("no_advective_parcel_count", 0) + 1
                        )
                arriving_species_kg_hr_by_segment[segment.name] = {
                    str(species): float(flowing_rates.get(species, 0.0))
                    for species in inlet_rates
                }
                wall_removed: dict[str, float] = {}
                for species, route in stage_route_by_species.items():
                    supply = flowing_rates.get(species, 0.0)
                    if supply <= 1e-15:
                        continue
                    # Reuse the existing wall owner and its refusal handling.
                    # Only this segment receives supply, so its result cannot
                    # be rescaled against another wall's candidate.
                    candidates = self._wall_deposit_candidates_by_segment_kg(
                        species=species, rate_kg_hr=supply,
                        T_cond_C=route['T_cond_C'],
                        melt_temperature_C=float(melt.temperature_C),
                        supply_by_segment_kg={
                            item.name: supply if item.name == segment.name else 0.0
                            for item in active_pipe_segments
                        },
                        antoine_extrapolations=antoine_extrapolations,
                        antoine_extrapolation_warnings=antoine_extrapolation_warnings,
                    )
                    deposit = candidates.get(segment.name, 0.0)
                    if isinstance(deposit, (int, float)) and deposit > 0.0:
                        deposit, oxygen_mol = _keep_declared_wall_deposit(
                            species,
                            float(deposit),
                            surface="wall",
                            T_K=float(segment.wall_temperature_C) + CELSIUS_TO_KELVIN_OFFSET,
                            p_local_pa=partials.get(species),
                            pO2_Pa=partials["O2"] if "O2" in partials else None,
                            oxygen_mol=oxygen_mol,
                            vapor_pressure_data=self.vapor_pressure_data,
                            registry=self.species_formula_registry,
                            bookings=wall_reaction_bookings,
                            account=segment.wall_deposit_account,
                        )
                    if isinstance(deposit, (int, float)) and deposit > 0.0:
                        wall_hkl_by_species.setdefault(species, {})[segment.name] = deposit
                        wall_removed[species] = deposit
                for species, deposit in wall_removed.items():
                    flowing_rates[species] = max(0.0, flowing_rates[species] - deposit)

            stage_key = f'stage_{stage.stage_number}'
            partials = _segment_species_partial_pressures_pa(
                self.wall_species_partial_pressures_pa,
                self.overhead_pressure_mbar * 100.0,
                inlet_rates, {stage_key: flowing_rates},
                inlet_molar_flows=inlet_molar_flows,
            )[stage_key]
            if wall_pO2_known:
                partials.setdefault('O2', 0.0)
            stage_inlet_K = bulk_gas_K
            stage_area_m2 = self._stage_area_m2_for_stage(stage)
            stage_molar_flow_mol_s = carrier_mol_s + _tracked_molar_flow_mol_s(
                flowing_rates,
                vapour_species,
                vapor_pressure_data=self.vapor_pressure_data,
            )
            heat_transfer_notice = None
            if stage_area_m2 is None or stage_area_m2 == 0.0:
                stage_wall_K = None
                stage_ntu = 0.0
                stage_outlet_K = stage_inlet_K
                stage_mean_K = stage_inlet_K
            else:
                stage_wall_K = _stage_midpoint_temperature_K(stage)
                stage_ntu, heat_transfer_notice = _stage_heat_exchanger_ntu(
                    area_m2=stage_area_m2,
                    hydraulic_diameter_m=(
                        self._hydraulic_diameter_m_for_stage_number(
                            stage.stage_number,
                        )
                    ),
                    gas_inlet_K=stage_inlet_K,
                    wall_K=stage_wall_K,
                    total_molar_flow_mol_s=stage_molar_flow_mol_s,
                    total_pressure_pa=overhead_pressure_pa,
                    sherwood=stage_sherwood,
                    carrier_gas=self.carrier_gas,
                )
                stage_outlet_K = _stage_bulk_outlet_temperature_K(
                    stage_inlet_K, stage_wall_K, stage_ntu,
                )
                stage_mean_K = _stage_bulk_mean_temperature_K(
                    stage_inlet_K, stage_wall_K, stage_ntu,
                )
            bulk_record = {
                'hour': getattr(melt, 'hour', None),
                'campaign_hour': getattr(melt, 'campaign_hour', None),
                'stage_number': int(stage.stage_number),
                'sub_order': int(stage.sub_order),
                'stage_key': stage.stage_key,
                'T_in_K': stage_inlet_K,
                'T_out_K': stage_outlet_K,
                'T_wall_K': stage_wall_K,
                'T_bulk_mean_K': stage_mean_K,
                'ntu': stage_ntu,
                'n_total_mol_s': stage_molar_flow_mol_s,
                'species_partial_pressures_pa': dict(partials),
                'partial_pressure_closure': _partial_pressure_closure_diagnostic(
                    partials, overhead_pressure_pa,
                ),
            }
            if heat_transfer_notice is not None:
                bulk_record['heat_transfer_notice'] = heat_transfer_notice
            if (self.operating_history
                    and bulk_record['partial_pressure_closure']['reason'] == 'no_advective_parcel'):
                history = self.operating_history[-1]
                history["no_advective_parcel_count"] = history.get("no_advective_parcel_count", 0) + 1
            self.last_stage_bulk_gas.append(bulk_record)
            self.stage_bulk_gas_history.append(bulk_record)
            bulk_gas_K = stage_outlet_K
            stage_removed: dict[str, float] = {}
            reactive_stage_capture_kg: dict[str, float] = {}
            for species, route in stage_route_by_species.items():
                supply = flowing_rates.get(species, 0.0)
                if supply <= 1e-15:
                    continue
                alpha_record = route['stage_alpha_records_by_stage'][alpha_surface]
                reaction = None
                if (
                    stage.stage_number == 3
                    and stage3_through
                    and species in ('Na', 'K')
                ):
                    reaction = self._stage3_alkali_reaction(
                        species,
                        stage,
                        melt,
                        evap_flux,
                        flowing_pressure_pa=partials.get(species),
                        stream_po2_bar=stream_po2_bar,
                    )
                    reaction.update(
                        available_oxygen_mol=oxygen_mol,
                        stream_oxygen_mol=0.0,
                    )
                    reactive_alkali[species] = reaction
                    if not reaction['favoured']:
                        continue
                eta: float | None = None
                capture_refused = False
                cartridge_record: dict[str, Any] | None = None
                try:
                    if (
                        int(stage.stage_number) == K_TRAP_STAGE_NUMBER
                        and int(stage.sub_order) == K_TRAP_SUB_ORDER
                    ):
                        # This visit only. Every other stage keeps the HKL
                        # series-resistance owner. The cartridge is an
                        # equilibrium-wall exchanger, so alpha is not a
                        # second factor on top of e-NTU.
                        eta, cartridge_record = self._alkali_cartridge_vapour_capture(
                            stage=stage,
                            species=species,
                            supply_kg_hr=supply,
                            p_local_pa=partials.get(species),
                            stage_ntu=stage_ntu,
                            gas_inlet_K=stage_inlet_K,
                            total_molar_flow_mol_s=stage_molar_flow_mol_s,
                            total_pressure_pa=overhead_pressure_pa,
                            antoine_extrapolations=antoine_extrapolations,
                            antoine_extrapolation_warnings=antoine_extrapolation_warnings,
                            efficiency_outcomes=efficiency_outcomes_by_species.setdefault(species, []),
                            wall_pO2_Pa=partials.get("O2"),
                        )
                    else:
                        eta = self._condensation_efficiency(
                            stage=stage, species=species, T_cond_C=route['T_cond_C'],
                            residence_s=self.residence_time_s.get(stage.stage_number, 1.0),
                            available_kg=supply,
                            inlet_partial_pressure_pa=partials.get(species),
                            alpha_s_value=_required_record_alpha_s(
                                alpha_record, species=species, site='stage_deposition',
                            ),
                            alpha_record=alpha_record,
                            antoine_extrapolations=antoine_extrapolations,
                            antoine_extrapolation_warnings=antoine_extrapolation_warnings,
                            efficiency_outcomes=efficiency_outcomes_by_species.setdefault(species, []),
                            wall_pO2_Pa=partials.get("O2"),
                            reactive_alkali_silica=reaction is not None,
                            flowing_pressure_pa=(
                                partials.get(species) if reaction is not None else None
                            ),
                            bulk_gas_inlet_K=stage_inlet_K,
                        )
                except (WallSaturationPressureRefusal, DepositionInputRefusal) as exc:
                    if isinstance(exc, DepositionInputRefusal) and exc.value is not None:
                        raise
                    # A missing capture input does not revoke the upstream
                    # evaporation authority or undo earlier measured capture.
                    # Keep the uncaptured parcel in flow, with eta unavailable;
                    # neither a fabricated saturation curve nor proven zero.
                    capture_refused = True
                    condensation_authority_by_species[species].update({
                        'status': (
                            VAPOUR_CARRIER_AUTHORITY_MISSING
                            if carrier_authority_status_by_species[species] == VAPOUR_CARRIER_AUTHORITY_MISSING
                            else VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING
                        ),
                        'authoritative_for_condensation': False,
                    })
                    efficiency_outcomes_by_species.setdefault(species, []).append({
                        'status': 'refused', 'reason': str(exc), 'output_status': 'refused',
                        'species': species, 'stage_number': stage.stage_number, 'eta': None,
                        'refusal_type': type(exc).__name__,
                        **({'parameter': exc.parameter} if isinstance(exc, DepositionInputRefusal) else {}),
                    })
                if cartridge_record is not None and not capture_refused:
                    notice = _stage_vapour_fog_notice(
                        stage, species, melt, partials.get(species),
                        cartridge_record['eta_vapour'], supply,
                        bulk_temperature_K=stage_mean_K,
                    )
                    wall_fog = notice.get('wall_clearance_code') == NOTICE_FOG
                    eta = cartridge_capture_fraction(
                        cartridge_record['eta_vapour'],
                        cartridge_record['f_eq'],
                        cartridge_record.get('eta_aerosol'),
                        wall_is_fog=wall_fog,
                    )
                    cartridge_record['eta'] = eta
                    cartridge_record['wall_fog'] = wall_fog
                    if (
                        cartridge_record.get('eta_aerosol') is not None
                        and not wall_fog
                    ):
                        cartridge_record['notices'] = (
                            *cartridge_record['notices'],
                            'aerosol_held_no_wall_fog',
                        )
                    cartridge_capture_by_species[species] = cartridge_record
                    vapour_fog_notices.append(notice)
                else:
                    vapour_fog_notices.append(_stage_vapour_fog_notice(
                        stage, species, melt, partials.get(species), eta, supply,
                        bulk_temperature_K=stage_mean_K,
                    ))
                if capture_refused:
                    continue
                deposit = supply * eta
                if deposit > 1e-15 and reaction is None:
                    deposit, oxygen_mol = _keep_declared_wall_deposit(
                        species,
                        float(deposit),
                        surface="baffle",
                        T_K=_stage_midpoint_temperature_K(stage),
                        p_local_pa=partials.get(species),
                        pO2_Pa=partials.get("O2"),
                        oxygen_mol=oxygen_mol,
                        vapor_pressure_data=self.vapor_pressure_data,
                        registry=self.species_formula_registry,
                        bookings=wall_reaction_bookings,
                        stage_key=stage_key_for_stage(
                            stage,
                            falsey_sub_order_is_zero=True,
                            include_collector_fallback=True,
                        ),
                    )
                if deposit > 1e-15:
                    if reaction is not None:
                        molar_mass = resolve_species_formula(
                            species,
                            self.species_formula_registry,
                        ).molar_mass_kg_per_mol()
                        reaction['transport_uptake_mol'] = deposit / molar_mass
                        reactive_stage_capture_kg[species] = deposit
                        continue
                    # Stage 4 and the K trap share a public stage number.
                    # The stage-key map names each surface; the identity map
                    # is the same deposit for the visit that booked it.
                    identity = (int(stage.stage_number), int(stage.sub_order))
                    stage_key = stage_key_for_stage(
                        stage,
                        falsey_sub_order_is_zero=True,
                        include_collector_fallback=True,
                    )
                    route['hkl_condensed_by_identity'][identity] = deposit
                    route['hkl_condensed_by_stage_key'][stage_key] = deposit
                    if not species_accepted_on_stage(stage, species):
                        route.setdefault('impurity_identities', set()).add(identity)
                        route.setdefault('impurity_stage_keys', set()).add(
                            stage_key,
                        )
                    stage_removed[species] = deposit
            if reactive_stage_capture_kg:
                # 4 M + O2 -> 2 M2O. Keep the transported extent at full
                # demand; the route result applies one factor after every
                # Stage-3 and wall consumer has been counted.
                for species, transport_kg in reactive_stage_capture_kg.items():
                    reaction = reactive_alkali[species]
                    uptake_mol = reaction['transport_uptake_mol']
                    reactive_kg = transport_kg
                    stage_route = stage_route_by_species[species]
                    stage_route['reactive_kg'] += reactive_kg
                    # Same visit identity as an HKL deposit. Stage 3 is the
                    # only reactive sink, and it shares no second sub-order.
                    stage_route['reactive_capture_identity'] = (
                        int(stage.stage_number),
                        int(stage.sub_order),
                    )
                    stage_route['reactive_capture_stage_key'] = stage_key_for_stage(
                        stage,
                        falsey_sub_order_is_zero=True,
                        include_collector_fallback=True,
                    )
                    reaction.update(
                        uptake_mol=uptake_mol,
                        oxygen_debit_mol=uptake_mol / 4.0,
                        oxide_product_mol=uptake_mol / 2.0,
                        oxidant_limited=False,
                    )
                    if reactive_kg > 1e-15:
                        stage_removed[species] = reactive_kg
            for species, deposit in stage_removed.items():
                flowing_rates[species] = max(0.0, flowing_rates[species] - deposit)
        # Invariant (b-282): every hot-wall judgement uses the partial
        # pressure of the mixture that arrives at that segment. Inlet
        # pressure is not a substitute after upstream capture.
        diagnostic = cold_spot_diagnostic(
            [segment for segment in self.active_pipe_segments
             if segment.name not in self.wall_temperature_input_refusals],
            evap_flux.species_kg_hr,
            active_stage_numbers=tuple(stage.stage_number for stage in self.train.active_stages),
            margin_C=self.cold_spot_margin_C,
            temps=self.condensation_temperatures_C,
            vapor_pressure_data=self.vapor_pressure_data,
            species_partial_pressures_pa_by_segment=(
                self.wall_species_partial_pressures_pa_by_segment
            ),
            surviving_species_kg_hr_by_segment=(
                arriving_species_kg_hr_by_segment
            ),
        )
        self.last_cold_spot_diagnostic = copy.deepcopy(diagnostic)
        self.cold_spot_history.append(copy.deepcopy(diagnostic))
        cold_spot_warnings = tuple(diagnostic.get('warnings', ()))
        if self.operating_history:
            self.operating_history[-1]['cold_spot_warning_count'] = len(
                cold_spot_warnings)
            self.operating_history[-1]['cold_spot_warnings'] = cold_spot_warnings
        wall_saturation_pressure_refusals_by_species: dict[
            str, dict[str, dict[str, Any]]
        ] = {}
        for segment_name, by_species in sorted(
            self.last_wall_deposition_rate_shadow_candidate.items()
        ):
            if not isinstance(by_species, Mapping):
                continue
            for species, rate_diagnostic in sorted(by_species.items()):
                if (
                    not isinstance(rate_diagnostic, Mapping)
                    or not bool(
                        rate_diagnostic.get(
                            'wall_saturation_pressure_refused',
                            False,
                        )
                    )
                ):
                    continue
                surface = rate_diagnostic.get('surface')
                wall_temperature_K = (
                    surface.get('wall_temperature_K')
                    if isinstance(surface, Mapping)
                    else None
                )
                wall_saturation_pressure_refusals_by_species.setdefault(
                    str(species),
                    {},
                )[str(segment_name)] = {
                    'status': 'refused',
                    'reason': (
                        rate_diagnostic.get(
                            'wall_saturation_pressure_refusal_reason'
                        )
                        if rate_diagnostic.get(
                            'wall_saturation_pressure_refusal_type'
                        ) == 'MissingReactivityClassRefusal'
                        else 'wall_saturation_pressure_out_of_domain'
                    ),
                    'output_status': 'status_bearing',
                    'wall_temperature_K': wall_temperature_K,
                    'wall_saturation_pressure_pa': rate_diagnostic.get(
                        'wall_saturation_pressure_pa'
                    ),
                }
                refusal_type = rate_diagnostic.get(
                    'wall_saturation_pressure_refusal_type'
                )
                if refusal_type is not None:
                    wall_saturation_pressure_refusals_by_species[
                        str(species)
                    ][str(segment_name)]['refusal_type'] = refusal_type

        for species, rate_kg_hr in evap_flux.species_kg_hr.items():

            if species in cleanup_offgas_authorization:
                remaining_by_species[species] = float(rate_kg_hr)
                condensation_authority_by_species[species].update({
                    'authoritative_for_condensation': False,
                    'routing_authorization': cleanup_offgas_authorization[species],
                    'mass_disposition': 'declared_cleanup_offgas',
                })
                continue
            carrier_status = carrier_authority_status_by_species.get(
                species, VAPOUR_CARRIER_AUTHORITY_MISSING
            )
            if carrier_status in non_debiting_carrier_statuses or species in retained_in_source_by_species:
                retained_source_mass = max(0.0, float(rate_kg_hr))
                remaining_by_species[species] = 0.0
                retained_in_source_by_species[species] = retained_source_mass
                reason = non_debiting_reason_by_species.get(species)
                if reason is None:
                    reason = (
                        'upstream_vapour_carrier_refused'
                        if carrier_status == VAPOUR_CARRIER_AUTHORITY_REFUSED
                        else 'positive_mass_conflicts_with_upstream_proven_zero'
                    )
                condensation_refusals_by_species[species] = {
                    'status': 'refused',
                    'reason': reason,
                    'output_status': 'refused',
                    'upstream_authority_status': carrier_status,
                    'authoritative_for_condensation': False,
                    'authoritative_for_terminal_offgas': False,
                    'mass_disposition': 'retained_in_source_pending_authority',
                    'input_mass_kg_hr': float(rate_kg_hr),
                    'remaining_mass_kg_hr': 0.0,
                    'retained_in_source_mass_kg_hr': retained_source_mass,
                    'condensed_mass_kg_hr': 0.0,
                    'mass_closure_error_kg_hr': abs(
                        float(rate_kg_hr) - retained_source_mass
                    ),
                    'carrier_authority': copy.deepcopy(
                        carrier_authority_by_species.get(species, {})
                    ),
                }
                continue

            wall_deposit_fraction_by_species[species] = 0.0
            wall_deposit_account_fractions_by_species[species] = {}

            stage_route = stage_route_by_species[species]
            hkl_condensed_by_stage_key = dict(
                stage_route['hkl_condensed_by_stage_key']
            )
            stage_alpha_records_by_stage = dict(
                stage_route['stage_alpha_records_by_stage']
            )
            hkl_condensed_total_kg = sum(hkl_condensed_by_stage_key.values())
            wall_hkl_by_segment = dict(
                wall_hkl_by_species.get(species, {})
            )
            candidate_segments = self._mixed_temperature_wall_candidate_segments(
                species)
            candidate_segments = [segment for segment in candidate_segments
                                  if segment.name not in self.wall_temperature_input_refusals]
            if candidate_segments:
                alpha_records = [
                    _wall_alpha_record(
                        species,
                        self.materials,
                        segment=segment,
                    )
                    for segment in candidate_segments
                ]
                wall_sticking_alpha_by_species[species] = max(
                    _required_record_alpha_s(
                        record,
                        species=species,
                        site='wall_segment_alpha',
                    )
                    for record in alpha_records
                )
                wall_sticking_alpha_provenance_by_species[species] = {
                    str(record.get('segment', '')): dict(record)
                    for record in alpha_records
                    if record.get('segment')
                }
                transport_notice = _transport_parameter_notice(
                    species,
                    self.carrier_gas,
                )
                if transport_notice:
                    transport_parameter_notice_by_species[species] = (
                        transport_notice)
            wall_hkl_kg = sum(wall_hkl_by_segment.values())
            alpha_provenance = wall_sticking_alpha_provenance_by_species.setdefault(species, {})
            for surface_key, record in stage_alpha_records_by_stage.items():
                alpha_provenance[str(surface_key)] = copy.deepcopy(record)

            reactive_kg = float(stage_route.get('reactive_kg', 0.0))
            if reactive_kg > 1e-15:
                # Alkali reaction is a distinct Stage-3 impurity sink. Keep it
                # in the common collection projection so ledger accounting has
                # one owner, while its chemistry remains in reactive_alkali.
                reactive_stage_key = stage_route.get(
                    'reactive_capture_stage_key',
                ) or STAGE_KEY_BY_NUMBER[3]
                stage_bucket = condensed_by_stage_species.setdefault(
                    reactive_stage_key, {},
                )
                stage_bucket[species] = stage_bucket.get(species, 0.0) + reactive_kg
                impurity_bucket = impurity_by_stage_species.setdefault(
                    reactive_stage_key, {},
                )
                impurity_bucket[species] = (
                    impurity_bucket.get(species, 0.0) + reactive_kg
                )
                reactive_identity = stage_route.get(
                    'reactive_capture_identity', (3, 0),
                )
                identity_bucket = capture_kg_by_stage_identity.setdefault(
                    reactive_identity, {},
                )
                identity_bucket[species] = (
                    identity_bucket.get(species, 0.0) + reactive_kg
                )

            if wall_hkl_kg > 1e-15:
                wall_deposit_by_species[species] = wall_hkl_kg
                for segment_name, deposit in wall_hkl_by_segment.items():
                    wall_deposit_by_segment_species.setdefault(segment_name, {})[species] = deposit
                wall_deposit_fraction_by_species[species] = (
                    wall_hkl_kg / (wall_hkl_kg + hkl_condensed_total_kg + reactive_kg)
                )
                wall_deposit_account_fractions_by_species[species] = (
                    _wall_segment_account_fractions(
                        wall_deposit_by_segment_species, species, wall_hkl_kg,
                        active_pipe_segments,
                    )
                )
            impurity_stage_keys = stage_route.get('impurity_stage_keys', ())
            for stage_key, deposit in hkl_condensed_by_stage_key.items():
                stage_bucket = condensed_by_stage_species.setdefault(stage_key, {})
                stage_bucket[species] = stage_bucket.get(species, 0.0) + deposit
                if stage_key in impurity_stage_keys:
                    impurity_bucket = impurity_by_stage_species.setdefault(
                        stage_key, {},
                    )
                    impurity_bucket[species] = (
                        impurity_bucket.get(species, 0.0) + deposit
                    )
            for identity, deposit in stage_route.get(
                'hkl_condensed_by_identity', {},
            ).items():
                identity_bucket = capture_kg_by_stage_identity.setdefault(
                    identity, {},
                )
                identity_bucket[species] = (
                    identity_bucket.get(species, 0.0) + deposit
                )
            remaining_by_species[species] = flowing_rates[species]

        if not publish_audit:
            # Mass probe for the stage-3 alkali gate. The caller discards
            # this result's audit fields, or rolls the probe back and
            # republishes when the through parcel is accepted.
            sticking_notice = {}
            transport_notice = {}
            capture_notice = {}
            geometry_notice = {}
        else:
            from simulator.diagnostics import (
                _status_bearing_alpha_record,
                wall_sticking_alpha_provenance_notice,
            )

            sticking_notice = wall_sticking_alpha_provenance_notice(
                wall_sticking_alpha_by_species,
                wall_sticking_alpha_provenance_by_species,
            )
            current_alpha_provenance = sticking_notice.get(
                'alpha_s_provenance_by_species',
                {},
            )
            accumulated_alpha_provenance = copy.deepcopy(
                current_alpha_provenance
                if isinstance(current_alpha_provenance, Mapping)
                else {}
            )
            prior_alpha_provenance = self.last_sticking_alpha_provenance_notice.get(
                'alpha_s_provenance_by_species',
                {},
            )
            if isinstance(prior_alpha_provenance, Mapping):
                for species, prior_by_surface in prior_alpha_provenance.items():
                    if not isinstance(prior_by_surface, Mapping):
                        continue
                    accumulated_by_surface = accumulated_alpha_provenance.setdefault(
                        str(species),
                        {},
                    )
                    if not isinstance(accumulated_by_surface, dict):
                        continue
                    for surface, prior_record in prior_by_surface.items():
                        if not isinstance(prior_record, Mapping):
                            continue
                        current_record = accumulated_by_surface.get(str(surface))
                        if (
                            not isinstance(current_record, Mapping)
                            or _status_bearing_alpha_record(prior_record)
                        ):
                            accumulated_by_surface[str(surface)] = copy.deepcopy(
                                dict(prior_record)
                            )
            sticking_notice = dict(sticking_notice)
            sticking_notice['alpha_s_provenance_by_species'] = (
                accumulated_alpha_provenance
            )
            wall_carrier_authority_by_species: dict[str, dict[str, Any]] = {}
            wall_carrier_lineage_by_deposited_species: dict[str, Any] = {}
            for species, deposited_kg in wall_deposit_by_species.items():
                if float(deposited_kg) <= 1e-15:
                    continue
                record = carrier_authority_by_species.get(species)
                wall_carrier_authority_by_species[species] = (
                    copy.deepcopy(record)
                    if isinstance(record, Mapping)
                    else {
                        'species_id': species,
                        'authority_status': VAPOUR_CARRIER_AUTHORITY_MISSING,
                    }
                )
                wall_carrier_lineage_by_deposited_species[species] = species
            # Audit carriers are a typed channel, not a positive-mass projection.
            # Preserve exact zero-rate/refused/proven-zero keys so an upstream
            # refusal cannot disappear merely because no ledger debit followed.
            for species in sorted(
                set(evap_flux.species_kg_hr)
                | set(carrier_authority_by_species)
            ):
                record = carrier_authority_by_species.get(species)
                wall_carrier_authority_by_species.setdefault(
                    species,
                    (
                        copy.deepcopy(dict(record))
                        if isinstance(record, Mapping)
                        else {
                            'species_id': species,
                            'authority_status': VAPOUR_CARRIER_AUTHORITY_MISSING,
                        }
                    ),
                )
                wall_carrier_lineage_by_deposited_species.setdefault(
                    species,
                    species,
                )
            prior_carriers = self.last_sticking_alpha_provenance_notice.get(
                'vapour_carrier_authority_by_species',
                {},
            )
            if isinstance(prior_carriers, Mapping):
                for species, prior_record in prior_carriers.items():
                    if not isinstance(prior_record, Mapping):
                        continue
                    current_record = wall_carrier_authority_by_species.get(
                        str(species)
                    )
                    current_status = vapour_carrier_authority_status(
                        current_record,
                        expected_species_id=str(species),
                    )
                    prior_status = vapour_carrier_authority_status(
                        prior_record,
                        expected_species_id=str(species),
                    )
                    if (
                        current_record is None
                        or vapour_carrier_authority_severity(prior_status)
                        > vapour_carrier_authority_severity(current_status)
                    ):
                        wall_carrier_authority_by_species[str(species)] = (
                            copy.deepcopy(dict(prior_record))
                        )
            sticking_notice['vapour_carrier_authority_required'] = True
            sticking_notice['vapour_carrier_authority_by_species'] = (
                wall_carrier_authority_by_species
            )
            prior_lineage = self.last_sticking_alpha_provenance_notice.get(
                'vapour_carrier_lineage_by_deposited_species',
                {},
            )
            if isinstance(prior_lineage, Mapping):
                for product_species, carrier_species in prior_lineage.items():
                    product_key = str(product_species)
                    wall_carrier_lineage_by_deposited_species[product_key] = (
                        merge_vapour_carrier_lineage(
                            wall_carrier_lineage_by_deposited_species.get(
                                product_key
                            ),
                            carrier_species,
                        )
                    )
            sticking_notice['vapour_carrier_lineage_by_deposited_species'] = (
                wall_carrier_lineage_by_deposited_species
            )
            raw_extrapolations = self.last_sticking_alpha_provenance_notice.get(
                'wall_saturation_pressure_extrapolations_by_species', {}
            )
            # The shared telemetry map also carries status-bearing pO2-free
            # bounds so stage integration can consume them. Keep that distinct
            # from the public extrapolation collection.
            extrapolations: dict[str, Any] = {}
            if isinstance(raw_extrapolations, Mapping):
                for species, value in raw_extrapolations.items():
                    if not isinstance(value, Mapping):
                        continue
                    if value.get('authority_level') == 'extrapolated':
                        extrapolations[str(species)] = copy.deepcopy(dict(value))
                        continue
                    by_surface = {
                        str(surface): copy.deepcopy(dict(record))
                        for surface, record in value.items()
                        if isinstance(record, Mapping)
                        and record.get('authority_level') == 'extrapolated'
                    }
                    if by_surface:
                        extrapolations[str(species)] = by_surface
            if extrapolations:
                sticking_notice['wall_saturation_pressure_extrapolations_by_species'] = copy.deepcopy(extrapolations)
            transport_notices = self.last_sticking_alpha_provenance_notice.get(
                'evaporation_transport_notices_by_species', {}
            )
            if transport_notices:
                sticking_notice['evaporation_transport_notices_by_species'] = copy.deepcopy(transport_notices)
            prior_refusals = self.last_sticking_alpha_provenance_notice.get(
                'wall_saturation_pressure_refusals_by_species',
                {},
            )
            if isinstance(prior_refusals, Mapping):
                accumulated_refusals = copy.deepcopy(dict(prior_refusals))
                for species, by_segment in (
                    wall_saturation_pressure_refusals_by_species.items()
                ):
                    if not isinstance(by_segment, Mapping):
                        continue
                    accumulated_refusals.setdefault(str(species), {}).update(
                        copy.deepcopy(dict(by_segment))
                    )
                wall_saturation_pressure_refusals_by_species = accumulated_refusals
            for by_segment in wall_saturation_pressure_refusals_by_species.values():
                if not isinstance(by_segment, Mapping):
                    continue
                for record in by_segment.values():
                    if (
                        isinstance(record, dict)
                        and record.get('reason') == 'missing_reactivity_class'
                    ):
                        record['refusal_type'] = 'MissingReactivityClassRefusal'
            if wall_saturation_pressure_refusals_by_species:
                sticking_notice = dict(sticking_notice)
                sticking_notice['severity'] = 'warning'
                sticking_notice['authoritative_for_deposit_mass'] = False
                sticking_notice['deposit_output_status'] = 'status_bearing'
                sticking_notice[
                    'wall_saturation_pressure_refusals_by_species'
                ] = wall_saturation_pressure_refusals_by_species
            geometry_notice = dict(self.stage_area_geometry_provenance_notice)
            if geometry_notice:
                sticking_notice = dict(sticking_notice)
                sticking_notice['surface_geometry_provenance'] = geometry_notice
                sticking_notice['stage_area_geometry_provenance_notice'] = (
                    geometry_notice)
            alpha_extrapolation_warnings = (
                _alpha_s_extrapolation_warnings_from_provenance(
                    wall_sticking_alpha_provenance_by_species,
                )
            )
            if sticking_notice and alpha_extrapolation_warnings:
                sticking_notice = dict(sticking_notice)
                sticking_notice['alpha_s_extrapolation_warnings'] = (
                    alpha_extrapolation_warnings
                )
            if reactive_alkali:
                sticking_notice['reactive_alkali_silica_by_species'] = copy.deepcopy(reactive_alkali)
            self.last_sticking_alpha_provenance_notice = copy.deepcopy(sticking_notice)
            if sticking_notice and self.operating_history:
                self.operating_history[-1][
                    'wall_sticking_alpha_provenance_notice'
                ] = copy.deepcopy(sticking_notice)

            transport_notice: dict[str, Any] = {}
            if transport_parameter_notice_by_species:
                transport_notice = {
                    'severity': 'warning',
                    'code': 'transport_lennard_jones_proxy_rows',
                    'species': sorted(transport_parameter_notice_by_species),
                    'by_species': transport_parameter_notice_by_species,
                    'carrier_gas': self.carrier_gas,
                    'output_status': 'status_bearing',
                }
            self.last_transport_parameter_notice = copy.deepcopy(transport_notice)
            if transport_notice and self.operating_history:
                self.operating_history[-1][
                    'transport_parameter_notice'
                ] = copy.deepcopy(transport_notice)

            # Preserve the existing result/report field without an active regularizer.
            capture_notice = {}
            self.last_capture_budget_regularizer_notice = copy.deepcopy(
                capture_notice
            )
            # VR-11 / B3: fold stage-local efficiency pass-through outcomes into
            # condensation_refusals_by_species so B2 consumers can see them.
            for species, outcomes in efficiency_outcomes_by_species.items():
                if not outcomes:
                    continue
                refused_outcome = next(
                    (item for item in outcomes if item.get('status') == 'refused'),
                    None,
                )
                domain_outcome = _least_authoritative_wall_domain(outcomes)
                # Keep the local refusal in stage_outcomes without erasing
                # extrapolation evidence from the stages that did run.
                if domain_outcome is not None:
                    authority = condensation_authority_by_species.get(species)
                    if authority is not None:
                        authority.update({
                            'status': (
                                VAPOUR_CARRIER_AUTHORITY_MISSING
                                if authority['status'] == VAPOUR_CARRIER_AUTHORITY_MISSING
                                else VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING
                            ),
                            'authoritative_for_condensation': False,
                            'authority_level': domain_outcome.get(
                                'authority_level',
                                'extrapolated'
                                if domain_outcome.get('status') == 'extrapolated'
                                else 'status_bearing',
                            ),
                            'reason': (
                                domain_outcome.get(
                                    'wall_saturation_pressure_reason'
                                )
                                or domain_outcome['reason']
                            ),
                            'stage_outcomes': list(outcomes),
                        })
                        if domain_outcome.get('valid_range_K') is not None:
                            authority['valid_range_K'] = domain_outcome['valid_range_K']
                        notices_by_stage = [
                            {
                                'stage_number': item.get('stage_number'),
                                'notice': copy.deepcopy(dict(notice)),
                            }
                            for item in outcomes
                            for notice in item.get(
                                'wall_saturation_pressure_notices', (),
                            )
                            if isinstance(notice, Mapping)
                        ]
                        if notices_by_stage:
                            authority['wall_saturation_pressure_notices'] = (
                                notices_by_stage
                            )
                if species in condensation_refusals_by_species:
                    existing = condensation_refusals_by_species[species]
                    if isinstance(existing, dict):
                        existing = dict(existing)
                        stage_list = list(existing.get('stage_outcomes') or [])
                        stage_list.extend(outcomes)
                        existing['stage_outcomes'] = stage_list
                        condensation_refusals_by_species[species] = existing
                    continue
                primary = refused_outcome or domain_outcome or outcomes[0]
                condensation_refusals_by_species[species] = {
                    'status': primary['status'],
                    'reason': str(primary.get('reason') or 'condensation_efficiency_zero'),
                    'output_status': 'refused' if refused_outcome else 'status_bearing',
                    'stage_outcomes': list(outcomes),
                }

            # A wall can evaluate the pO2-free bound before any stage accepts
            # capture (for example, a downstream area refusal). Preserve that
            # resolver authority on the route result instead of losing it with
            # the wall-pressure telemetry map.
            for key, notice in antoine_extrapolations.items():
                if (
                    not isinstance(notice, Mapping)
                    or notice.get('reason') != 'wall_pO2_unknown_pO2_free_route_used'
                ):
                    continue
                species = str(key).split('#', 1)[0]
                authority = condensation_authority_by_species.get(species)
                if authority is None or authority.get('authority_level') == 'extrapolated':
                    continue
                authority.update({
                    'status': (
                        VAPOUR_CARRIER_AUTHORITY_MISSING
                        if authority.get('status') == VAPOUR_CARRIER_AUTHORITY_MISSING
                        else VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING
                    ),
                    'authoritative_for_condensation': False,
                    'authority_level': 'status_bearing',
                    'reason': 'wall_pO2_unknown_pO2_free_route_used',
                    'wall_saturation_pressure_notice': copy.deepcopy(dict(notice)),
                })

            for species, authority in condensation_authority_by_species.items():
                input_mass = max(
                    0.0, float(evap_flux.species_kg_hr.get(species, 0.0) or 0.0)
                )
                remaining_mass = max(
                    0.0, float(remaining_by_species.get(species, input_mass) or 0.0)
                )
                retained_source_mass = max(
                    0.0,
                    float(
                        retained_in_source_by_species.get(species, 0.0) or 0.0
                    ),
                )
                stage_condensed_mass = sum(
                    max(0.0, float(by_species.get(species, 0.0) or 0.0))
                    for by_species in condensed_by_stage_species.values()
                )
                wall_deposit_mass = max(
                    0.0,
                    float(wall_deposit_by_species.get(species, 0.0) or 0.0),
                )
                condensed_mass = stage_condensed_mass + wall_deposit_mass
                authority.update({
                    'input_mass_kg_hr': input_mass,
                    'remaining_mass_kg_hr': remaining_mass,
                    'retained_in_source_mass_kg_hr': retained_source_mass,
                    'stage_condensed_mass_kg_hr': stage_condensed_mass,
                    'wall_deposit_mass_kg_hr': wall_deposit_mass,
                    'condensed_mass_kg_hr': condensed_mass,
                    'mass_closure_error_kg_hr': abs(
                        input_mass
                        - remaining_mass
                        - retained_source_mass
                        - condensed_mass
                    ),
                    'authoritative_for_terminal_offgas': (
                        False
                        if retained_source_mass > 1e-15
                        else carrier_authority_status_by_species[species] == VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE
                        if species in cleanup_offgas_authorization
                        else authority['authoritative_for_condensation']
                        if remaining_mass > 1e-15
                        else None
                    ),
                })
                status = str(authority.get('status', ''))
                if status not in {
                    VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING,
                    VAPOUR_CARRIER_AUTHORITY_MISSING,
                }:
                    continue
                existing = dict(
                    condensation_refusals_by_species.get(species, {}) or {}
                )
                if not existing:
                    existing = {
                        'status': 'status_bearing',
                        'reason': (
                            'upstream_vapour_carrier_authority_missing'
                            if status == VAPOUR_CARRIER_AUTHORITY_MISSING
                            else 'upstream_vapour_carrier_non_authoritative'
                        ),
                        'output_status': 'status_bearing',
                    }
                existing.update({
                    'upstream_authority_status': status,
                    'authoritative_for_condensation': False,
                    'authoritative_for_terminal_offgas': (
                        False if remaining_mass > 1e-15 else None
                    ),
                    'input_mass_kg_hr': input_mass,
                    'remaining_mass_kg_hr': remaining_mass,
                    'condensed_mass_kg_hr': condensed_mass,
                    'mass_closure_error_kg_hr': authority[
                        'mass_closure_error_kg_hr'
                    ],
                    'carrier_authority': copy.deepcopy(
                        authority.get('carrier_authority', {})
                    ),
                })
                condensation_refusals_by_species[species] = existing

            self.last_condensation_refusals_by_species = copy.deepcopy(
                condensation_refusals_by_species
            )
            self.last_condensation_authority_by_species = copy.deepcopy(
                condensation_authority_by_species
            )
            if self.operating_history:
                self.operating_history[-1]['wall_reaction_booking_by_species'] = (
                    copy.deepcopy(wall_reaction_bookings)
                )
                self.operating_history[-1][
                    'wall_deposition_rate_shadow_candidate'
                ] = copy.deepcopy(
                    self.last_wall_deposition_rate_shadow_candidate
                )
                if condensation_refusals_by_species:
                    self.operating_history[-1][
                        'condensation_refusals_by_species'
                    ] = copy.deepcopy(condensation_refusals_by_species)

        return CondensationRouteResult(
            stage3_reactive_alkali_by_species=reactive_alkali,
            wall_reaction_booking_by_species=copy.deepcopy(wall_reaction_bookings),
            remaining_by_species=copy.deepcopy(remaining_by_species),
            retained_in_source_by_species=copy.deepcopy(
                retained_in_source_by_species
            ),
            condensed_by_stage_species=copy.deepcopy(
                condensed_by_stage_species
            ),
            capture_kg_by_stage_identity=copy.deepcopy(
                capture_kg_by_stage_identity
            ),
            wall_deposit_by_species=copy.deepcopy(wall_deposit_by_species),
            wall_deposit_by_segment_species=copy.deepcopy(
                wall_deposit_by_segment_species
            ),
            wall_deposit_fraction_by_species=copy.deepcopy(
                wall_deposit_fraction_by_species
            ),
            wall_deposit_account_fractions_by_species=(
                copy.deepcopy(wall_deposit_account_fractions_by_species)),
            wall_route_species_order=_wall_route_species_order(
                evap_flux.species_kg_hr.keys()
            ),
            wall_alkali_binding_diagnostic_state_by_segment=copy.deepcopy(
                self.wall_alkali_binding_diagnostic_state_by_account
            ),
            impurity_by_stage_species=copy.deepcopy(
                impurity_by_stage_species
            ),
            antoine_extrapolations=copy.deepcopy(antoine_extrapolations),
            antoine_extrapolation_warnings=tuple(
                antoine_extrapolation_warnings),
            cold_spot_warnings=copy.deepcopy(cold_spot_warnings),
            knudsen_regime_diagnostic=copy.deepcopy(knudsen_diagnostic),
            sticking_alpha_provenance_notice=copy.deepcopy(sticking_notice),
            transport_parameter_notice=copy.deepcopy(transport_notice),
            capture_budget_regularizer_notice=copy.deepcopy(capture_notice),
            condensation_refusals_by_species=(
                copy.deepcopy(condensation_refusals_by_species)),
            carrier_authority_by_species=copy.deepcopy(
                carrier_authority_by_species
            ),
            condensation_authority_by_species=(
                copy.deepcopy(condensation_authority_by_species)),
            stage_area_geometry_provenance_notice=copy.deepcopy(
                geometry_notice
            ),
            cartridge_capture_by_species=copy.deepcopy(
                cartridge_capture_by_species
            ),
        )

    def adjust_c2a_pressure_setpoint(
        self,
        *,
        requested_p_total_mbar: float,
        pO2_mbar: float,
        gas_temperature_C: float,
        pipe_diameter_m: float,
        pN2_min_mbar: float,
        pN2_max_mbar: float,
        carrier_gas: str,
        pressure_margin_fraction: float = 0.01,
    ) -> dict[str, Any]:
        """Repair a stranded C2A pressure setpoint or retain typed refusal."""

        band_min = float(pN2_min_mbar)
        band_max = float(pN2_max_mbar)
        if (
                not math.isfinite(band_min)
                or not math.isfinite(band_max)
                or band_min <= 0.0
                or band_max < band_min
        ):
            raise ValueError('C2A pN2 operating band is empty or invalid')
        current = knudsen_regime_diagnostic(
            overhead_pressure_mbar=requested_p_total_mbar,
            gas_temperature_C=gas_temperature_C,
            pipe_diameter_m=pipe_diameter_m,
            pipe_segments=self.active_pipe_segments,
            carrier_gas=carrier_gas,
        )
        if current.get('regime') != KnudsenRegime.FREE_MOLECULAR.value:
            self.last_knudsen_pressure_adjustment = {}
            return {}

        basis = minimum_pressure_mbar_for_knudsen(
            gas_temperature_C=gas_temperature_C,
            pipe_diameter_m=pipe_diameter_m,
            pipe_segments=self.active_pipe_segments,
            carrier_gas=carrier_gas,
        )
        pO2 = max(0.0, float(pO2_mbar))
        minimum_total_with_margin_mbar = (
            float(basis['minimum_pressure_mbar'])
            * (1.0 + float(pressure_margin_fraction))
        )
        applied_pN2_mbar = max(
            band_min,
            minimum_total_with_margin_mbar - pO2,
        )
        diagnostic = {
            'status': 'applied',
            'reason': 'c2a_knudsen_pressure_floor',
            'requested_p_total_mbar': float(requested_p_total_mbar),
            'requested_pN2_mbar': max(
                0.0,
                float(requested_p_total_mbar) - pO2,
            ),
            'pO2_mbar': pO2,
            'physical_pN2_band_mbar': [
                band_min,
                band_max,
            ],
            'pressure_margin_fraction': float(pressure_margin_fraction),
            **basis,
        }
        if applied_pN2_mbar > band_max:
            diagnostic.update({
                'status': 'warning',
                'reason': 'c2a_knudsen_pressure_window_continuous_transport',
                'required_pN2_mbar': applied_pN2_mbar,
                'band_max_pN2_mbar': band_max,
                'band_max_p_total_mbar': pO2 + band_max,
            })
            self.last_knudsen_pressure_adjustment = dict(diagnostic)
            return diagnostic

        diagnostic.update({
            'applied_pN2_mbar': applied_pN2_mbar,
            'applied_p_total_mbar': pO2 + applied_pN2_mbar,
        })
        self.last_knudsen_pressure_adjustment = dict(diagnostic)
        return diagnostic

    def _current_knudsen_diagnostic(self) -> dict[str, Any]:
        diagnostic = knudsen_regime_diagnostic(
            overhead_pressure_mbar=self.overhead_pressure_mbar,
            gas_temperature_C=self.gas_temperature_C,
            pipe_diameter_m=self.pipe_diameter_m,
            pipe_segments=self.active_pipe_segments,
            regime_factor=self.regime_factor,
            carrier_gas=self.carrier_gas,
        )
        diagnostic['stage_area_m2_by_stage'] = dict(self.stage_area_m2_by_stage)
        diagnostic['stage_area_geometry_provenance_notice'] = dict(
            self.stage_area_geometry_provenance_notice)
        if self._knudsen_policy_configured:
            if not self._viscous_flow_required:
                relaxed = dict(diagnostic)
                relaxed['status'] = 'ok'
                relaxed['reason'] = ''
                relaxed['warnings'] = []
                relaxed['viscous_flow_required'] = False
                return relaxed
            diagnostic['viscous_flow_required'] = True
            if self.last_knudsen_pressure_adjustment:
                diagnostic['pressure_adjustment'] = dict(
                    self.last_knudsen_pressure_adjustment
                )
            return diagnostic
        unconfigured = dict(diagnostic)
        unconfigured['status'] = 'refused'
        unconfigured['reason'] = 'knudsen_policy_unconfigured'
        unconfigured['reason_refused'] = 'knudsen_policy_unconfigured'
        unconfigured['message'] = (
            'Knudsen pressure policy is unconfigured; condensation routing '
            'refused.'
        )
        return unconfigured

    def _enforce_knudsen_regime(self) -> dict[str, Any]:
        diagnostic = self._current_knudsen_diagnostic()
        self.last_knudsen_regime_diagnostic = copy.deepcopy(diagnostic)
        if diagnostic.get('status') == 'refused':
            raise KnudsenRegimeRefusal(diagnostic)
        warnings = tuple(diagnostic.get('warnings', ()))
        if warnings and self.operating_history:
            self.operating_history[-1]['knudsen_warnings'] = warnings
            self.operating_history[-1]['knudsen_regime_diagnostic'] = (
                copy.deepcopy(diagnostic)
            )
        return copy.deepcopy(diagnostic)

    def _wall_deposit_candidate_kg(
        self,
        *,
        species: str,
        rate_kg_hr: float,
        T_cond_C: float,
        melt_temperature_C: float,
        antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
        antoine_extrapolation_warnings: list[str] | None = None,
    ) -> float | Mapping[str, Any]:
        if (
            antoine_extrapolations is not None
            or antoine_extrapolation_warnings is not None
        ):
            _record_wall_surface_antoine_telemetry(
                species,
                self.wall_temperature_C,
                vapor_pressure_data=self.vapor_pressure_data,
                antoine_extrapolations=antoine_extrapolations,
                antoine_extrapolation_warnings=(
                    antoine_extrapolation_warnings),
            )
        token = _with_antoine_telemetry_context(
            antoine_extrapolations,
            antoine_extrapolation_warnings,
        )
        try:
            return query_wall_deposit_candidate_kg(
                self,
                species=species,
                rate_kg_hr=rate_kg_hr,
                T_cond_C=T_cond_C,
                melt_temperature_C=melt_temperature_C,
                antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            )
        finally:
            _reset_antoine_telemetry_context(token)

    def _wall_deposit_candidates_by_segment_kg(
        self,
        *,
        species: str,
        rate_kg_hr: float,
        T_cond_C: float,
        melt_temperature_C: float,
        supply_by_segment_kg: Mapping[str, float],
        antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
        antoine_extrapolation_warnings: list[str] | None = None,
    ) -> Dict[str, float]:
        if (
            antoine_extrapolations is not None
            or antoine_extrapolation_warnings is not None
        ):
            for segment in self._mixed_temperature_wall_candidate_segments(
                species,
            ):
                if segment.name in self.wall_temperature_input_refusals:
                    continue
                _record_wall_surface_antoine_telemetry(
                    species,
                    segment.wall_temperature_C,
                    vapor_pressure_data=self.vapor_pressure_data,
                    antoine_extrapolations=antoine_extrapolations,
                    antoine_extrapolation_warnings=(
                        antoine_extrapolation_warnings),
                )
        token = _with_antoine_telemetry_context(
            antoine_extrapolations,
            antoine_extrapolation_warnings,
        )
        try:
            return query_wall_deposit_candidates_by_segment_kg(
                self,
                species=species,
                rate_kg_hr=rate_kg_hr,
                T_cond_C=T_cond_C,
                melt_temperature_C=melt_temperature_C,
                supply_by_segment_kg=supply_by_segment_kg,
                antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            )
        finally:
            _reset_antoine_telemetry_context(token)


    def _mixed_temperature_wall_candidate_segments(
        self,
        species: str,
    ) -> list[PipeSegment]:
        if self.lab_geometry is not None:
            return list(self.active_pipe_segments)
        target_stage_number = active_collector_stage_number(
            species, [stage.stage_number for stage in self.train.active_stages])
        if target_stage_number is None:
            return []
        segments: list[PipeSegment] = []
        for segment in self.active_pipe_segments:
            downstream_number = _segment_stage_number(segment.downstream_stage)
            if downstream_number is None:
                continue
            if downstream_number <= target_stage_number:
                segments.append(segment)
        return segments

    def _wall_deposit_candidate_for_surface_kg(
        self,
        *,
        species: str,
        rate_kg_hr: float,
        T_cond_C: float,
        melt_temperature_C: float,
        wall_temperature_C: float,
        surface_area_m2: float,
        antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
        antoine_extrapolation_warnings: list[str] | None = None,
    ) -> float | Mapping[str, Any]:
        if (
            antoine_extrapolations is not None
            or antoine_extrapolation_warnings is not None
        ):
            _record_wall_surface_antoine_telemetry(
                species,
                wall_temperature_C,
                vapor_pressure_data=self.vapor_pressure_data,
                antoine_extrapolations=antoine_extrapolations,
                antoine_extrapolation_warnings=(
                    antoine_extrapolation_warnings),
            )
        token = _with_antoine_telemetry_context(
            antoine_extrapolations,
            antoine_extrapolation_warnings,
        )
        try:
            return query_wall_deposit_candidate_for_surface_kg(
                self,
                species=species,
                rate_kg_hr=rate_kg_hr,
                T_cond_C=T_cond_C,
                melt_temperature_C=melt_temperature_C,
                wall_temperature_C=wall_temperature_C,
                surface_area_m2=surface_area_m2,
                antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            )
        finally:
            _reset_antoine_telemetry_context(token)


    def _stage3_alkali_reaction(
        self, species: str, stage: CondensationStage, melt: MeltState,
        evap_flux: EvaporationFlux,
        *,
        flowing_pressure_pa: float | None,
        stream_po2_bar: float | None = None,
    ) -> dict[str, Any]:
        from simulator.chemistry.ellingham_thermo import (
            ellingham_delta_g_kj_per_mol_o2, ellingham_authority_limit,
            _na_activity_reference_standard_delta_g_kj_per_mol_o2,
        )
        from simulator.chemistry.melt_activity import (
            melt_oxide_activity,
        )

        temperature_K = _stage_midpoint_temperature_K(stage)
        oxide = {'Na': 'Na2O', 'K': 'K2O'}[species]
        # Prospective oxide-equivalent surface mixture: existing cartridge
        # product plus this incoming parcel after 2 SiO -> Si + SiO2 and
        # 2 M -> M2O. Structural silica has no ledger mass; its unknown
        # amount is not invented as an activity dilution term. The existing
        # gamma*X model is an uncertified, temperature-flagged estimate here.
        product_mol = {
            sp: kg / resolve_species_formula(sp, self.species_formula_registry).molar_mass_kg_per_mol()
            for sp, kg in stage.collected_kg.items()
            if sp in ('SiO2', 'Na2O', 'K2O') and kg > 0.0
        }
        for vapor, product in (('SiO', 'SiO2'), ('Na', 'Na2O'), ('K', 'K2O')):
            mol = evap_flux.species_kg_hr.get(vapor, 0.0) / resolve_species_formula(
                vapor, self.species_formula_registry).molar_mass_kg_per_mol()
            product_mol[product] = product_mol.get(product, 0.0) + 0.5 * mol
        activity = melt_oxide_activity(oxide, product_mol, temperature_K=temperature_K)
        if activity is None:
            raise DepositionInputRefusal('stage3_product_activity', product_mol,
                                         'silicate product composition required')
        a_oxide = activity.thermodynamic_parent_activity()
        if stream_po2_bar is None:
            raise DepositionInputRefusal(
                'stage3_stream_pO2_bar', None,
                'Dalton O2 partial pressure is unavailable',
            )
        try:
            pressure_pa = _finite_nonnegative_value(
                flowing_pressure_pa,
                label=f'{species} partial pressure',
            )
            po2_bar = _finite_nonnegative_value(
                stream_po2_bar,
                label='stream Dalton pO2_bar',
            )
        except ValueError as exc:
            raise DepositionInputRefusal('stage3_reaction_gas', species, str(exc)) from exc
        # This stream Dalton partial already includes committed overhead O2;
        # the headspace ledger represents the same inventory and is not added.
        # Ellingham basis: 4 M(g) + O2 -> 2 M2O, standard pressure 1 bar.
        # ln(Q/K) = 2 ln(a_M2O) - 4 ln(p_M/bar) - ln(pO2/bar)
        #             + dG°/(R T). All log arguments are dimensionless;
        # dG(kJ/mol)*1000/(R[J/mol/K]*T[K]) is dimensionless. Q<K favours
        # uptake; exact zero pO2 or alkali pressure cannot drive this sink.
        # Match Na's pure-liquid activity reference through its existing
        # thermochemistry owner; K's missing liquid reference is flagged below.
        log_q_over_k = None
        if po2_bar > 0.0 and pressure_pa > 0.0 and a_oxide > 0.0:
            log_q_over_k = (
                2.0 * math.log(a_oxide) - 4.0 * math.log(pressure_pa / PA_PER_BAR)
                - math.log(po2_bar)
                + (_na_activity_reference_standard_delta_g_kj_per_mol_o2(temperature_K)
                   if species == 'Na' else ellingham_delta_g_kj_per_mol_o2(species, temperature_K))
                * 1000.0 / (GAS_CONSTANT_J_MOL_K * temperature_K))
        return {
            'favoured': (log_q_over_k < 0.0 if log_q_over_k is not None
                         else po2_bar > 0.0 and pressure_pa > 0.0 and a_oxide == 0.0),
            'log_Q_over_K': log_q_over_k, 'temperature_K': temperature_K,
            'alkali_pressure_pa': pressure_pa, 'pO2_bar': po2_bar,
            'pO2_source': 'stream_dalton_o2_partial',
            **({'reference_state_notice': {
                'status': 'authority_extrapolated',
                'message': 'reference-state mismatch: pure-liquid KO0.5 activity vs crystalline K2O dG; no K2O fusion data; authority extrapolated',
            }} if species == 'K' else {}),
            'oxide_species': oxide, 'oxide_activity': a_oxide,
            'activity_model': activity.activity_model,
            'activity_authority_status': activity.authority_status,
            'activity_valid_range_K': activity.valid_range_K,
            'activity_evidence_tier': activity.evidence_tier,
            'activity_basis': 'prospective_parcel_plus_collected_product',
            'activity_warning': activity.warning,
            'thermochemistry_limit': ellingham_authority_limit(
                temperature_K, species=species, consumer='stage3_alkali_silica'),
            'notice': 'reactive alkali-silica uptake; reaction probability uncertified (existing Na/K sticking alpha used)',
            'silica_partner': 'structural substrate/deposit; no SiO2 ledger debit',
            'output_status': 'status_bearing',
            'uptake_mol': 0.0, 'oxygen_debit_mol': 0.0,
            'oxidant_limited': False,
        }

    def _alkali_cartridge_vapour_capture(
        self,
        *,
        stage: CondensationStage,
        species: str,
        supply_kg_hr: float,
        p_local_pa: float | None,
        stage_ntu: float,
        gas_inlet_K: float,
        total_molar_flow_mol_s: float,
        total_pressure_pa: float,
        antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None,
        antoine_extrapolation_warnings: list[str] | None,
        efficiency_outcomes: list[dict[str, Any]] | None,
        wall_pO2_Pa: float | None = None,
    ) -> tuple[float, dict[str, Any]]:
        """Vapour e-NTU on the freeze-out cartridge, plus an aerosol flag.

        The booked eta is still the vapour term here. ``route`` adds
        impaction only to the fogged equilibrium remainder.
        """

        def _zero(reason: str, **detail: Any) -> tuple[float, dict[str, Any]]:
            record = {
                'f_eq': 0.0,
                'ntu_heat': None,
                'ntu_mass': 0.0,
                'p_sat_pa': None,
                'p_local_pa': p_local_pa,
                'eta_vapour': 0.0,
                'eta_aerosol': None,
                'eta': 0.0,
                'supply_kg_hr': float(supply_kg_hr),
                'notices': (reason,),
                'lewis_notice': None,
            }
            record.update(detail)
            if efficiency_outcomes is not None:
                efficiency_outcomes.append({
                    'status': 'pass_through',
                    'reason': reason,
                    'output_status': 'status_bearing',
                    'species': species,
                    'stage_number': int(stage.stage_number),
                    'sub_order': int(stage.sub_order),
                    'eta': 0.0,
                })
            return 0.0, record

        if p_local_pa is None:
            raise DepositionInputRefusal(
                'flowing_pressure_pa',
                None,
                'stage inlet partial pressure is required',
            )
        p_local = _deposition_finite_scalar('flowing_pressure_pa', p_local_pa)
        if p_local < 0.0:
            raise DepositionInputRefusal(
                'flowing_pressure_pa', p_local, 'must be nonnegative',
            )
        if p_local == 0.0:
            return _zero('nonpositive_local_pressure', p_local_pa=0.0)
        area_m2 = self._stage_area_m2_for_stage(stage)
        if area_m2 is None:
            raise DepositionInputRefusal(
                'k_stage4b', None, 'cartridge capture area is required',
            )
        if area_m2 == 0.0:
            return _zero('no_configured_capture_area')
        wall_K = _stage_midpoint_temperature_K(stage)
        # Same wall-saturation owner as the HKL stages. A refusal there
        # raises, and route() keeps the parcel in the flow. Na's solid
        # branch is inside that owner. Do not open a second Antoine path
        # that would capture after the owner has refused.
        saturation_diagnostic: dict[str, Any] = {}
        _wall_deposition_driving_pressure_pa(
            species,
            p_local,
            wall_K,
            vapor_pressure_data=self.vapor_pressure_data,
            antoine_extrapolations=antoine_extrapolations,
            antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            diagnostic_out=saturation_diagnostic,
            wall_pO2_Pa=wall_pO2_Pa,
        )
        if saturation_diagnostic.get('wall_saturation_pressure_refused'):
            raise WallSaturationPressureRefusal(
                species,
                wall_K,
                saturation_diagnostic.get(
                    'wall_saturation_pressure_refusal_reason',
                    'saturation_pressure_unavailable',
                ),
            )
        p_sat = saturation_diagnostic.get('wall_saturation_pressure_pa')
        if p_sat is None or not math.isfinite(float(p_sat)):
            raise DepositionInputRefusal(
                'saturation_pressure_pa',
                p_sat,
                'no saturation pressure for this species',
            )
        notices: list[str] = []
        if species == 'K':
            row = _species_vapor_data(
                species, vapor_pressure_data=self.vapor_pressure_data,
            )
            block = row.get('pure_component_saturation') if isinstance(row, Mapping) else None
            if not isinstance(block, Mapping):
                # d-019: no K solid branch exists. The liquid Antoine,
                # already extrapolated by ``_antoine_psat_pa``, is the
                # prediction. Do not invent a fusion correction.
                notices.append('no_solid_branch_predict_and_flag')
        f_eq = equilibrium_capture_fraction(float(p_sat), p_local)
        lewis_notice = None
        ntu_mass = 0.0
        heat_ntu = float(stage_ntu)
        if heat_ntu > 0.0:
            film_K = _stage_film_temperature_K(gas_inlet_K, wall_K)
            lewis, lewis_notice = _carrier_self_lewis_number(
                _canonical_carrier_gas_key(self.carrier_gas),
                film_K,
                total_pressure_pa,
            )
            if not math.isfinite(lewis) or lewis <= 0.0:
                raise DepositionInputRefusal(
                    'lewis_number', lewis, 'must be positive',
                )
            ntu_mass = heat_ntu / (lewis ** (2.0 / 3.0))
        eta_vapour = vapour_entu_capture_fraction(f_eq, ntu_mass)
        eta_aerosol, aerosol_notices = _cartridge_aerosol_efficiency_or_notice(
            self.alkali_cartridge_geometry,
            gas_inlet_K=gas_inlet_K,
            wall_K=wall_K,
            total_molar_flow_mol_s=total_molar_flow_mol_s,
            total_pressure_pa=total_pressure_pa,
            pipe_diameter_m=self.pipe_diameter_m,
            carrier_gas=self.carrier_gas,
        )
        notices.extend(aerosol_notices)
        record = {
            'f_eq': f_eq,
            'ntu_heat': heat_ntu,
            'ntu_mass': ntu_mass,
            'p_sat_pa': float(p_sat),
            'p_local_pa': p_local,
            'eta_vapour': eta_vapour,
            'eta_aerosol': eta_aerosol,
            'eta': eta_vapour,
            'supply_kg_hr': float(supply_kg_hr),
            'notices': tuple(notices),
            'lewis_notice': lewis_notice,
        }
        return eta_vapour, record

    def _condensation_efficiency(
        self,
        *,
        stage: CondensationStage,
        species: str,
        T_cond_C: float,
        residence_s: float,
        available_kg: float,
        alpha_s_value: float,
        inlet_partial_pressure_pa: float | None = None,
        alpha_record: MutableMapping[str, Any] | None = None,
        antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
        antoine_extrapolation_warnings: list[str] | None = None,
        efficiency_outcomes: list[dict[str, Any]] | None = None,
        reactive_alkali_silica: bool = False,
        flowing_pressure_pa: float | None = None,
        bulk_gas_inlet_K: float | None = None,
        wall_pO2_Pa: float | None = None,
    ) -> float:
        """Equilibrium-capped kinetic capture integrated over the stage band."""

        band_notices: list[dict[str, Any]] = []

        def _band_wall_authority_fields() -> dict[str, Any]:
            least_authoritative = _least_authoritative_wall_domain(
                band_notices,
            )
            if least_authoritative is None:
                return {}
            return {
                'authority_level': least_authoritative['authority_level'],
                'wall_saturation_pressure_reason': str(
                    least_authoritative.get('reason')
                    or 'wall_saturation_pressure_non_authoritative'
                ),
                'valid_range_K': copy.deepcopy(
                    least_authoritative.get('valid_range_K')
                ),
                'wall_saturation_pressure_notices': copy.deepcopy(
                    band_notices
                ),
            }

        def _mint_zero(reason: str, **detail: Any) -> float:
            if efficiency_outcomes is not None:
                efficiency_outcomes.append({
                    'status': 'pass_through',
                    'reason': reason,
                    'output_status': 'status_bearing',
                    'species': species,
                    'stage_number': int(stage.stage_number),
                    'T_cond_C': float(T_cond_C),
                    'eta': 0.0,
                    **_band_wall_authority_fields(),
                    **detail,
                })
            return 0.0

        if not math.isfinite(float(residence_s)):
            raise ValueError('residence_s must be finite')
        if not math.isfinite(float(alpha_s_value)):
            raise ValueError('alpha_s_value must be finite')
        if residence_s < 0.0 or not 0.0 <= alpha_s_value <= 1.0:
            raise DepositionInputRefusal(
                'stage_capture', (residence_s, alpha_s_value),
                'residence and sticking must be within physical bounds',
            )
        alpha_spec = (
            alpha_record.get('alpha_s_coefficient_spec')
            if isinstance(alpha_record, Mapping)
            else None
        )
        if residence_s == 0.0 or (
            alpha_s_value == 0.0 and not isinstance(alpha_spec, Mapping)
        ):
            return _mint_zero('zero_residence_or_alpha',
                              residence_s=residence_s, alpha_s_value=alpha_s_value)
        available_kg = _deposition_finite_scalar('available_kg', available_kg)
        if available_kg < 0.0:
            raise DepositionInputRefusal('available_kg', available_kg, 'must be nonnegative')
        if available_kg == 0.0:
            return _mint_zero('no_available_mass')
        p_in = _deposition_finite_scalar(
            'flowing_pressure_pa',
            flowing_pressure_pa if reactive_alkali_silica
            else (
                inlet_partial_pressure_pa
                if inlet_partial_pressure_pa is not None
                else self.wall_species_partial_pressures_pa.get(species)
            ),
        )
        if p_in < 0.0:
            raise DepositionInputRefusal('flowing_pressure_pa', p_in, 'must be nonnegative')
        if p_in == 0.0:
            return _mint_zero('nonpositive_local_pressure', P_local_pa=p_in)
        area = self._stage_area_m2_for_stage(stage)
        if area is None and (
            self.lab_geometry is not None
            or (stage.stage_number in (0, 5, 6) and not stage.target_species)
        ):
            return _mint_zero(
                'no_capture_surface_in_train_topology',
                applicability_evidence={'stage_number': stage.stage_number,
                                        'target_species': list(stage.target_species),
                                        'configured_capture_surface': False},
            )
        if area is None:
            raise DepositionInputRefusal('stage_area_m2', None, 'collector area is required')
        if area == 0.0:
            return _mint_zero('no_configured_capture_area')

        lo_C, hi_C = _ordered_stage_band_C(stage)
        width_C = hi_C - lo_C
        sample_count = 1 if width_C == 0.0 else HKL_BAND_SAMPLES
        reactive_backstop_authorized = _reactive_product_backstop_authorized(species)
        stable_product_backstop_authorized = (
            _stable_condensation_product_backstop_authorized(species)
        )
        notices = antoine_extrapolations if antoine_extrapolations is not None else {}
        # Gas-side length: a configured stage hydraulic diameter, else the
        # throat diameter. Parallel plates of gap g have Dh = 4*A/P = 2*g.
        # The Stage-1 collector is a 10 mm gap, so Dh = 0.020 m.
        # k_g [m/s] = Sh * D_AB [m2/s] / Dh [m]. The molar coefficient per
        # pascal is k_g / (R * T_gas) [mol/(m2*s*Pa)]. Sherwood is 3.66 at
        # radial stir 1. This length is not written onto duct inner_diameter_m,
        # so throat Poiseuille flow stays on the ~0.12 m throat.
        gas_side_length_m = self._hydraulic_diameter_m_for_stage_number(
            stage.stage_number)
        # This stage's bulk inlet. route() passes the energy-balance inlet.
        # A direct caller omits it and keeps the configured train inlet.
        if bulk_gas_inlet_K is None:
            T_gas_K = float(self.gas_temperature_C) + CELSIUS_TO_KELVIN_OFFSET
        else:
            T_gas_K = _deposition_finite_scalar('T_gas_K', bulk_gas_inlet_K)
            if T_gas_K <= 0.0:
                raise DepositionInputRefusal(
                    'T_gas_K', T_gas_K, 'must be above absolute zero',
                )
        overhead_pressure_pa = float(self.overhead_pressure_mbar) * 100.0
        band_flux_sum = 0.0
        active_temperature_samples = 0
        positive_driving_samples = 0
        strip_conductance_and_saturation: list[tuple[float, float]] = []
        for sample in range(sample_count):
            sample_T_C = (
                lo_C if width_C == 0.0
                else lo_C + width_C * (sample + 0.5) / HKL_BAND_SAMPLES
            )
            # SiO above its declared reactive-product cutoff has no supported
            # wall product to capture. That sample is established pass-through;
            # the inclusive boundary sample at T_cond_C still uses the product
            # backstop. Other missing saturation data remains a typed refusal.
            if reactive_backstop_authorized and sample_T_C > T_cond_C:
                continue
            active_temperature_samples += 1
            sample_T_K = sample_T_C + CELSIUS_TO_KELVIN_OFFSET
            if sample_T_K <= 0.0:
                raise DepositionInputRefusal(
                    'T_surface_K', sample_T_K, 'must be above absolute zero',
                )
            sample_alpha_s = alpha_s_value
            if isinstance(alpha_spec, Mapping):
                alpha_context: dict[str, Any] = {'coefficient_spec': alpha_spec}
                sample_alpha_s = _condensation_alpha_s(
                    species, sample_T_K, alpha_context,
                )
            if sample_alpha_s == 0.0:
                continue

            diagnostic: dict[str, Any] = {}
            # D_AB at the film temperature. HKL and the R*T denominator
            # stay at T_gas_K. See _stage_film_temperature_K.
            film_T_K = _stage_film_temperature_K(T_gas_K, sample_T_K)
            pressure_options = dict(
                vapor_pressure_data=self.vapor_pressure_data,
                equilibrium_pressure_pa=(
                    0.0 if reactive_alkali_silica else None
                ),
                reactive_product_backstop=reactive_product_backstop_enabled(
                    species, sample_T_C, T_cond_C
                ),
                stable_condensation_product_backstop=(
                    stable_product_backstop_authorized
                ),
                antoine_extrapolations=notices,
                antoine_extrapolation_warnings=antoine_extrapolation_warnings,
                diagnostic_out=diagnostic,
                wall_pO2_Pa=wall_pO2_Pa,
            )
            try:
                flux = _series_resistance_deposition_flux_mol_m2_s(
                    species, p_in, sample_T_K, sample_alpha_s,
                    pipe_diameter_m=gas_side_length_m,
                    stir_factor=self.stir_factor,
                    radial_stir_factor=self.radial_stir_factor,
                    regime_factor=self.regime_factor,
                    T_gas_K=T_gas_K,
                    overhead_pressure_pa=overhead_pressure_pa,
                    carrier_gas=self.carrier_gas,
                    diffusivity_temperature_K=film_T_K,
                    **pressure_options,
                )
            except WallSaturationPressureRefusal:
                if not diagnostic.get('wall_saturation_pressure_refused'):
                    raise
                flux = None
            if diagnostic.get('wall_saturation_pressure_refused'):
                raise WallSaturationPressureRefusal(
                    species, sample_T_K,
                    diagnostic.get(
                        'wall_saturation_pressure_refusal_reason',
                        'saturation_pressure_unavailable',
                    ),
                )
            wall_notice = diagnostic.get('wall_saturation_pressure_notice')
            if isinstance(wall_notice, Mapping):
                band_notices.append(copy.deepcopy(dict(wall_notice)))
            if not math.isfinite(flux) or flux < 0.0:
                raise ValueError(
                    f'condensation efficiency for {species} in stage '
                    f'{stage.stage_number} is not finite'
                )
            saturation_pressure = (
                0.0 if reactive_alkali_silica
                else diagnostic.get('wall_saturation_pressure_pa')
            )
            if saturation_pressure is None or not isinstance(saturation_pressure, (int, float)):
                raise WallSaturationPressureRefusal(
                    species, sample_T_K, 'saturation_pressure_unavailable',
                )
            saturation_pressure = float(saturation_pressure)
            # +∞ is the oxidative pO2 → 0 limit: no supersaturation, not a
            # missing pressure. NaN is still a refusal.
            if math.isnan(saturation_pressure):
                raise WallSaturationPressureRefusal(
                    species, sample_T_K, 'saturation_pressure_unavailable',
                )
            if math.isinf(saturation_pressure):
                sample_driving_pressure = 0.0
            else:
                sample_driving_pressure = max(0.0, p_in - saturation_pressure)
            band_flux_sum += flux
            if sample_driving_pressure > 0.0:
                positive_driving_samples += 1
                conductance = flux / sample_driving_pressure
                if conductance > 0.0:
                    strip_conductance_and_saturation.append(
                        (conductance, float(saturation_pressure))
                    )

        if active_temperature_samples == 0 and reactive_backstop_authorized:
            return _mint_zero(
                'above_reactive_product_condensation_temperature',
                stage_temperature_band_C=[lo_C, hi_C],
            )
        band_flux = band_flux_sum / sample_count
        if band_flux <= 0.0 or not strip_conductance_and_saturation:
            return _mint_zero(
                'nonpositive_reference_flux'
                if positive_driving_samples else 'no_supersaturation',
                reference_flux=band_flux,
            )
        molar_mass = (
            _molecular_mass_kg_per_molecule(species, vapor_pressure_data=self.vapor_pressure_data)
            * AVOGADRO_MOL
        )
        # Premise: each band strip has J_i=k_i*max(p-P_sat,i,0), and all
        # strips share N_stage=flow*residence/3600 mol in a fixed volume V.
        # Since p=N*R*T/V, q=R*T/V=p_in/N_stage and
        # dp/dt=-q*sum_i(k_i*A_i*max(p-P_sat,i,0)). In one active set let
        # C_i=k_i*A_stage/sample_count, C=sum_i(C_i), and
        # p_eq=sum_i(C_i*P_sat,i)/C. The segment solution is
        # p(t)=p_eq+(p_start-p_eq)*exp(-q*C*t). A strip stops when p reaches
        # its own P_sat; the time to that threshold is
        # ln((p_start-p_eq)/(P_sat-p_eq))/(q*C). Advance through thresholds
        # in descending order. If the next threshold takes longer than the
        # remaining residence, use the partial-segment solution; otherwise
        # remove the saturated strips and continue for the remaining time.
        # Units: k_i*A_i is mol/(s Pa), q is Pa/mol, so q*C is 1/s.
        # When all P_sat,i=P_sat, p=P_sat+(p_in-P_sat)*exp(-q*C*t), hence
        # eta=(p_in-P_sat)/p_in*(1-exp(-q*C*t)). Since q=p_in/N_stage and
        # Jbar*A_stage=C*(p_in-P_sat), this reproduces the former
        # single-exponential result exactly. For P_sat={0,90} Pa with equal conductance and
        # p_in=100 Pa, the first-set equilibrium is 45 Pa, but the 90 Pa
        # strip stops there while the cold strip remains active and captures
        # below 45 Pa.
        inventory_mol = available_kg / molar_mass / 3600.0 * residence_s
        pressure_scale_pa_per_mol = p_in / inventory_mol

        def _segment_solution(
            pressure_pa: float,
            duration_s: float,
        ) -> tuple[float, float, float] | None:
            active = [
                (conductance * area / sample_count, saturation)
                for conductance, saturation in strip_conductance_and_saturation
                if saturation < pressure_pa
            ]
            total_conductance = sum(value for value, _ in active)
            if total_conductance <= 0.0:
                return None
            equilibrium_pressure_pa = sum(
                value * saturation for value, saturation in active
            ) / total_conductance
            next_pressure_pa = equilibrium_pressure_pa + (
                pressure_pa - equilibrium_pressure_pa
            ) * math.exp(
                -pressure_scale_pa_per_mol
                * total_conductance
                * duration_s
            )
            return total_conductance, equilibrium_pressure_pa, next_pressure_pa

        pressure_pa = p_in
        remaining_s = residence_s
        saturation_levels = sorted({
            saturation
            for conductance, saturation in strip_conductance_and_saturation
            if conductance > 0.0
        })
        for threshold_pa in reversed(saturation_levels[1:]):
            segment = _segment_solution(pressure_pa, remaining_s)
            if segment is None:
                break
            total_conductance, equilibrium_pressure_pa, next_pressure_pa = segment
            time_to_threshold_s = math.log(
                (pressure_pa - equilibrium_pressure_pa)
                / (threshold_pa - equilibrium_pressure_pa)
            ) / (pressure_scale_pa_per_mol * total_conductance)
            if time_to_threshold_s > remaining_s:
                pressure_pa = next_pressure_pa
                remaining_s = 0.0
                break
            pressure_pa = threshold_pa
            remaining_s -= time_to_threshold_s
        if remaining_s > 0.0:
            segment = _segment_solution(pressure_pa, remaining_s)
            if segment is not None:
                _, _, pressure_pa = segment
        eta = (p_in - pressure_pa) / p_in
        notice = _least_authoritative_wall_domain(band_notices)
        if notice is not None and efficiency_outcomes is not None:
            authority_level = str(notice['authority_level'])
            outcome_status = authority_level
            efficiency_outcomes.append({
                **notice,
                'status': outcome_status,
                'authority_level': authority_level,
                'reason': notice.get('reason') or 'outside_source_temperature_band',
                'output_status': 'status_bearing', 'species': species,
                'stage_number': int(stage.stage_number), 'T_cond_C': T_cond_C,
                'flowing_pressure_pa': p_in, 'eta': eta,
                **_band_wall_authority_fields(),
            })
        return eta


def _authoritative_vapour_catalog_payload(
    vapor_pressure_data: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    if (
        isinstance(vapor_pressure_data, Mapping)
        and vapor_pressure_data.get("schema_version") == 2
    ):
        return vapor_pressure_data
    catalog_payload = getattr(vapor_pressure_data, "catalog_payload", None)
    if (
        isinstance(catalog_payload, Mapping)
        and catalog_payload.get("schema_version") == 2
    ):
        return catalog_payload
    return None


def _species_vapor_data(
    species: str,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    catalog_authoritative = (
        _authoritative_vapour_catalog_payload(vapor_pressure_data) is not None
    )
    if vapor_pressure_data is not None:
        vapor_pressure_data = vapor_pressure_legacy_view(vapor_pressure_data)
    global_data: Mapping[str, Any] = {}
    for family in ('metals', 'oxide_vapors'):
        data = (VAPOR_PRESSURE_DATA.get(family, {}) or {}).get(species, {})
        if data and isinstance(data, Mapping):
            global_data = data
            break
    if vapor_pressure_data is not None:
        for family in ('metals', 'oxide_vapors'):
            group = vapor_pressure_data.get(family, {}) or {}
            if not isinstance(group, Mapping):
                continue
            data = group.get(species)
            if data and isinstance(data, Mapping):
                if catalog_authoritative:
                    return data
                merged = dict(global_data)
                for key, value in data.items():
                    if key in _ANTOINE_COEFFICIENT_BLOCKS:
                        missing = _missing_required_antoine_keys(value)
                        if missing:
                            fallback = global_data.get(key)
                            if isinstance(fallback, Mapping):
                                merged[key] = fallback
                                action = 'falling back to global block'
                            else:
                                merged.pop(key, None)
                                action = 'dropping incomplete block'
                            warnings.warn(
                                f"{species} incomplete custom vapor-pressure "
                                f"{key} block missing required coefficient "
                                f"keys {', '.join(missing)}; {action}",
                                RuntimeWarning,
                                stacklevel=2,
                            )
                            continue
                    merged[key] = value
                return merged
        if catalog_authoritative:
            return {}
    return global_data


def _missing_required_antoine_keys(block: Any) -> tuple[str, ...]:
    """Return coefficient keys missing from the block consumed at runtime."""

    if not isinstance(block, Mapping):
        return tuple(sorted(_ANTOINE_REQUIRED_KEYS))
    segments = block.get('segments')
    candidates: list[Mapping[str, Any]] = []
    if isinstance(segments, list):
        candidates.extend(segment for segment in segments
                          if isinstance(segment, Mapping))
    if not candidates:
        candidates.append(block)
    missing = {
        key
        for candidate in candidates
        for key in _ANTOINE_REQUIRED_KEYS
        if key not in candidate
    }
    return tuple(sorted(missing))


CONDENSATION_ADMISSION_REFUSAL_NO_DATA = "antoine_data_unavailable"
CONDENSATION_FLUX_DORMANT_REFUSAL = "flux_dormant_never_inventory_debit"


class _FrozenCatalogDict(dict):
    """Schema-compatible mapping that refuses all in-place mutation."""

    def __setitem__(self, key, value):
        raise TypeError("condensation catalog payload is immutable")

    def __delitem__(self, key):
        raise TypeError("condensation catalog payload is immutable")

    def clear(self):
        raise TypeError("condensation catalog payload is immutable")

    def pop(self, key, default=None):
        raise TypeError("condensation catalog payload is immutable")

    def popitem(self):
        raise TypeError("condensation catalog payload is immutable")

    def setdefault(self, key, default=None):
        raise TypeError("condensation catalog payload is immutable")

    def update(self, *args, **kwargs):
        raise TypeError("condensation catalog payload is immutable")

    def __ior__(self, other):
        raise TypeError("condensation catalog payload is immutable")

    def __deepcopy__(self, memo):
        clone = _FrozenCatalogDict()
        memo[id(self)] = clone
        dict.__init__(
            clone,
            (
                (
                    copy.deepcopy(key, memo),
                    copy.deepcopy(value, memo),
                )
                for key, value in self.items()
            ),
        )
        return clone

    def __reduce__(self):
        return (_rebuild_frozen_catalog_dict, (tuple(self.items()),))


class _FrozenCatalogList(list):
    """Schema-compatible sequence that refuses all in-place mutation."""

    def __setitem__(self, index, value):
        raise TypeError("condensation catalog payload is immutable")

    def __delitem__(self, index):
        raise TypeError("condensation catalog payload is immutable")

    def append(self, value):
        raise TypeError("condensation catalog payload is immutable")

    def clear(self):
        raise TypeError("condensation catalog payload is immutable")

    def extend(self, values):
        raise TypeError("condensation catalog payload is immutable")

    def insert(self, index, value):
        raise TypeError("condensation catalog payload is immutable")

    def pop(self, index=-1):
        raise TypeError("condensation catalog payload is immutable")

    def remove(self, value):
        raise TypeError("condensation catalog payload is immutable")

    def reverse(self):
        raise TypeError("condensation catalog payload is immutable")

    def sort(self, **kwargs):
        raise TypeError("condensation catalog payload is immutable")

    def __iadd__(self, values):
        raise TypeError("condensation catalog payload is immutable")

    def __imul__(self, count):
        raise TypeError("condensation catalog payload is immutable")

    def __deepcopy__(self, memo):
        clone = _FrozenCatalogList()
        memo[id(self)] = clone
        list.__init__(
            clone,
            (copy.deepcopy(value, memo) for value in self),
        )
        return clone

    def __reduce__(self):
        return (_rebuild_frozen_catalog_list, (tuple(self),))


def _rebuild_frozen_catalog_dict(items):
    clone = _FrozenCatalogDict()
    dict.__init__(clone, items)
    return clone


def _rebuild_frozen_catalog_list(items):
    clone = _FrozenCatalogList()
    list.__init__(clone, items)
    return clone


# PyYAML's safe representer dispatches by exact runtime type. Register the
# schema-compatible subclasses as their immutable built-in counterparts so
# serializing a frozen payload never invokes a mutation-based constructor.
yaml.SafeDumper.add_representer(
    _FrozenCatalogDict,
    yaml.representer.SafeRepresenter.represent_dict,
)
yaml.SafeDumper.add_representer(
    _FrozenCatalogList,
    yaml.representer.SafeRepresenter.represent_list,
)


def _freeze_catalog_value(value):
    if isinstance(value, Mapping):
        frozen = _FrozenCatalogDict()
        dict.__init__(
            frozen,
            ((key, _freeze_catalog_value(item)) for key, item in value.items()),
        )
        return frozen
    if isinstance(value, list):
        frozen = _FrozenCatalogList()
        list.__init__(frozen, (_freeze_catalog_value(item) for item in value))
        return frozen
    if isinstance(value, tuple):
        return tuple(_freeze_catalog_value(item) for item in value)
    # Scalar leaves (including bool/int/float) retain their exact Python type;
    # they are immutable, so 1.0 and True cannot be changed into one another.
    return value


def _condensation_catalog(vapor_pressure_data, catalog_payload):
    cached = getattr(vapor_pressure_data, '_route_catalog', None)
    # The owned route payload is frozen at model construction, so identity is
    # sufficient: mutation cannot make a cached catalog stale. This remaining
    # check rejects a different payload, while route() clears the slot in its
    # finally block so a later route starts from a fresh catalog identity.
    # Production callers never invoke the unbound dict.__setitem__ escape hatch;
    # that base-slot write is out of scope. Whole-payload replacement misses the
    # identity check and is recompiled against its own declaration.
    if hasattr(vapor_pressure_data, '_route_catalog') and not isinstance(
        catalog_payload, _FrozenCatalogDict
    ):
        raise TypeError("route condensation catalog payload must be immutable")
    if cached is not None and cached[0] is catalog_payload:
        return cached[1]
    from simulator.vapour_rail.catalog import compiled_catalog_for

    catalog = compiled_catalog_for(catalog_payload, emit_u0_request_rules=False)
    if hasattr(vapor_pressure_data, '_route_catalog'):
        vapor_pressure_data._route_catalog = (catalog_payload, catalog)
    return catalog


def _assert_condensation_applicable(
    species: str,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> None:
    """Raise when a declared catalog row is off the hot-train surface.

    Applicability must bind before either legacy or compiled coefficient-source
    lookup. Condensation deliberately has no Stage-0 context, so ``stage0_only``
    rows refuse here; Stage-0 callers can supply context at the catalog seam.
    """

    catalog_payload = _authoritative_vapour_catalog_payload(vapor_pressure_data)
    if catalog_payload is None:
        return
    _condensation_catalog(
        vapor_pressure_data, catalog_payload
    ).assert_hot_train_applicable(species)


def _condensation_admission_refusal(
    species: str,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the primary refusal code, or ``None`` when routing may proceed."""

    from simulator.vapour_rail.catalog import HotTrainInapplicable

    try:
        _assert_condensation_applicable(
            species,
            vapor_pressure_data=vapor_pressure_data,
        )
    except HotTrainInapplicable as exc:
        return exc.refusal_code
    if _species_has_compiled_or_legacy_pressure(
        species,
        vapor_pressure_data=vapor_pressure_data,
    ):
        return None
    return CONDENSATION_ADMISSION_REFUSAL_NO_DATA


def _species_is_flux_dormant(
    species: str,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> bool:
    """True when the catalog row forbids an inventory debit."""

    return _species_vapor_data(
        species,
        vapor_pressure_data=vapor_pressure_data,
    ).get("flux_dormant") is True


def _promote_non_debiting_carrier_status(
    species: str,
    current_status: str,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> tuple[str, str | None]:
    """Map admission-refusal and flux_dormant onto the refused debit status.

    The evaporation debit reader only withholds for refused / proven_zero
    (or retained_in_source). Inapplicable / no-data is category-1 missing
    input: refuse the debit. flux_dormant is the same: never inventory-debit,
    even when a bypass emits species_kg_hr > 0. Already-refused and
    proven-zero statuses are left unchanged so their distinct reasons survive.
    """

    from simulator.vapour_rail.instrumentation import (
        VAPOUR_CARRIER_AUTHORITY_PROVEN_ZERO,
        VAPOUR_CARRIER_AUTHORITY_REFUSED,
    )

    if current_status in {
        VAPOUR_CARRIER_AUTHORITY_REFUSED,
        VAPOUR_CARRIER_AUTHORITY_PROVEN_ZERO,
    }:
        return current_status, None
    admission_refusal = _condensation_admission_refusal(
        species,
        vapor_pressure_data=vapor_pressure_data,
    )
    if admission_refusal is not None:
        return VAPOUR_CARRIER_AUTHORITY_REFUSED, admission_refusal
    if _species_is_flux_dormant(
        species,
        vapor_pressure_data=vapor_pressure_data,
    ):
        return VAPOUR_CARRIER_AUTHORITY_REFUSED, CONDENSATION_FLUX_DORMANT_REFUSAL
    return current_status, None


def _species_has_compiled_or_legacy_pressure(
    species: str,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> bool:
    data = _species_vapor_data(
        species,
        vapor_pressure_data=vapor_pressure_data,
    )
    if any(
        isinstance(block, Mapping)
        and not _missing_required_antoine_keys(block)
        for block_name in _ANTOINE_COEFFICIENT_BLOCKS
        if (block := data.get(block_name)) is not None
    ):
        return True
    if data.get("condensation_saturation_model") == (
        "unavailable_source_reaction_not_psat"
    ):
        return False
    catalog_payload = _authoritative_vapour_catalog_payload(vapor_pressure_data)
    if catalog_payload is not None:
        try:
            # Reuse process-memoized compile; evaluator-only (no U0 rules).
            # b-189-exempt: capability probe; production caller gates first
            _condensation_catalog(
                vapor_pressure_data, catalog_payload
            ).evaluator_for(species)
        except ValueError:
            pass
        else:
            return True
    return False


def _species_has_antoine_data(
    species: str,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> bool:
    return _condensation_admission_refusal(
        species,
        vapor_pressure_data=vapor_pressure_data,
    ) is None


def apply_setpoints_condensation_temperature_overrides(
    setpoints: Mapping[str, Any] | None,
) -> dict[str, float]:
    """0.5.4.1 B1-tunable (CW3 follow-on, 2026-05-28): merge
    operator-supplied per-species condensation temperatures from
    ``data/setpoints.yaml § condensation_train.condensation_temperatures_C``
    into the module-level ``CONDENSATION_TEMPS_C`` fallback dict.

    Returns the snapshot of the original (pre-merge) module dict so
    callers can restore in a ``try`` / ``finally`` when needed (mainly
    useful for tests that swap setpoints across runs in the same
    process).

    Per the worker recommendation on B1 (codex /review scan
    ``docs-private/reviews/2026-05-28-b1-e2a-scan/codex-scan.txt``):
    the hardcoded SiO=1050 °C value is the recipe MIDPOINT of the
    documented 900-1200 °C Stage 3 SiO zone, NOT a literature-derived
    T_cond. Operators retune via this YAML seam without code edits.

    Schema (per ``data/setpoints.yaml``):

      condensation_train:
        condensation_temperatures_C:
          SiO: 1050
          Fe:  1250
          ...

    - Non-finite / non-coercible entries are skipped (defensive).
    - Species not present in the YAML keep their fallback value.
    - Idempotent: calling twice with the same setpoints leaves the
      module dict in the same state.

    **Module-state caveat (multi-tenant)**: this helper mutates the
    module-level ``CONDENSATION_TEMPS_C`` dict in place. In a single-
    sim-per-process layout (the default for tests + standalone runs)
    this is safe — pytest-xdist gives each worker its own Python
    process, so module state is isolated. In a multi-tenant server
    that builds multiple ``PyrolysisSimulator`` instances with
    *different* setpoints inside one interpreter, the LAST call to
    this helper wins; previously-built sims that cached their
    ``condensation_model`` property won't pick up the new values
    either. If multi-tenant use ever lands, the fix shape is to
    move the dict onto ``CondensationModel`` as an instance
    attribute and have ``_species_condensation_temperature_C``
    read from that instance. Tracked in
    ``docs-private/goal-deferred-and-roadmap-2026-05-28.md`` for
    the F2 web UI thin-driver chunk.
    """
    snapshot = dict(CONDENSATION_TEMPS_C)
    if not setpoints:
        return snapshot
    block = (
        (setpoints.get('condensation_train', {}) or {})
        .get('condensation_temperatures_C', {}) or {}
    )
    if not isinstance(block, Mapping):
        return snapshot
    for species, value in block.items():
        try:
            T_C = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(T_C):
            continue
        CONDENSATION_TEMPS_C[str(species)] = T_C
    return snapshot


def restore_condensation_temperature_overrides(
    snapshot: Mapping[str, float],
) -> None:
    """Restore the module-level ``CONDENSATION_TEMPS_C`` dict to a
    prior snapshot (from
    ``apply_setpoints_condensation_temperature_overrides``)."""
    CONDENSATION_TEMPS_C.clear()
    CONDENSATION_TEMPS_C.update(snapshot)


def _species_condensation_temperature_C(
    species: str,
    *,
    temps: Mapping[str, float] | None = None,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> float:
    """0.5.4.1 review-cluster-C (P2 #1): accept an optional
    instance-level ``temps`` mapping so each ``CondensationModel``
    can isolate its overrides from the module-level fallback dict.
    When ``temps`` is None (legacy / test-only callers), falls back
    to the process-global ``CONDENSATION_TEMPS_C`` dict; when
    provided, the instance dict takes precedence. Production paths
    (inside ``CondensationModel.route()``) pass
    ``self.condensation_temperatures_C``; legacy module-level
    callers pass nothing and get the previous behaviour.
    """
    source = temps if temps is not None else CONDENSATION_TEMPS_C
    if species in source:
        return float(source[species])
    data = _species_vapor_data(
        species,
        vapor_pressure_data=vapor_pressure_data,
    )
    raw_temperature = data.get('condensation_T_C_at_1mbar')
    if raw_temperature is None:
        raise ValueError(
            f'condensation temperature unavailable for species {species!r}'
        )
    try:
        temperature_C = float(raw_temperature)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f'invalid condensation temperature for species {species!r}'
        ) from exc
    if not math.isfinite(temperature_C):
        raise ValueError(
            f'invalid condensation temperature for species {species!r}'
        )
    return temperature_C


def authoritative_condensation_temperature(
    species: str,
    *,
    setpoints: Mapping[str, Any] | None = None,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the routing temperature and its declared authority source.

    Stage temperature windows validate placement; they do not synthesize a
    crossing.  This read-only accessor mirrors the instance override order
    used by ``CondensationModel`` without mutating module state.

    Al 1180 °C and Ti 1500 °C live in ``CONDENSATION_TEMPS_C`` as capture
    thresholds only. ``_species_condensation_temperature_C`` returns that
    dict before the vapour-pressure catalogue, so those two must not be
    labelled ``data.vapor_pressures.condensation_T_C_at_1mbar``.
    """

    train = (setpoints or {}).get("condensation_train", {}) or {}
    temperatures = train.get("condensation_temperatures_C", {}) or {}
    sources = train.get("condensation_temperature_sources", {}) or {}
    if isinstance(temperatures, Mapping) and species in temperatures:
        temperature_C = float(temperatures[species])
        if not math.isfinite(temperature_C):
            raise ValueError(f"invalid condensation temperature for species {species!r}")
        return {
            "temperature_C": temperature_C,
            "source": str(sources.get(species, "setpoints.condensation_temperatures_C"))
            if isinstance(sources, Mapping)
            else "setpoints.condensation_temperatures_C",
            "authority": "condensation_temperature_override",
        }
    # Capture-threshold rows are not p_sat crossings. The number stays the
    # in-source threshold; only the report source changes.
    if species in ("Al", "Ti") and species in CONDENSATION_TEMPS_C:
        return {
            "temperature_C": float(CONDENSATION_TEMPS_C[species]),
            "source": "simulator.condensation.CONDENSATION_TEMPS_C.capture_threshold",
            "authority": "capture_threshold_fallback",
        }
    temperature_C = _species_condensation_temperature_C(
        species,
        vapor_pressure_data=vapor_pressure_data,
    )
    return {
        "temperature_C": temperature_C,
        "source": "data.vapor_pressures.condensation_T_C_at_1mbar",
        "authority": "condensation_temperature_fallback",
    }


def antoine_dew_temperature_diagnostic(
    species: str,
    partial_pressure_pa: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Invert the existing Antoine wall-pressure surface for diagnostics.

    The result carries no routing authority.  Certified-range refusals and
    missing pressure/data return typed status records rather than fallback
    temperatures.
    """

    try:
        target = float(partial_pressure_pa)
    except (TypeError, ValueError):
        target = math.nan
    if not math.isfinite(target) or target <= 0.0:
        return {
            "status": "inputs_required",
            "temperature_K": None,
            "partial_pressure_Pa": None if not math.isfinite(target) else target,
            "provenance": "existing_condensation_antoine_surface",
            "routing_authority": False,
        }

    data = _species_vapor_data(species, vapor_pressure_data=vapor_pressure_data)
    from engines.builtin.vapor_pressure import vapor_pressure_valid_range_K

    candidate_ranges: list[tuple[float, float]] = []
    for block_name in (None, "pure_component_antoine", "antoine"):
        valid = vapor_pressure_valid_range_K(data, block_name)
        if isinstance(valid, (list, tuple)) and len(valid) == 2:
            try:
                low, high = float(valid[0]), float(valid[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(low) and math.isfinite(high) and 0.0 < low < high:
                candidate_ranges.append((low, high))
    if not candidate_ranges:
        return {
            "status": "unavailable_no_certified_antoine_range",
            "temperature_K": None,
            "partial_pressure_Pa": target,
            "provenance": "existing_condensation_antoine_surface",
            "routing_authority": False,
        }

    low = min(item[0] for item in candidate_ranges)
    high = max(item[1] for item in candidate_ranges)
    try:
        p_low = _antoine_psat_pa(species, low, vapor_pressure_data=vapor_pressure_data)
        p_high = _antoine_psat_pa(species, high, vapor_pressure_data=vapor_pressure_data)
    except (KeyError, ValueError, WallSaturationPressureRefusal) as exc:
        return {
            "status": "refused_outside_certified_surface",
            "temperature_K": None,
            "partial_pressure_Pa": target,
            "reason": str(exc),
            "provenance": "existing_condensation_antoine_surface",
            "routing_authority": False,
        }
    if p_low is None or p_high is None or not min(p_low, p_high) <= target <= max(p_low, p_high):
        return {
            "status": "refused_pressure_outside_certified_range",
            "temperature_K": None,
            "partial_pressure_Pa": target,
            "valid_range_K": [low, high],
            "provenance": "existing_condensation_antoine_surface",
            "routing_authority": False,
        }
    increasing = p_high > p_low
    for _ in range(80):
        midpoint = (low + high) / 2.0
        pressure = _antoine_psat_pa(
            species,
            midpoint,
            vapor_pressure_data=vapor_pressure_data,
        )
        if pressure is None:
            break
        if (pressure < target) == increasing:
            low = midpoint
        else:
            high = midpoint
    return {
        "status": "diagnostic_only",
        "temperature_K": (low + high) / 2.0,
        "partial_pressure_Pa": target,
        "valid_range_K": [min(item[0] for item in candidate_ranges), max(item[1] for item in candidate_ranges)],
        "provenance": "existing_condensation_antoine_surface",
        "routing_authority": False,
    }


def _materials_source(materials: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    return materials if materials is not None else MATERIALS_DATA


def _stage_material_config(
    stage: CondensationStage,
    materials: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    stages = _materials_source(materials).get('stages', {}) or {}
    if not isinstance(stages, Mapping):
        return {}
    config = stages.get(stage.stage_number, stages.get(str(stage.stage_number), {}))
    return config if isinstance(config, Mapping) else {}


def _stage_temp_band_C(stage: CondensationStage) -> tuple[float, float]:
    lo_C, hi_C = stage.temp_range_C
    return float(lo_C), float(hi_C)


def _least_authoritative_wall_domain(
    outcomes: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Select the weakest wall-thermochemistry domain used by a result."""

    severity = {
        'authoritative': 0,
        'status_bearing': 1,
        'extrapolated': 2,
    }
    candidates = [
        outcome for outcome in outcomes
        if str(
            outcome.get('authority_level') or outcome.get('status') or ''
        ) in severity
    ]
    return max(
        candidates,
        key=lambda outcome: severity[str(
            outcome.get('authority_level') or outcome.get('status') or ''
        )],
        default=None,
    )


def _ordered_stage_band_C(stage: CondensationStage) -> tuple[float, float]:
    """Finite cold-to-hot stage band.

    Capture's midpoint and the fog cold end both refuse a non-finite or
    reversed band before they convert a Celsius sample to kelvin.
    """

    lo_C, hi_C = _stage_temp_band_C(stage)
    if not all(math.isfinite(value) for value in (lo_C, hi_C)) or lo_C > hi_C:
        raise DepositionInputRefusal(
            'stage_temperature', (lo_C, hi_C), 'finite ordered band required',
        )
    return lo_C, hi_C


def _stage_midpoint_temperature_K(stage: CondensationStage) -> float:
    lo_C, hi_C = _ordered_stage_band_C(stage)
    temperature_K = (lo_C + hi_C) / 2.0 + CELSIUS_TO_KELVIN_OFFSET
    if temperature_K <= 0.0:
        raise DepositionInputRefusal('T_surface_K', temperature_K, 'must be above absolute zero')
    return temperature_K


def _stage_cold_end_temperature_K(stage: CondensationStage) -> float:
    """Cold end of the declared band, for the fog clearance only.

    Premise. The band declares every wall from its cold end to its hot
    end. Nucleation along that wall is limited by the cold end. Capture,
    the film temperature, and the heat-exchanger wall stay on
    ``_stage_midpoint_temperature_K``.

    Algebra. T_cold [K] = min(temp_range_C) + 273.15. The ordered band
    makes the first endpoint that minimum. An isothermal band has equal
    ends, so this temperature is that single wall.

    Units. The endpoints are degrees Celsius. The offset is the exact
    Celsius definition, so the result is kelvin.

    Limits. A non-finite or reversed band raises through
    ``_ordered_stage_band_C``, the same refusal as the midpoint. A cold
    end at or below 0 K raises here. That absolute-zero check stays on
    this temperature: a midpoint above 0 K does not make the cold end
    above 0 K. The film temperature and the capture-band sample loop
    keep their own copies for their own temperatures.
    """

    lo_C, hi_C = _ordered_stage_band_C(stage)
    temperature_K = min(lo_C, hi_C) + CELSIUS_TO_KELVIN_OFFSET
    if temperature_K <= 0.0:
        raise DepositionInputRefusal(
            'T_surface_K', temperature_K, 'must be above absolute zero',
        )
    return temperature_K


# Fink Table 1.2-2 assigns 25% to 9% over 400-600 K. The cautious end is a
# saturation pressure 25% below the extrapolated equation. The stage notice
# uses that scale only to say whether a clear extrapolated evaluation sits
# within the caution of the fog threshold. The rate itself stays on the owner.
_SATURATION_HANDBOOK_CAUTION_SCALE = 0.75
_FOG_CLEAR_WITHIN_HANDBOOK_CAUTION = (
    "fog clear at nominal P_sat; extrapolated, within the handbook caution of the threshold"
)


def _fog_clearance_rank(code: str | None) -> int:
    """Higher is the worse clearance. Fog beats unevaluable, which beats clear."""

    if code == NOTICE_FOG:
        return 2
    if code == NOTICE_UNEVALUABLE:
        return 1
    return 0


def _join_unique_texts(texts: list[str | None]) -> str | None:
    parts: list[str] = []
    for text in texts:
        if text and text not in parts:
            parts.append(text)
    if not parts:
        return None
    return ' '.join(parts)


def _fog_temperature_sample(
    species: str,
    temperature_K: float,
    partial_pressure_Pa: float,
    basis: str,
) -> dict[str, Any]:
    """One nucleation check. The handbook sentence is attached only while the sample is clear."""

    sample: dict[str, Any] = {
        'temperature_K': temperature_K,
        'temperature_basis': basis,
        'code': NOTICE_UNEVALUABLE,
        'J_m3_s': None,
        'saturation_ratio': None,
        'saturation_authority': None,
        'saturation_notice': None,
        'reason': None,
        'critical_cluster_molecules': None,
        'property_notice': None,
        'p_Pa': partial_pressure_Pa,
    }
    try:
        result = nucleation_rate(species, temperature_K, partial_pressure_Pa)
    except NucleationInputError as exc:
        sample['reason'] = str(exc)
        return sample
    code = fog_capture_code(result)
    saturation_notice = result.saturation_notice
    if code is None and result.saturation_authority == 'extrapolated':
        caution = nucleation_rate(
            species,
            temperature_K,
            partial_pressure_Pa,
            saturation_pressure_scale=_SATURATION_HANDBOOK_CAUTION_SCALE,
        )
        if fog_capture_code(caution) == NOTICE_FOG:
            if saturation_notice:
                saturation_notice = (
                    f"{saturation_notice} {_FOG_CLEAR_WITHIN_HANDBOOK_CAUTION}"
                )
            else:
                saturation_notice = _FOG_CLEAR_WITHIN_HANDBOOK_CAUTION
    sample.update({
        'code': code,
        'J_m3_s': result.rate_m3_s,
        'saturation_ratio': result.saturation_ratio,
        'saturation_authority': result.saturation_authority,
        'saturation_notice': saturation_notice,
        'reason': result.reason,
        'critical_cluster_molecules': result.critical_cluster_molecules,
        'property_notice': result.property_notice,
        'p_Pa': result.partial_pressure_Pa,
    })
    return sample


def _stage_vapour_fog_notice(
    stage: CondensationStage,
    species: str,
    melt: MeltState,
    partial_pressure_Pa: float | None,
    eta: float | None,
    supply_kg_hr: float,
    *,
    bulk_temperature_K: float,
) -> dict[str, Any]:
    """Whether molecular wall capture is still a valid claim at this stage.

    The area-mean bulk temperature stays ``bulk_temperature_K``. It is
    the integral of the stage energy balance
    (``_stage_bulk_mean_temperature_K``), not the film. The cold-wall
    claim is evaluated at the cold end of the declared band,
    ``min(temp_range_C)``, at the same partial pressure. That end is
    the coldest wall the stream is declared to touch. The notice code
    is the worse of the bulk and that cold wall: fog, then
    unevaluable, then clear. Both temperatures are reported with their
    basis.

    A hot bulk undersaturates sodium even when the cold end fogs.
    5.89 Pa at 250 C gives J ~ 187 m^-3 s^-1, and the same partial at
    the melt temperature is undersaturated, so J is 0. On an isothermal
    band the cold end is that wall, so the 250 C sample decides the
    cold-wall claim. A wide band is not represented by its midpoint:
    Stage 5 is [200, 350] C, and this wall sample is 200 C. Capture's
    film temperature still uses the band midpoint. This sample does
    not replace it.

    The returned eta is unchanged. When the worse J exceeds the fog
    threshold the notice marks that eta as an upper bound, not as the
    capture.

    ``saturation_authority`` and ``saturation_notice`` are the owner's
    fields. When a sample is clear and its saturation pressure is
    extrapolated, a second owner evaluation at 0.75 P_sat decides the
    handbook sentence. That sentence is absent when that sample's flag
    is already on. The extrapolated-saturation caution is forwarded
    when either sample is outside its band.
    """

    wall_temperature_K = _stage_cold_end_temperature_K(stage)
    notice: dict[str, Any] = {
        'code': NOTICE_UNEVALUABLE,
        'stage_number': int(stage.stage_number),
        'sub_order': int(stage.sub_order),
        'stage_key': stage.stage_key,
        'label': stage.label,
        'species': species,
        'hour': getattr(melt, 'hour', None),
        'campaign_hour': getattr(melt, 'campaign_hour', None),
        'T_K': None,
        'temperature_basis': 'stage_bulk',
        'bulk_temperature_K': None,
        'bulk_temperature_basis': 'stage_bulk',
        'wall_temperature_K': wall_temperature_K,
        'wall_temperature_basis': 'stage_wall',
        'bulk_clearance_code': NOTICE_UNEVALUABLE,
        'wall_clearance_code': NOTICE_UNEVALUABLE,
        'clearance_temperature_basis': None,
        'p_Pa': partial_pressure_Pa,
        'J_m3_s': None,
        'bulk_J_m3_s': None,
        'wall_J_m3_s': None,
        'saturation_ratio': None,
        'saturation_authority': None,
        'saturation_notice': None,
        'reason': None,
        'eta_molecular': eta,
        'eta_role': None,
        'supply_kg_hr': supply_kg_hr,
        'critical_cluster_molecules': None,
        'property_notice': None,
    }
    try:
        temperature_K = _deposition_finite_scalar(
            'T_gas_K', bulk_temperature_K,
        )
    except DepositionInputRefusal as exc:
        notice['reason'] = str(exc)
        return notice
    if temperature_K <= 0.0:
        notice['reason'] = 'stage bulk temperature must be above absolute zero'
        return notice
    notice['T_K'] = temperature_K
    notice['bulk_temperature_K'] = temperature_K
    if partial_pressure_Pa is None:
        notice['reason'] = 'stage inlet partial pressure is missing'
        return notice
    bulk_sample = _fog_temperature_sample(
        species, temperature_K, partial_pressure_Pa, 'stage_bulk',
    )
    wall_sample = _fog_temperature_sample(
        species, wall_temperature_K, partial_pressure_Pa, 'stage_wall',
    )
    if _fog_clearance_rank(wall_sample['code']) > _fog_clearance_rank(bulk_sample['code']):
        winner = wall_sample
    else:
        winner = bulk_sample
    extrapolated = [
        sample for sample in (bulk_sample, wall_sample)
        if sample.get('saturation_authority') == 'extrapolated'
    ]
    if extrapolated:
        saturation_authority = 'extrapolated'
    else:
        saturation_authority = winner.get('saturation_authority')
    notice.update({
        'code': winner['code'],
        'clearance_temperature_basis': winner['temperature_basis'],
        'bulk_clearance_code': bulk_sample['code'],
        'wall_clearance_code': wall_sample['code'],
        'J_m3_s': winner['J_m3_s'],
        'bulk_J_m3_s': bulk_sample['J_m3_s'],
        'wall_J_m3_s': wall_sample['J_m3_s'],
        'saturation_ratio': winner['saturation_ratio'],
        'saturation_authority': saturation_authority,
        'saturation_notice': _join_unique_texts([
            sample.get('saturation_notice') for sample in extrapolated
        ]),
        'reason': winner['reason'],
        'critical_cluster_molecules': winner['critical_cluster_molecules'],
        'property_notice': _join_unique_texts([
            bulk_sample.get('property_notice'),
            wall_sample.get('property_notice'),
        ]),
        'p_Pa': winner['p_Pa'],
    })
    if winner['code'] == NOTICE_FOG and eta is not None:
        notice['eta_role'] = ETA_ROLE_UPPER_BOUND
    return notice


def _stage_film_temperature_K(gas_inlet_K: float, wall_K: float) -> float:
    """Film temperature for stage-collector gas properties.

    Premise. Heat and mass transfer share the Chilton–Colburn analogy.
    The heat NTU multiplies ``k_c A / Q`` by ``Le_self^(2/3)``, with
    ``Le_self = α / D_self`` of the carrier at this film temperature
    (``_carrier_self_lewis_number``). ``gas_inlet_K`` is this stage's
    bulk inlet from ``_stage_bulk_outlet_temperature_K`` of the previous
    visited stage. The train inlet is ``CondensationModel.gas_temperature_C``
    (the overhead conductance temperature). A duct the design holds hot
    is not a stage of that balance, so it neither cools nor reheats the
    gas. ``wall_K`` is the per-sample wall the band integration passes
    as ``T_surface``. Do not use the 1000 K radiator split or the 150 K
    floor.

    Algebra. T_film = (T_gas,in + T_wall) / 2.

    Chapman–Enskog (Bird, Stewart & Lightfoot Eq. 17.3-10):
    D_AB [m²/s] ∝ T[K]^1.5 / P[Pa], times 1/Ω_D(T*). Unit check: T in
    kelvin and P in pascal give D in m²/s after the cm²→m² factor in
    ``_chapman_enskog_d_ab_m2_s``.

    Sanity, Stage 4, ignoring the 0.15 K Celsius offset and Ω_D.
    Bulk 1450 °C is 1723 K, wall 250 °C is 523 K,
    T_film = (1723 + 523) / 2 = 1123 K,
    D(T_film) / D(1723 K) = (1123 / 1723)^1.5 = 0.526.
    The code's offset is 273.15, so the same walls are 1723.15 K and
    523.15 K and the pure power is (1123.15 / 1723.15)^1.5.

    The Sherwood number on this path is 3.66 times the square root of
    the radial stir factor. It has no Schmidt number, viscosity,
    Reynolds number, or temperature, so D_AB is the only gas property
    that moves with T_film. The ideal-gas factor in
    k_MT [mol/(m²·s·Pa)] = Sh·D / (D_h·R·T) stays at the bulk inlet:
    the driving force is the bulk partial pressure, and
    Q = n_dot·R·T_bulk / p_in, so NTU = k_c·A / Q equals
    k_G·A·p / n_dot only when k_G = k_c / (R·T_bulk). The HKL kinetic
    temperature stays at that same bulk inlet. A non-positive
    temperature is a typed refusal.
    """
    gas_inlet_K = _deposition_finite_scalar('T_gas_K', gas_inlet_K)
    wall_K = _deposition_finite_scalar('T_surface_K', wall_K)
    if gas_inlet_K <= 0.0:
        raise DepositionInputRefusal(
            'T_gas_K', gas_inlet_K, 'must be above absolute zero',
        )
    if wall_K <= 0.0:
        raise DepositionInputRefusal(
            'T_surface_K', wall_K, 'must be above absolute zero',
        )
    return 0.5 * (gas_inlet_K + wall_K)


def _exchanger_state(
    gas_inlet_K: float,
    wall_K: float,
    ntu: float,
) -> tuple[float, float, float]:
    gas_inlet_K = _deposition_finite_scalar('T_gas_K', gas_inlet_K)
    wall_K = _deposition_finite_scalar('T_surface_K', wall_K)
    ntu = _deposition_finite_scalar('NTU', ntu)
    if gas_inlet_K <= 0.0:
        raise DepositionInputRefusal(
            'T_gas_K', gas_inlet_K, 'must be above absolute zero',
        )
    if wall_K <= 0.0:
        raise DepositionInputRefusal(
            'T_surface_K', wall_K, 'must be above absolute zero',
        )
    if ntu < 0.0:
        raise DepositionInputRefusal('NTU', ntu, 'must be non-negative')
    return gas_inlet_K, wall_K, ntu


def _stage_bulk_outlet_temperature_K(
    gas_inlet_K: float,
    wall_K: float,
    ntu: float,
) -> float:
    """Bulk outlet of one isothermal-wall condenser stage.

    Premise. The stage is a heat exchanger at one wall temperature, the
    stage-band midpoint. The wall is isothermal. Mass flow and properties
    are frozen at the inlet, so NTU is constant along the area. Upstream
    ducts are not this exchanger: a pipe the design holds hot does not
    take a step here.

    Algebra. The gas control volume gives
        m_dot cp dT = -h (T - T_wall) dA.
    With NTU = h A / (m_dot cp) and xi = A_local / A,
        dT / (T - T_wall) = -NTU d xi,
        T_out = T_wall + (T_in - T_wall) exp(-NTU).

    Unit check. NTU is dimensionless. Both temperatures are kelvin.

    Limits. NTU = 0 leaves T_out = T_in. Large NTU gives T_out -> T_wall.
    A hotter wall heats the gas toward that wall; a colder wall cools it.

    Latent heat does not enter this ODE. Condensation is at the wall, so
    ``latent_vaporization_kj_per_mol`` (thermal_budget owner, NIST-JANAF
    Chase 1998: Fe 340.00 kJ/mol, Na 97.42 kJ/mol) goes to the coolant
    with the condensate. It is not a gas-temperature source. A monatomic
    vapour's own cp is ``vapor_cp_j_per_mol_k`` = 2.5 * GAS_CONSTANT.
    Fe and Na are in ``thermal_train._MONATOMIC_SPECIES``. GAS_CONSTANT
    is 8.31446261815324 J/mol/K, so cp = 20.7861565453831 J/mol/K.
    Across 1923.15 K -> 1373.15 K (550 K) the vapour sensible change is
    20.7861565453831 * 550 = 11432.3861 J/mol = 11.432386 kJ/mol, and
    340.00 / 11.432386 = 29.740, so iron's latent is 29.740 times that
    sensible change when the stream is the condensing vapour. Carrier
    cp is read by ``_stage_heat_exchanger_ntu`` when it builds
    ``Le_self``. This function does not read cp; it applies the NTU
    it is given. Freezing the inlet molar flow understates NTU when a
    large vapour fraction condenses inside the stage.
    """

    gas_inlet_K, wall_K, ntu = _exchanger_state(gas_inlet_K, wall_K, ntu)
    if ntu == 0.0:
        return gas_inlet_K
    return wall_K + (gas_inlet_K - wall_K) * math.exp(-ntu)


def _stage_bulk_mean_temperature_K(
    gas_inlet_K: float,
    wall_K: float,
    ntu: float,
) -> float:
    """Log-mean bulk temperature along the same exchanger.

    Algebra. T(xi) = T_wall + (T_in - T_wall) exp(-NTU xi), xi in [0, 1],
    and T_out - T_wall = (T_in - T_wall) exp(-NTU). The log-mean
    temperature difference is
        LMTD = ((T_in - T_wall) - (T_out - T_wall))
               / ln((T_in - T_wall) / (T_out - T_wall))
             = (T_in - T_wall) (1 - exp(-NTU)) / NTU.
    The bulk mean is T_wall + LMTD. That equals the area mean
        integral_0^1 T(xi) d xi
    because the approach is exponential. NTU -> 0 makes LMTD -> T_in - T_wall,
    so T_mean -> T_in. The fog notice keeps this mean as the bulk
    temperature. Its cold-wall clearance is a second sample at the cold
    end of the stage band, in ``_stage_vapour_fog_notice``. This
    exchanger wall stays the band midpoint.
    """

    gas_inlet_K, wall_K, ntu = _exchanger_state(gas_inlet_K, wall_K, ntu)
    if ntu == 0.0:
        return gas_inlet_K
    return wall_K + (gas_inlet_K - wall_K) * (1.0 - math.exp(-ntu)) / ntu


# Optional condenser_geometry.alkali_freeze_out_cartridge keys. Absent
# keys flag the aerosol term; they are not filled with a default.
_ALKALI_CARTRIDGE_GEOMETRY_KEYS = (
    'baffle_spacing_m',
    'passage_count',
    'droplet_diameter_m',
    'droplet_density_kg_m3',
)
_ALKALI_TRAIN_ACCOUNT = 'process.condensation_train'


def _alkali_cartridge_geometry_from_setpoints(
    setpoints: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read declared cartridge geometry. Missing keys stay missing."""

    raw = (setpoints or {}).get('condenser_geometry', {}) or {}
    if not isinstance(raw, Mapping):
        return {}
    block = raw.get('alkali_freeze_out_cartridge', {})
    if not isinstance(block, Mapping):
        return {}
    return {
        key: block[key]
        for key in _ALKALI_CARTRIDGE_GEOMETRY_KEYS
        if key in block
    }


def equilibrium_capture_fraction(p_sat_pa: float, p_local_pa: float) -> float:
    """Equilibrium fraction of the local vapour a cold wall can hold.

    Premise. A wall in equilibrium with its own condensate supports
    P_sat(T_wall). The driving force left in the local gas is
    p_local - P_sat.

    Algebra. f_eq = (p_local - P_sat) / p_local = 1 - P_sat / p_local.

    Units. Both pressures are pascals, so f_eq is dimensionless.

    Limits. P_sat = 0 gives 1. P_sat >= p_local gives 0. p_local <= 0
    has no fraction and returns 0; the caller does not invent a pressure.
    """

    if p_local_pa <= 0.0:
        return 0.0
    if p_sat_pa <= 0.0:
        return 1.0
    return max(0.0, 1.0 - p_sat_pa / p_local_pa)


def vapour_entu_capture_fraction(f_eq: float, ntu_mass: float) -> float:
    """Vapour capture on an isothermal equilibrium wall.

    Premise. ``_stage_heat_exchanger_ntu`` returns the heat NTU,
    Le_self^(2/3) * k_c * A / Q. The mass NTU of the same exchanger is
    that heat NTU divided by Le_self^(2/3), which is k_c A / Q. The
    Lewis number is the carrier self-Lewis owner, not a second formula.

    Algebra. An isothermal wall exchanger has effectiveness
    1 - exp(-NTU_m). The equilibrium capacity of the wall is f_eq, so
    eta_v = f_eq * (1 - exp(-NTU_m)).

    Units. f_eq and NTU are dimensionless, so eta_v is dimensionless.

    Limits. NTU -> 0 gives 0. NTU -> infinity gives f_eq. f_eq = 0
    gives 0. This is not multiplied by a sticking coefficient: that
    factor belongs to the HKL series resistance, which this visit does
    not use.
    """

    if f_eq <= 0.0 or ntu_mass <= 0.0:
        return 0.0
    if not math.isfinite(ntu_mass):
        return max(0.0, min(1.0, f_eq))
    return f_eq * (1.0 - math.exp(-ntu_mass))


def cunningham_slip_correction(knudsen: float) -> float:
    """Davies 1945 slip correction. Kn = 2 lambda / d_p.

    C_c = 1 + Kn * (1.257 + 0.400 * exp(-1.10 / Kn)).
    The three numbers are the Davies correlation, not cartridge geometry.

    Limits. Kn = 0 is continuum and C_c = 1. Kn > 0 gives C_c > 1.
    Kn -> infinity gives C_c -> infinity.
    """

    if knudsen < 0.0 or (not math.isfinite(knudsen) and not math.isinf(knudsen)):
        raise ValueError('Knudsen number must be nonnegative')
    if knudsen == 0.0:
        return 1.0
    if math.isinf(knudsen):
        return math.inf
    return 1.0 + knudsen * (1.257 + 0.400 * math.exp(-1.10 / knudsen))


def stokes_number(
    *,
    droplet_diameter_m: float,
    droplet_density_kg_m3: float,
    gas_velocity_m_s: float,
    baffle_spacing_m: float,
    gas_viscosity_pa_s: float,
    cunningham: float,
) -> float:
    """Inertial impaction Stokes number, St = tau * U / L.

    Premise. Stokes drag on a sphere is 3 * pi * mu * d * v. The droplet
    mass is rho * pi * d^3 / 6. The stopping time is mass / (3 * pi * mu * d).

    Algebra. tau = rho * d^2 * C_c / (18 * mu). St = tau * U / L, where
    L is the baffle spacing, the length of the turn.

    Units. rho is kg/m^3, d is m, mu is Pa.s = kg/(m.s), so tau is s.
    U is m/s and L is m, so St is dimensionless. The 18 is that drag
    definition, not a fitted cartridge constant.

    Limits. d -> 0, U -> 0, or L -> infinity gives St -> 0: the droplet
    follows the gas. Large d or U gives St >> 1: the droplet cannot turn.
    """

    if baffle_spacing_m <= 0.0 or gas_viscosity_pa_s <= 0.0:
        raise ValueError('baffle spacing and viscosity must be positive')
    if droplet_diameter_m < 0.0 or droplet_density_kg_m3 < 0.0:
        raise ValueError('droplet diameter and density must be nonnegative')
    if cunningham < 0.0 or gas_velocity_m_s < 0.0:
        raise ValueError('Cunningham and velocity must be nonnegative')
    relaxation_s = (
        droplet_density_kg_m3
        * droplet_diameter_m ** 2
        * cunningham
        / (18.0 * gas_viscosity_pa_s)
    )
    return relaxation_s * gas_velocity_m_s / baffle_spacing_m


def single_row_impaction_efficiency(stokes: float) -> float:
    """Assumed single-row grade curve eta = St / (St + 1).

    This is not a measured cartridge curve and it is not the cyclone
    Lapple curve. It is the smallest curve with the required limits and
    no extra fitted constant.

    Limits. St -> 0 gives 0. St = 1 gives 1/2. St >> 1 gives 1.
    """

    if stokes <= 0.0:
        return 0.0
    if not math.isfinite(stokes):
        return 1.0
    return stokes / (stokes + 1.0)


def baffle_impaction_efficiency(stokes: float, passages: int) -> float:
    """n independent baffle rows. eta_n = 1 - (1 - eta_1)^n.

    Passage count comes from the caller. One row is the single-row curve.
    More rows can only raise capture. St -> 0 stays 0 for any finite n.
    St >> 1 is already 1 on the first row.
    """

    if isinstance(passages, bool) or not isinstance(passages, int) or passages < 1:
        raise ValueError('passage count must be a positive integer')
    eta_one = single_row_impaction_efficiency(stokes)
    if passages == 1 or eta_one <= 0.0 or eta_one >= 1.0:
        return eta_one
    return 1.0 - (1.0 - eta_one) ** passages


def cartridge_aerosol_efficiency(
    *,
    droplet_diameter_m: float,
    droplet_density_kg_m3: float,
    baffle_spacing_m: float,
    passage_count: int,
    gas_velocity_m_s: float,
    gas_viscosity_pa_s: float,
    mean_free_path_m: float,
) -> float:
    """Stokes impaction with Cunningham slip at the local mean free path."""

    if droplet_diameter_m <= 0.0:
        raise ValueError('droplet diameter must be positive')
    if mean_free_path_m < 0.0:
        raise ValueError('mean free path must be nonnegative')
    knudsen = 2.0 * mean_free_path_m / droplet_diameter_m
    slip = cunningham_slip_correction(knudsen)
    stokes = stokes_number(
        droplet_diameter_m=droplet_diameter_m,
        droplet_density_kg_m3=droplet_density_kg_m3,
        gas_velocity_m_s=gas_velocity_m_s,
        baffle_spacing_m=baffle_spacing_m,
        gas_viscosity_pa_s=gas_viscosity_pa_s,
        cunningham=slip,
    )
    return baffle_impaction_efficiency(stokes, passage_count)


def cartridge_capture_fraction(
    eta_vapour: float,
    f_eq: float,
    eta_aerosol: float | None,
    *,
    wall_is_fog: bool,
) -> float:
    """Book aerosol only on the equilibrium remainder, and only in fog.

    Premise. The vapour exchanger already removed eta_v of the inlet.
    Droplets can form only from vapour the wall has not taken, and only
    up to the equilibrium ceiling. Adding the impaction efficiency on
    top of eta_v would capture the same vapour twice.

    Algebra. eta = eta_v + (f_eq - eta_v) * eta_imp when the wall fog
    code says the molecular eta is not the capture. Otherwise eta = eta_v.

    Units. All three factors are dimensionless.

    Limits. No fog, or no evaluable impaction, leaves eta_v. eta_imp = 0
    leaves eta_v. eta_imp = 1 and fog gives f_eq, not eta_v + f_eq.
    St -> 0 is eta_imp = 0. St >> 1 and fog reaches the ceiling and stops.
    """

    if eta_aerosol is None or not wall_is_fog:
        return eta_vapour
    remainder = f_eq - eta_vapour
    if remainder <= 0.0 or eta_aerosol <= 0.0:
        return eta_vapour
    return eta_vapour + remainder * eta_aerosol


def sodium_melting_temperature_K_from_row(
    row: Mapping[str, Any] | None,
) -> float | None:
    """Na melting point from the solid-branch saturation owner, or None."""

    from engines.builtin.sodium_saturation import sodium_saturation_block

    block = sodium_saturation_block(row if isinstance(row, Mapping) else None)
    if not isinstance(block, Mapping):
        return None
    try:
        value = float(block.get('melting_temperature_K'))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0.0:
        return None
    return value


def alkali_cartridge_phase(
    species: str,
    melt_out_temperature_C: float | None,
    *,
    sodium_melting_temperature_K: float | None,
) -> tuple[str, tuple[str, ...]]:
    """Liquid or solid at the configured melt-out, or hold if a datum is missing.

    Na is liquid only at or above the melting temperature on its
    saturation block. K has no melting temperature in the vapour data:
    predict-and-flag, and treat the configured melt-out as liquid.
    Every other species stays solid. A missing melt-out holds the mass
    on the train.
    """

    if melt_out_temperature_C is None:
        return 'hold', ('melt_out_temperature_missing',)
    melt_out_C = float(melt_out_temperature_C)
    if not math.isfinite(melt_out_C):
        return 'hold', ('melt_out_temperature_missing',)
    if species == 'Na':
        if sodium_melting_temperature_K is None:
            return 'hold', ('sodium_melting_point_unavailable',)
        melting_C = (
            float(sodium_melting_temperature_K) - CELSIUS_TO_KELVIN_OFFSET
        )
        if melt_out_C >= melting_C:
            return 'liquid', ()
        return 'solid', ()
    if species == 'K':
        return 'liquid', (
            'potassium_melting_point_unavailable_owner_liquid_rule',
        )
    return 'solid', ()


@dataclass(frozen=True)
class AlkaliCartridgeSwingMove:
    """One ledger hop of the same-hour cartridge swing."""

    name: str
    debit_account: str
    credit_account: str
    species: str
    kg: float
    reason: str
    retarget_source: bool


def alkali_cartridge_swing_moves(
    product_kg: Mapping[str, float],
    *,
    melt_out_temperature_C: float | None,
    sodium_melting_temperature_K: float | None,
) -> tuple[tuple[AlkaliCartridgeSwingMove, ...], tuple[str, ...]]:
    """Accumulate, then melt liquids back to the train and park solids.

    The cartridge account receives every product and then gives it up
    in the same hour. Liquid Na and K return to the train. Everything
    else goes to the solid-residue account. A missing melt-out moves
    nothing.
    """

    from simulator.account_ids import (
        ALKALI_CARTRIDGE_ACCOUNT,
        ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
    )

    if melt_out_temperature_C is None:
        return (), ('melt_out_temperature_missing',)
    notices: list[str] = []
    moves: list[AlkaliCartridgeSwingMove] = []
    for species, raw_kg in product_kg.items():
        kg = float(raw_kg)
        if not math.isfinite(kg) or kg <= 0.0:
            continue
        phase, species_notices = alkali_cartridge_phase(
            str(species),
            melt_out_temperature_C,
            sodium_melting_temperature_K=sodium_melting_temperature_K,
        )
        for notice in species_notices:
            if notice not in notices:
                notices.append(notice)
        if phase == 'hold':
            continue
        moves.append(AlkaliCartridgeSwingMove(
            name=f'alkali_cartridge_accumulate_{species}',
            debit_account=_ALKALI_TRAIN_ACCOUNT,
            credit_account=ALKALI_CARTRIDGE_ACCOUNT,
            species=str(species),
            kg=kg,
            reason='alkali cartridge accumulates this hour of condensate',
            retarget_source=False,
        ))
        if phase == 'liquid':
            moves.append(AlkaliCartridgeSwingMove(
                name=f'alkali_cartridge_melt_out_{species}',
                debit_account=ALKALI_CARTRIDGE_ACCOUNT,
                credit_account=_ALKALI_TRAIN_ACCOUNT,
                species=str(species),
                kg=kg,
                reason='melt-out returns liquid alkali to the train',
                retarget_source=False,
            ))
        else:
            moves.append(AlkaliCartridgeSwingMove(
                name=f'alkali_cartridge_solid_residue_{species}',
                debit_account=ALKALI_CARTRIDGE_ACCOUNT,
                credit_account=ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
                species=str(species),
                kg=kg,
                reason='melt-out leaves this solid off the alkali product',
                retarget_source=True,
            ))
    return tuple(moves), tuple(notices)


def _cartridge_aerosol_efficiency_or_notice(
    geometry: Mapping[str, Any] | None,
    *,
    gas_inlet_K: float,
    wall_K: float,
    total_molar_flow_mol_s: float,
    total_pressure_pa: float,
    pipe_diameter_m: float,
    carrier_gas: str,
) -> tuple[float | None, tuple[str, ...]]:
    """Impaction efficiency, or a flag when the geometry is not declared.

    Velocity uses the throat area pi*(D/2)^2 from the pipe-diameter
    setpoint and Q = n_dot * R * T_in / P. The baffle spacing is the
    Stokes length, not a made-up passage width.
    """

    declared = dict(geometry or {})
    missing = [
        key for key in _ALKALI_CARTRIDGE_GEOMETRY_KEYS
        if key not in declared or declared[key] is None
    ]
    if missing:
        notices = [f'aerosol_unevaluable_missing_{key}' for key in missing]
        if 'droplet_diameter_m' in missing:
            notices.append(
                'droplet_diameter_unmeasured_nafog_cooling_rate_not_selected'
            )
        return None, tuple(notices)
    spacing_m = _deposition_finite_scalar(
        'baffle_spacing_m', declared['baffle_spacing_m'],
    )
    diameter_m = _deposition_finite_scalar(
        'droplet_diameter_m', declared['droplet_diameter_m'],
    )
    density = _deposition_finite_scalar(
        'droplet_density_kg_m3', declared['droplet_density_kg_m3'],
    )
    if spacing_m <= 0.0 or diameter_m <= 0.0 or density <= 0.0:
        raise DepositionInputRefusal(
            'alkali_cartridge_geometry',
            declared,
            'spacing, droplet diameter and droplet density must be positive',
        )
    passages = declared['passage_count']
    if isinstance(passages, bool) or not isinstance(passages, (int, float)):
        raise DepositionInputRefusal(
            'passage_count', passages, 'must be a positive integer',
        )
    if isinstance(passages, float) and not passages.is_integer():
        raise DepositionInputRefusal(
            'passage_count', passages, 'must be a positive integer',
        )
    passage_count = int(passages)
    if passage_count < 1:
        raise DepositionInputRefusal(
            'passage_count', passages, 'must be a positive integer',
        )
    if not math.isfinite(total_pressure_pa) or total_pressure_pa <= 0.0:
        return None, ('aerosol_unevaluable_no_pressure',)
    throat_m = _deposition_finite_scalar('pipe_diameter_m', pipe_diameter_m)
    if throat_m <= 0.0:
        raise DepositionInputRefusal(
            'pipe_diameter_m', throat_m, 'throat diameter must be positive',
        )
    flow_mol_s = _deposition_finite_scalar(
        'n_total_mol_s', total_molar_flow_mol_s,
    )
    if flow_mol_s < 0.0:
        raise DepositionInputRefusal(
            'n_total_mol_s', flow_mol_s, 'must be nonnegative',
        )
    carrier_key = _canonical_carrier_gas_key(carrier_gas)
    collision_m = COLLISION_DIAMETERS_M.get(carrier_key)
    if collision_m is None:
        raise DepositionInputRefusal(
            'collision_diameter_m',
            carrier_key,
            'carrier has no collision diameter',
        )
    film_K = _stage_film_temperature_K(gas_inlet_K, wall_K)
    # Existing air Sutherland owner. A carrier-specific viscosity is not
    # in that function; this call does not invent one.
    viscosity = dynamic_viscosity_sutherland_pa_s(film_K)
    mean_free_path_m = single_species_mean_free_path_m(
        total_pressure_pa, film_K, collision_m,
    )
    volumetric_m3_s = (
        flow_mol_s * GAS_CONSTANT_J_MOL_K * gas_inlet_K / total_pressure_pa
    )
    throat_area_m2 = math.pi * (throat_m / 2.0) ** 2
    velocity_m_s = volumetric_m3_s / throat_area_m2
    eta = cartridge_aerosol_efficiency(
        droplet_diameter_m=diameter_m,
        droplet_density_kg_m3=density,
        baffle_spacing_m=spacing_m,
        passage_count=passage_count,
        gas_velocity_m_s=velocity_m_s,
        gas_viscosity_pa_s=viscosity,
        mean_free_path_m=mean_free_path_m,
    )
    return eta, ('assumed_impaction_grade_curve',)


def _stage_heat_exchanger_ntu(
    *,
    area_m2: float,
    hydraulic_diameter_m: float,
    gas_inlet_K: float,
    wall_K: float,
    total_molar_flow_mol_s: float,
    total_pressure_pa: float,
    sherwood: float,
    carrier_gas: str,
) -> tuple[float, str | None]:
    """Heat-transfer NTU on the capture-law geometry.

    Premise. Chilton–Colburn equates the heat and mass j-factors:
        Nu / (Re Pr^{1/3}) = Sh / (Re Sc^{1/3}),
        Nu = Sh Pr^{1/3} / Sc^{1/3}.
    Le = alpha / D = Sc / Pr, so Pr^{1/3} / Sc^{1/3} = Le^{-1/3} and
        Nu = Sh Le^{-1/3}.
    h = Nu k_thermal / Dh and k_c = Sh D / Dh, so
        h / (rho cp k_c) = Le^{2/3}.
    NTU = h A / (n_dot cp). n_dot is the molar flow and cp the molar
    heat capacity; m_dot cp_mass is the same product. Then
        NTU = Le^{2/3} k_c A / Q,
    with Q = n_dot R T_in / P the inlet volumetric flow and
    m_dot = rho Q. The existing Sh (``_stirring_enhanced_sherwood``)
    is the laminar 3.66 times the square root of the radial stir
    factor. It carries no Schmidt number. k_c uses the carrier
    self-diffusion at the inlet film temperature, and the same Sherwood
    number as the capture law. Metal-vapour D_AB is not the bulk
    heat-transfer diffusivity. Le_self is the carrier's own α/D_self
    at that film (``_carrier_self_lewis_number``), so

        NTU = Le_self^{2/3} k_c A / Q.

    Le_self = 1, with notice ``heat_transfer_lewis_unity_assumed``,
    only when the carrier has no Cp segment. The Cp that enters Le_self
    is the one already in the repo, not a new constant:

    Kr and Ar, monatomic. NASA CEA thermo.inp, record Kr (Sugar 1991)
    and record Ar (Moore 1971 / Gordon 1999), in
    data/literature/extracts/nasa-cea-thermo.yaml. On 300–1000 K (Kr)
    and 200–1000 K (Ar) the coefficients are a = (0, 0, 2.5, 0, 0, 0, 0),
    so Cp/R = 2.5. docs/model-limitations.md states the same ideal-gas
    Cp = 5/2 R. The 1000–6000 K segments (Kr a3 = 2.500920585, Ar
    a3 = 2.500069401) evaluate to Cp/R = 2.500000 within 1e-6 from
    1000 K through 1923 K, so Cp = 2.5 * 8.31446261815324
    = 20.786157 J/mol/K.

    N2. The same file, record N2 (Gurvich 1978). The frozen-vibration
    diatomic limit is Cp = 7/2 R = 3.5 * 8.31446261815324
    = 29.100619 J/mol/K (docs/model-limitations.md; the same limit is
    the premise of thermal_train's low-temperature O2 cp). CEA at
    298.15 K on the 200–1000 K segment is Cp/R = 3.502834,
    Cp = 29.124184 J/mol/K. At process temperature the 1000–6000 K
    segment is Cp/R = a1 T^{-2} + a2 T^{-1} + a3 + a4 T + a5 T^2
    + a6 T^3 + a7 T^4 with a = (587712.406, -2239.249073, 6.06694922,
    -6.1396855e-4, 1.491806679e-7, -1.923105485e-11, 1.061954386e-15).
    At 1723.15 K that is Cp/R = 4.261335, Cp = 35.430713 J/mol/K.

    CO2. The same file, record CO2 (Gurvich 1991), 1000–6000 K,
    a = (117696.2419, -1788.791477, 8.29152319, -9.22315678e-5,
    4.86367688e-9, -1.891053312e-12, 6.33003659e-16). At 1723.15 K,
    Cp/R = 7.144486, Cp = 59.402559 J/mol/K.

    Unit check. D is m^2/s, Dh is m, k_c is m/s, A is m^2, Q is m^3/s,
    and NTU is dimensionless. D scales as 1/P and Q scales as 1/P, so
    NTU does not depend on pressure when the molar flow is fixed.

    Limits. No area, no molar flow, or no positive total pressure has
    no finite exchanger step, so NTU is 0 and the bulk temperature is
    unchanged. D_self <= 0, or a carrier with no Lennard-Jones row, is
    missing input: ``DepositionInputRefusal`` names ``self_diffusion_m2_s``
    or ``lennard_jones``. It is not NTU 0.
    The second return is the unity-Lewis notice, or None when Le_self
    was computed.
    """

    area_m2 = _deposition_finite_scalar('stage_area_m2', area_m2)
    if area_m2 <= 0.0:
        return 0.0, None
    hydraulic_diameter_m = _deposition_finite_scalar(
        'stage_hydraulic_diameter_m', hydraulic_diameter_m,
    )
    if hydraulic_diameter_m <= 0.0:
        raise DepositionInputRefusal(
            'stage_hydraulic_diameter_m',
            hydraulic_diameter_m,
            'must be positive',
        )
    total_molar_flow_mol_s = _deposition_finite_scalar(
        'n_total_mol_s', total_molar_flow_mol_s,
    )
    total_pressure_pa = _deposition_finite_scalar(
        'overhead_pressure_pa', total_pressure_pa,
    )
    sherwood = _deposition_finite_scalar('Sherwood', sherwood)
    if (
        total_molar_flow_mol_s <= 0.0
        or total_pressure_pa <= 0.0
        or sherwood <= 0.0
    ):
        return 0.0, None
    film_K = _stage_film_temperature_K(gas_inlet_K, wall_K)
    carrier_key = _canonical_carrier_gas_key(carrier_gas)
    if _LENNARD_JONES_PARAMS.get(carrier_key) is None:
        raise DepositionInputRefusal(
            'lennard_jones',
            carrier_key,
            'carrier has no Lennard-Jones row',
        )
    diffusivity_m2_s = _chapman_enskog_d_ab_m2_s(
        carrier_key,
        film_K,
        total_pressure_pa,
        carrier=carrier_key,
    )
    if not math.isfinite(diffusivity_m2_s) or diffusivity_m2_s <= 0.0:
        raise DepositionInputRefusal(
            'self_diffusion_m2_s',
            diffusivity_m2_s,
            'carrier self-diffusion must be positive',
        )
    lewis_number, lewis_notice = _carrier_self_lewis_number(
        carrier_key,
        film_K,
        total_pressure_pa,
    )
    volumetric_flow_m3_s = (
        total_molar_flow_mol_s
        * GAS_CONSTANT_J_MOL_K
        * gas_inlet_K
        / total_pressure_pa
    )
    if volumetric_flow_m3_s <= 0.0:
        return 0.0, None
    mass_transfer_coefficient_m_s = (
        sherwood * diffusivity_m2_s / hydraulic_diameter_m
    )
    ntu = (
        lewis_number ** (2.0 / 3.0)
        * mass_transfer_coefficient_m_s
        * area_m2
        / volumetric_flow_m3_s
    )
    return ntu, lewis_notice


def _species_molar_flow_mol_s(
    species: str,
    rate_kg_hr: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None,
) -> float:
    """mol/s from a kg/hr rate. Unknown molar mass contributes nothing."""

    try:
        rate = float(rate_kg_hr)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(rate) or rate <= 0.0:
        return 0.0
    try:
        mass_kg_per_molecule = _molecular_mass_kg_per_molecule(
            species,
            vapor_pressure_data=vapor_pressure_data,
        )
    except MolarMassUnavailable:
        return 0.0
    molar_mass_kg_per_mol = mass_kg_per_molecule * AVOGADRO
    if not math.isfinite(molar_mass_kg_per_mol) or molar_mass_kg_per_mol <= 0.0:
        return 0.0
    return rate / molar_mass_kg_per_mol / 3600.0


def _tracked_molar_flow_mol_s(
    species_kg_hr: Mapping[str, float],
    species_names: tuple[str, ...] | None,
    *,
    vapor_pressure_data: Mapping[str, Any] | None,
) -> float:
    if species_names is None:
        pairs = species_kg_hr.items()
    else:
        pairs = (
            (species, species_kg_hr.get(species, 0.0))
            for species in species_names
        )
    return math.fsum(
        _species_molar_flow_mol_s(
            str(species),
            rate,
            vapor_pressure_data=vapor_pressure_data,
        )
        for species, rate in pairs
    )


def _inlet_carrier_molar_flow_mol_s(
    inlet_species_kg_hr: Mapping[str, float],
    inlet_partials_pa: Mapping[str, float],
    total_pressure_pa: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None,
) -> tuple[float, tuple[str, ...] | None]:
    """Carrier mol/s, and which species count as the condensing vapour.

    The partial-pressure owner already split the inlet. sum(p_i) is the
    vapour pressure and P - sum(p_i) is the carrier. On that split
        n_carrier = n_vapour (P - sum p) / sum p.
    No partials means the flowing vapour is the whole mixture, so the
    carrier is zero and every species is tracked. sum(p) >= P likewise
    has no carrier remainder.
    """

    if not inlet_partials_pa:
        return 0.0, None
    species_names = tuple(str(species) for species in inlet_partials_pa
                          if species in inlet_species_kg_hr)
    if total_pressure_pa <= 0.0:
        return 0.0, species_names
    vapour_mol_s = _tracked_molar_flow_mol_s(
        inlet_species_kg_hr,
        species_names,
        vapor_pressure_data=vapor_pressure_data,
    )
    partial_sum_pa = math.fsum(
        float(inlet_partials_pa[species]) for species in species_names
    )
    if (
        vapour_mol_s <= 0.0
        or partial_sum_pa <= 0.0
        or total_pressure_pa - partial_sum_pa <= _partial_pressure_roundoff_pa(
            {species: inlet_partials_pa[species] for species in species_names},
            total_pressure_pa,
        )
    ):
        return 0.0, species_names
    return (
        vapour_mol_s * (total_pressure_pa - partial_sum_pa) / partial_sum_pa,
        species_names,
    )


def _stage_alpha_s(
    stage: CondensationStage,
    species: str,
    materials: Mapping[str, Any] | None = None,
) -> float:
    return float(_stage_alpha_record(
        stage,
        species,
        materials,
        T_K=_stage_midpoint_temperature_K(stage),
    )['alpha_s'])


def _alpha_entry_with_species(species: str, entry: Any) -> Any:
    if isinstance(entry, Mapping) and 'value_ref' in entry and 'species' not in entry:
        enriched = dict(entry)
        enriched['species'] = species
        return enriched
    return entry


def _alpha_entry_value(entry: Any) -> Any:
    species = str(entry.get('species', '')) if isinstance(entry, Mapping) else ''
    return _alpha_s_spec_from_entry(species, entry)


def _coerce_alpha_s(
    entry: Any,
    *,
    species: str = '',
    T_K: float | None = None,
    evaluation_out: MutableMapping[str, Any] | None = None,
) -> float:
    spec = _alpha_s_spec_from_entry(species, entry)
    if isinstance(spec, Mapping):
        if T_K is None:
            raise ValueError(f'alpha_s({species}): T_K required for T-form')
        context: dict[str, Any] = {'coefficient_spec': spec}
        value = _condensation_alpha_s(species, T_K, context)
        if evaluation_out is not None:
            evaluation_out.clear()
            evaluation_out.update(context.get('alpha_s_evaluation', {}))
        return value
    try:
        if not is_declared_real_scalar(spec, allow_numeric_str=True):
            raise TypeError
        alpha_value = float(spec)
    except (TypeError, ValueError):
        # b-149 instance 5: unparseable alpha previously became 0.0 and
        # silently killed sticking/condensation. Keep the zero (no behaviour
        # change) but emit a typed silent-zero note on evaluation_out.
        alpha_value = 0.0
        if evaluation_out is not None:
            from simulator.silent_zero import (
                CATEGORY_REFUSE,
                ZeroBecause,
                merge_notes_into_mapping,
                note_dict,
            )

            evaluation_out.clear()
            evaluation_out.update({
                'species': str(species),
                'alpha_s': 0.0,
                'alpha_s_form': 'unparseable_scalar',
                'alpha_s_temperature_K': T_K,
                'alpha_s_extrapolated': False,
                'alpha_s_unparseable': True,
                'alpha_s_raw_spec': repr(spec),
            })
            merge_notes_into_mapping(
                evaluation_out,
                [
                    note_dict(
                        ZeroBecause.UNPARSEABLE_SPEC,
                        site='condensation._coerce_alpha_s',
                        species=str(species),
                        field='alpha_s',
                        detail=(
                            'unparseable alpha_s spec coerced to 0.0; '
                            'silently kills sticking/condensation for this '
                            'species. Category-1 missing input — refuse '
                            'conversion deferred pending rebaseline.'
                        ),
                        doctrine_category=CATEGORY_REFUSE,
                    )
                ],
            )
        return 0.0
    if not math.isfinite(alpha_value):
        # Non-finite after parse: same silent-zero class as unparseable.
        if evaluation_out is not None:
            from simulator.silent_zero import (
                CATEGORY_REFUSE,
                ZeroBecause,
                merge_notes_into_mapping,
                note_dict,
            )

            evaluation_out.clear()
            evaluation_out.update({
                'species': str(species),
                'alpha_s': 0.0,
                'alpha_s_form': 'nonfinite_scalar',
                'alpha_s_temperature_K': T_K,
                'alpha_s_extrapolated': False,
                'alpha_s_unparseable': True,
                'alpha_s_raw_spec': repr(spec),
            })
            merge_notes_into_mapping(
                evaluation_out,
                [
                    note_dict(
                        ZeroBecause.UNPARSEABLE_SPEC,
                        site='condensation._coerce_alpha_s',
                        species=str(species),
                        field='alpha_s',
                        detail=(
                            'non-finite alpha_s coerced to 0.0 '
                            f'(raw={spec!r}); category-1 unparseable_spec'
                        ),
                        doctrine_category=CATEGORY_REFUSE,
                    )
                ],
            )
        return 0.0
    value = max(0.0, min(1.0, alpha_value))
    if evaluation_out is not None:
        evaluation_out.clear()
        evaluation_out.update({
            'species': str(species),
            'alpha_s': value,
            'alpha_s_form': 'scalar',
            'alpha_s_temperature_K': T_K,
            'alpha_s_extrapolated': False,
        })
    return value


def _required_record_alpha_s(
    record: Mapping[str, Any],
    *,
    species: str,
    site: str,
) -> float:
    """Read a recorded sticking coefficient, refusing absence (b-311).

    A record that never carried a coefficient is an UNKNOWN, not a measured
    perfectly non-sticking surface. Refuse (category 1, same named refusal
    as b-304) when the ``alpha_s`` key is absent/``None``, or when
    ``_coerce_alpha_s`` minted the value out of an unparseable spec
    (``alpha_s_unparseable`` marker) — both previously read as a clean
    0.0 at the deposition sites. An explicitly configured 0.0 remains the
    category-3 real limit and passes through.
    """
    raw = record.get('alpha_s')
    if raw is None:
        raise DepositionInputRefusal(
            'alpha_s',
            raw,
            f'{site}: no sticking coefficient recorded for {species}; '
            'absence is not a measured non-sticking surface',
        )
    if bool(record.get('alpha_s_unparseable', False)):
        raise DepositionInputRefusal(
            'alpha_s',
            record.get('alpha_s_raw_spec', raw),
            f'{site}: unparseable sticking coefficient spec for {species} '
            'was coerced to 0.0; an unknown coefficient is not a measured '
            'non-sticking surface',
        )
    return _deposition_finite_scalar('alpha_s', raw)


def _alpha_record(
    *,
    species: str,
    entry: Any,
    source: str,
    T_K: float | None = None,
    liner_material: str = '',
    segment: PipeSegment | None = None,
    source_class: str = 'assumption_ungrounded_fitted_coefficient',
    status: str = 'proxy',
    output_status: str = 'uncertainty_only',
) -> dict[str, Any]:
    evaluation: dict[str, Any] = {}
    record: dict[str, Any] = {
        'species': str(species),
        'alpha_s': _coerce_alpha_s(
            _alpha_entry_with_species(species, entry),
            species=species,
            T_K=T_K,
            evaluation_out=evaluation,
        ),
        'source': source,
        'source_class': source_class,
        'status': status,
        'output_status': output_status,
    }
    if evaluation:
        record.update(evaluation)
    entry = _alpha_entry_with_species(species, entry)
    ref_record = _sticking_entry_ref_record(species, entry)
    if ref_record is not None:
        record.update(_sticking_record_payload(ref_record))
        record['value_ref'] = entry.get('value_ref')
        record['material_source'] = source
    if liner_material:
        record['liner_material'] = str(liner_material)
    if segment is not None:
        record['segment'] = str(segment.name)
    if isinstance(entry, Mapping):
        for key in (
            'source',
            'source_class',
            'status',
            'output_status',
            'uncertainty_flag',
            'basis',
        ):
            value = entry.get(key)
            if value not in (None, ''):
                record[key] = value
    record.update(_material_alpha_certification_payload(
        entry,
        record,
        source=source,
    ))
    if record.get('alpha_s_cold_wall_condensation') is True:
        record.update(_cold_wall_condensation_record_payload(species, record))
    spec = _alpha_s_spec_from_entry(species, entry)
    if isinstance(spec, Mapping):
        record['alpha_s_coefficient_spec'] = dict(spec)
    if (
        bool(record.get('alpha_s_extrapolated', False))
        and not bool(record.get('alpha_s_cold_wall_condensation', False))
    ):
        # Fail-closed category 2: keep the computed coefficient and mark its
        # consumption. A cited fit used outside its domain cannot certify the
        # wall mass it drives.
        record['alpha_s_domain_status'] = 'out_of_domain'
        record['output_status'] = 'status_bearing'
        record['alpha_s_authoritative_at_temperature'] = False
        if (
            species == 'Fe'
            and record.get('value_ref')
            == f'{STICKING_VALUE_REF_PREFIX}Fe.value'
            and isinstance(spec, Mapping)
            and spec.get('form') == 'scalar'
            and T_K is not None
        ):
            # Fe uses the owner's adopted scalar form: alpha_s = 0.02, the
            # high side of the five Costa & Jacobson Fe+ points over 1700–1800 K.
            # The presentation supplies no alpha(T) equation, so extrapolating
            # that adopted form means keeping its scalar value, not fitting the
            # digitized scatter. At 1523.15 K the value remains 0.02, 176.85 K
            # below the certified band; 0.02 is already in (0, 1], so the
            # physical clamp is checked but not engaged.
            raw_alpha = float(record['alpha_s'])
            positive_floor = math.nextafter(0.0, 1.0)
            bounded_alpha = min(1.0, max(positive_floor, raw_alpha))
            bound_engaged = bounded_alpha != raw_alpha
            record['alpha_s'] = bounded_alpha
            record['alpha_s_domain_status'] = 'extrapolated'
            record['authority_level'] = 'extrapolated'
            record['alpha_s_physical_bound_engaged'] = bound_engaged
            valid_band = _valid_temperature_range_K(
                record.get('alpha_s_valid_range_K')
            )
            if valid_band is not None:
                valid_low, valid_high = valid_band
                source_fit = {
                    'form': 'scalar',
                    'value': raw_alpha,
                    'source_id': 'kems-007-costa-2015',
                    'source': record.get('source'),
                    'source_url': record.get('source_url'),
                }
                record['alpha_s_extrapolation_notice'] = {
                    'certified_band_K': valid_band,
                    'temperature_used_K': float(T_K),
                    'distance_below_band_K': max(0.0, valid_low - float(T_K)),
                    'distance_above_band_K': max(0.0, float(T_K) - valid_high),
                    'authority_level': 'extrapolated',
                    'source_fit': source_fit,
                    'physical_bound': {
                        'lower_exclusive': 0.0,
                        'upper_inclusive': 1.0,
                    },
                    'bound_engaged': bound_engaged,
                }
    elif record.get('alpha_s_valid_range_K') is not None:
        record['alpha_s_domain_status'] = 'in_domain'
        record['alpha_s_authoritative_at_temperature'] = True
    return record


def _wall_material_config(
    materials: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    surfaces = _materials_source(materials).get('wall_surfaces', {}) or {}
    if not isinstance(surfaces, Mapping):
        return {}
    config = surfaces.get('interstage_duct', {}) or {}
    return config if isinstance(config, Mapping) else {}


def _wall_alpha_s(
    species: str,
    materials: Mapping[str, Any] | None = None,
    *,
    segment: PipeSegment | None = None,
    T_K: float | None = None,
) -> float:
    # b-311 class closure: the sole caller is the per-segment wall-flux
    # query (accounting/queries.py), which treats ``alpha_s <= 0.0`` as a
    # clean zero. Absence/unparseable must refuse here rather than read as
    # a measured non-sticking surface downstream.
    return _required_record_alpha_s(
        _wall_alpha_record(
            species,
            materials,
            segment=segment,
            T_K=T_K,
        ),
        species=species,
        site='wall_alpha_s',
    )


def _sidecar_alpha_record(species: str, T_K: float | None = None) -> dict[str, Any]:
    value_ref = (
        STICKING_FE_CONDENSATION_VALUE_REF
        if str(species) == 'Fe'
        else (
            f'{STICKING_VALUE_REF_PREFIX}{species}.value'
            if species in STICKING_COEFF
            else STICKING_UNKNOWN_REF
        )
    )
    return _alpha_record(
        species=species,
        entry={
            'species': species,
            'value_ref': value_ref,
        },
        source=(
            'data/literature/vacuum_pyrolysis_sticking.yaml::species.'
            f'{species}'
        ),
        T_K=T_K,
    )


def _stage_alpha_record(
    stage: CondensationStage,
    species: str,
    materials: Mapping[str, Any] | None = None,
    *,
    T_K: float | None = None,
) -> dict[str, Any]:
    if T_K is None:
        T_K = _stage_midpoint_temperature_K(stage)
    config = _stage_material_config(stage, materials)
    alpha_by_species = config.get('alpha_s_by_species', {}) or {}
    entry = (
        alpha_by_species.get(species)
        if isinstance(alpha_by_species, Mapping)
        else None
    )
    # An explicit null / absent stage entry falls back to the grounded sidecar
    # record (matching the pre-record _stage_alpha_s behaviour); only a present
    # non-None material entry overrides it.
    if entry is not None:
        record = _alpha_record(
            species=species,
            entry=entry,
            source=(
                'data/materials.yaml::stages.'
                f'{stage.stage_number}.alpha_s_by_species.{species}'
            ),
            T_K=T_K,
            source_class='material_stage_alpha',
        )
        record['stage_number'] = int(stage.stage_number)
        return record
    record = _sidecar_alpha_record(species, T_K=T_K)
    record['stage_number'] = int(stage.stage_number)
    return record


def _wall_alpha_record(
    species: str,
    materials: Mapping[str, Any] | None = None,
    *,
    segment: PipeSegment | None = None,
    T_K: float | None = None,
) -> dict[str, Any]:
    if T_K is None and segment is not None:
        T_K = max(
            float(segment.wall_temperature_C) + CELSIUS_TO_KELVIN_OFFSET,
            1.0,
        )
    config = _wall_material_config(materials)
    alpha_by_species = config.get('alpha_s_by_species', {}) or {}
    if segment is not None and getattr(segment, 'liner_material', ''):
        liner_material = str(segment.liner_material)
        material_config = _liner_material_config(liner_material, materials)
        material_alpha = material_config.get('alpha_s_by_species', {}) or {}
        if (
            isinstance(material_alpha, Mapping)
            and material_alpha.get(species) is not None
        ):
            return _alpha_record(
                species=species,
                entry=material_alpha.get(species),
                source=(
                    'data/materials.yaml::liner_materials.'
                    f'{liner_material}.alpha_s_by_species.{species}'
                ),
                T_K=T_K,
                liner_material=liner_material,
                segment=segment,
                source_class='material_liner_alpha',
            )
    if (
        isinstance(alpha_by_species, Mapping)
        and alpha_by_species.get(species) is not None
    ):
        return _alpha_record(
            species=species,
            entry=alpha_by_species.get(species),
            source=(
                'data/materials.yaml::wall_surfaces.interstage_duct.'
                f'alpha_s_by_species.{species}'
            ),
            T_K=T_K,
            liner_material=str(config.get('liner_material') or ''),
            segment=segment,
        )
    liner_material = str(config.get('liner_material') or '')
    if liner_material:
        material_config = _liner_material_config(liner_material, materials)
        material_alpha = material_config.get('alpha_s_by_species', {}) or {}
        if (
            isinstance(material_alpha, Mapping)
            and material_alpha.get(species) is not None
        ):
            return _alpha_record(
                species=species,
                entry=material_alpha.get(species),
                source=(
                    'data/materials.yaml::liner_materials.'
                    f'{liner_material}.alpha_s_by_species.{species}'
                ),
                T_K=T_K,
                liner_material=liner_material,
                segment=segment,
                source_class='material_liner_alpha',
            )
    return _sidecar_alpha_record(species, T_K=T_K)




def _liner_material_config(
    material: str,
    materials: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    liner_materials = _materials_source(materials).get('liner_materials', {}) or {}
    if not isinstance(liner_materials, Mapping):
        return {}
    config = liner_materials.get(material, {}) or {}
    return config if isinstance(config, Mapping) else {}


def _default_pipe_surface_area_m2() -> float:
    from simulator.equipment import PipeSpec

    pipe = PipeSpec()
    if pipe.surface_area_m2 > 0.0:
        return float(pipe.surface_area_m2)
    return math.pi * float(pipe.diameter_m) * float(pipe.length_m)


def _record_antoine_extrapolation(
    species: str,
    T_K: float,
    data: Mapping[str, Any],
    coefficient_block: str | None = None,
    *,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None,
    antoine_extrapolation_warnings: list[str] | None,
) -> None:
    from engines.builtin.vapor_pressure import (
        _coefficient_mapping,
        vapor_pressure_valid_range_K,
    )

    valid_range = vapor_pressure_valid_range_K(
        data,
        coefficient_block,
        temperature_K=T_K,
    )
    if not (isinstance(valid_range, (list, tuple)) and len(valid_range) == 2):
        return
    try:
        valid_low = float(valid_range[0])
        valid_high = float(valid_range[1])
    except (TypeError, ValueError):
        return
    if not (
        math.isfinite(valid_low)
        and math.isfinite(valid_high)
        and valid_low <= valid_high
    ):
        return
    if valid_low <= T_K <= valid_high:
        return

    record = {
        'temperature_K': T_K,
        'valid_range_K': (valid_low, valid_high),
        'authority_level': 'extrapolated',
        'reason': 'wall_saturation_pressure_out_of_validated_range',
        'status': 'extrapolated',
    }
    # The selector already chose the flank and attached the gap flag.
    # Copy that flag onto the extrapolation record. Do not re-decide
    # which phase the temperature belongs to.
    selected = _coefficient_mapping(
        data,
        coefficient_block,
        temperature_K=T_K,
    )
    if isinstance(selected, Mapping) and selected.get("gap_band_K") is not None:
        record["reason"] = str(
            selected.get("selection_refusal") or record["reason"]
        )
        record["segment_used"] = selected.get("segment_used")
        record["segment_choice"] = selected.get("segment_choice")
        record["certified_band_K"] = tuple(
            float(value) for value in selected["certified_band_K"]
        )
        record["gap_band_K"] = tuple(
            float(value) for value in selected["gap_band_K"]
        )
        record["left_segment_band_K"] = tuple(
            float(value) for value in selected["left_segment_band_K"]
        )
        record["right_segment_band_K"] = tuple(
            float(value) for value in selected["right_segment_band_K"]
        )
        if selected.get("transition_temperature_K") is not None:
            record["transition_temperature_K"] = float(
                selected["transition_temperature_K"]
            )
    if antoine_extrapolations is not None:
        existing_records = [
            existing
            for key, existing in antoine_extrapolations.items()
            if str(key).split("#", 1)[0] == species
        ]
        if not any(dict(existing) == record for existing in existing_records):
            key = species
            if key in antoine_extrapolations:
                suffix = 2
                while f'{species}#{suffix}' in antoine_extrapolations:
                    suffix += 1
                key = f'{species}#{suffix}'
            antoine_extrapolations[key] = record
    if antoine_extrapolation_warnings is not None:
        temperature_text = f"{T_K:.3f}".rstrip('0').rstrip('.')
        warning = (
            f"{species} metal Antoine fit extrapolated beyond "
            f"valid_range_K [{valid_low:g}, {valid_high:g}] at "
            f"{temperature_text} K"
        )
        if warning not in antoine_extrapolation_warnings:
            antoine_extrapolation_warnings.append(warning)


def _store_saturation_extrapolation(
    species: str,
    record: Mapping[str, Any],
    *,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None,
    antoine_extrapolation_warnings: list[str] | None,
    warning: str,
) -> None:
    if antoine_extrapolations is not None:
        existing_records = [
            existing
            for key, existing in antoine_extrapolations.items()
            if str(key).split("#", 1)[0] == species
        ]
        if not any(dict(existing) == dict(record) for existing in existing_records):
            key = species
            if key in antoine_extrapolations:
                suffix = 2
                while f"{species}#{suffix}" in antoine_extrapolations:
                    suffix += 1
                key = f"{species}#{suffix}"
            antoine_extrapolations[key] = dict(record)
    if antoine_extrapolation_warnings is not None and warning not in antoine_extrapolation_warnings:
        antoine_extrapolation_warnings.append(warning)


def _pure_sodium_saturation_pa(
    species: str,
    T_K: float,
    data: Mapping[str, Any],
    *,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None,
    antoine_extrapolation_warnings: list[str] | None,
) -> float | None:
    """Wall P_sat from the one pure-Na owner, or None when the row has none."""

    from engines.builtin.sodium_saturation import (
        SodiumSaturationError,
        sodium_saturation_block,
        sodium_saturation_pressure,
    )

    block = sodium_saturation_block(data)
    if block is None:
        return None
    try:
        saturation = sodium_saturation_pressure(block, T_K)
    except SodiumSaturationError as exc:
        raise DepositionInputRefusal(
            "pure_component_saturation",
            species,
            str(exc),
        ) from exc
    if saturation.authority == "extrapolated":
        low, high = saturation.certified_range_K
        try:
            temperature = float(T_K)
        except (TypeError, ValueError):
            temperature = T_K
        temperature_text = f"{temperature:.3f}".rstrip("0").rstrip(".")
        warning = (
            f"{species} metal saturation fit extrapolated beyond "
            f"valid_range_K [{low:g}, {high:g}] at {temperature_text} K"
        )
        if saturation.notice:
            warning = f"{warning}. {saturation.notice}"
        _store_saturation_extrapolation(
            species,
            {
                "temperature_K": temperature,
                "valid_range_K": saturation.certified_range_K,
                "authority_level": "extrapolated",
                "reason": "wall_saturation_pressure_out_of_validated_range",
                "status": "extrapolated",
                "notice": saturation.notice,
            },
            antoine_extrapolations=antoine_extrapolations,
            antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            warning=warning,
        )
    return saturation.pressure_pa


def _declared_wall_saturation_pressure_pa(
    species: str,
    T_K: float,
    data: Mapping[str, Any],
    *,
    wall_pO2_Pa: float | None,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
    antoine_extrapolation_warnings: list[str] | None = None,
    diagnostic_out: MutableMapping[str, Any] | None = None,
) -> float | None:
    """Wall-law Psat for a species that declares ``wall_reactions``.

    Returns None when the row has no block, so the caller keeps the legacy
    pure-component curve. A declared block that cannot be evaluated raises
    ``WallSaturationPressureRefusal`` with the law's reason. It does not
    fall through to a source-exponent refusal or to Psat = 0.

    The Gibbs algebra stays in ``wall_saturation_pressure_pa``. This
    function only chooses the species row, the temperature, and the parcel
    pO2, then translates the law's refusal onto the deposition boundary.
    """

    from simulator.vapour_rail.nasa_cea import NasaCeaError, WallSaturationLawRefusal
    from simulator.vapour_rail.wall_saturation import (
        resolve_wall_saturation,
        wall_reactions_declaration,
    )

    try:
        declaration = wall_reactions_declaration(data)
    except WallSaturationLawRefusal as exc:
        temperature = float(T_K) if isinstance(T_K, (int, float)) else float("nan")
        raise WallSaturationPressureRefusal(species, temperature, exc.reason) from exc
    if declaration is None:
        return None
    temperature = _deposition_finite_scalar("T_wall_K", T_K)
    if temperature <= 0.0:
        raise DepositionInputRefusal(
            "T_wall_K",
            temperature,
            "must be above absolute zero",
        )
    try:
        resolved = resolve_wall_saturation(
            data,
            species_id=species,
            T_K=temperature,
            pO2_Pa=wall_pO2_Pa,
        )
    except WallSaturationLawRefusal as exc:
        raise WallSaturationPressureRefusal(
            species, temperature, exc.reason,
        ) from exc
    except NasaCeaError as exc:
        raise WallSaturationPressureRefusal(
            species, temperature, "wall_saturation_law_refused",
        ) from exc
    extrapolated = [
        participant for participant in resolved.participants
        if participant.authority_level == "extrapolated"
    ]
    used_pfree_route = "wall_pO2_unknown_pO2_free_route_used" in resolved.notices
    if extrapolated or used_pfree_route:
        if extrapolated:
            first = extrapolated[0]
            valid_range = first.valid_range_K
            record = {
                "temperature_K": temperature,
                "valid_range_K": valid_range,
                "status": "extrapolated",
                "authority_level": "extrapolated",
                "reason": "wall_condensation_thermo_extrapolated",
                "reaction_id": resolved.reaction_id,
                "notices": list(resolved.notices),
                "thermo_sources": [
                    {
                        "role": participant.role,
                        "species": participant.species,
                        "record_id": participant.record_id,
                        "valid_range_K": participant.valid_range_K,
                    }
                    for participant in extrapolated
                ],
            }
            warning = (
                f"{species} wall saturation extrapolated beyond "
                f"valid_range_K {valid_range} at {temperature:g} K"
            )
        else:
            record = {
                "temperature_K": temperature,
                "status": "status_bearing",
                "authority_level": "status_bearing",
                "reason": "wall_pO2_unknown_pO2_free_route_used",
                "reaction_id": resolved.reaction_id,
                "notices": list(resolved.notices),
            }
            warning = (
                f"{species} wall saturation uses the flagged pO2-free "
                "route because wall pO2 is unknown"
            )
        _store_saturation_extrapolation(
            species,
            record,
            antoine_extrapolations=antoine_extrapolations,
            antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            warning=warning,
        )
        if diagnostic_out is not None:
            diagnostic_out["wall_saturation_pressure_notice"] = dict(record)
    return float(resolved.pressure_Pa)


def _species_declares_wall_reactions(
    species: str,
    vapor_pressure_data: Mapping[str, Any] | None,
) -> bool:
    """True when the species row has a wall-reaction block.

    An ill-typed block is still declared: the law refuses it, and the
    deposition backstop must not replace that refusal with Psat = 0.
    """

    from simulator.vapour_rail.nasa_cea import WallSaturationLawRefusal
    from simulator.vapour_rail.wall_saturation import wall_reactions_declaration

    data = _species_vapor_data(species, vapor_pressure_data=vapor_pressure_data)
    try:
        return wall_reactions_declaration(data) is not None
    except WallSaturationLawRefusal:
        return True


def _wall_reaction_booking_aggregates(
    reaction_legs: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Rebuild every wall-booking total from its ordered reaction legs."""

    booking = {
        "baffle_products_mol": {},
        "baffle_products_mol_by_stage": {},
        "baffle_oxygen_debit_mol": 0.0,
        "baffle_oxygen_credit_mol": 0.0,
        "wall_products_mol_by_account": {},
        "wall_oxygen_debit_mol": 0.0,
        "wall_oxygen_credit_mol": 0.0,
    }
    for leg in reaction_legs:
        surface = str(leg.get("surface") or "")
        products = dict(leg.get("products_mol") or {})
        debit = float(leg.get("oxygen_debit_mol") or 0.0)
        credit = float(leg.get("oxygen_credit_mol") or 0.0)
        if surface == "baffle":
            stage_products = booking["baffle_products_mol_by_stage"].setdefault(
                str(leg.get("stage_key")), {},
            )
            for product, mol in products.items():
                value = float(mol)
                if value > 0.0:
                    key = str(product)
                    booking["baffle_products_mol"][key] = (
                        booking["baffle_products_mol"].get(key, 0.0) + value
                    )
                    stage_products[key] = stage_products.get(key, 0.0) + value
            booking["baffle_oxygen_debit_mol"] += debit
            booking["baffle_oxygen_credit_mol"] += credit
        elif surface == "wall":
            account = str(leg.get("account"))
            account_products = booking["wall_products_mol_by_account"].setdefault(
                account, {},
            )
            for product, mol in products.items():
                value = float(mol)
                if value > 0.0:
                    key = str(product)
                    account_products[key] = account_products.get(key, 0.0) + value
            booking["wall_oxygen_debit_mol"] += debit
            booking["wall_oxygen_credit_mol"] += credit
        else:
            raise ValueError(f"unsupported wall-reaction surface: {surface!r}")
    return booking


def _empty_wall_reaction_booking() -> dict[str, Any]:
    booking = {"reaction_legs": []}
    booking.update(_wall_reaction_booking_aggregates(()))
    return booking


def _assign_declared_wall_capture(
    species: str,
    captured_mol: float,
    *,
    T_K: float,
    p_local_pa: float | None,
    pO2_Pa: float | None,
    oxygen_mol: float,
    vapor_pressure_data: Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], float, float] | None:
    """Assign a transported capture to the saturation ladder.

    Returns None when the species has no wall-reaction block. Otherwise
    ``(legs, oxygen_mol_remaining, unbooked_mol)``.

    Premise. The transport integral already used the lowest saturation
    pressure. This assigns that captured extent to the same reactions.
    It does not recompute K.

    Transport uses the minimum P_sat, often the near-zero oxidative route at
    trace pO2. This walk bounds each oxidative leg by the O2 already committed
    to this route and lets the remaining vapor fall through the saturation
    ladder. The complete tick reservation later applies one shared factor to
    these legs and Stage-3 alkali uptake using the exact batch-start ledger.
    Forecast O2 is not fed back to erase the transport response (d-402).

    For n_v mol captured and a = ν_O2/ν_v mol O2 per mol vapour, this walk
    takes min(n_remaining, n_O2/a) mol on an oxidative leg and books
    n_take*a mol O2. The remaining vapor is offered to the next reaction only
    when that reaction is also supersaturated. These booked legs join the
    Stage-3 and other carrier demands in the batch reservation, which applies
    one shared extent factor. A leg with ν_O2 <= 0 takes the remaining
    supersaturated vapor without spending O2; an O2 credit adds
    |ν_O2/ν_v| mol O2 per mol vapour to the ledger proposal (not to the
    spendable start balance). Anything left is unbooked vapor, not a deposit.

    Units. Extents, O2 demand and availability are mol; the stoichiometric
    ratio is mol O2 per mol vapor, and the common extent factor is
    dimensionless. Pressures are pascals. At zero available O2, the later
    reservation keeps oxidative vapor unreacted while oxygen-independent
    legs remain eligible.
    """

    from simulator.vapour_rail.nasa_cea import NasaCeaError, WallSaturationLawRefusal
    from simulator.vapour_rail.wall_saturation import (
        ranked_wall_saturations,
        wall_reactions_declaration,
    )

    data = _species_vapor_data(species, vapor_pressure_data=vapor_pressure_data)
    try:
        declaration = wall_reactions_declaration(data)
    except WallSaturationLawRefusal as exc:
        raise WallSaturationPressureRefusal(species, float(T_K), exc.reason) from exc
    if declaration is None:
        return None
    if captured_mol <= 0.0:
        return [], oxygen_mol, 0.0
    if p_local_pa is None or not math.isfinite(p_local_pa) or p_local_pa < 0.0:
        raise WallSaturationPressureRefusal(
            species, float(T_K), "saturation_pressure_unavailable",
        )
    try:
        ladder = ranked_wall_saturations(
            data, species_id=species, T_K=float(T_K), pO2_Pa=pO2_Pa,
        )
    except WallSaturationLawRefusal as exc:
        raise WallSaturationPressureRefusal(species, float(T_K), exc.reason) from exc
    except NasaCeaError as exc:
        raise WallSaturationPressureRefusal(
            species, float(T_K), "wall_saturation_law_refused",
        ) from exc
    remaining = captured_mol
    legs: list[dict[str, Any]] = []
    for reaction in ladder:
        if remaining <= 0.0:
            break
        if not reaction.pressure_Pa < p_local_pa:
            break
        o2_per = float(reaction.o2_mol_per_mol_vapour)
        if o2_per > 0.0:
            if oxygen_mol <= 0.0:
                continue
            capacity = oxygen_mol / o2_per
            if capacity < remaining:
                capacity = math.nextafter(capacity, 0.0)
            take = min(remaining, max(0.0, capacity))
            if take <= 0.0:
                continue
            debit = take * o2_per
            oxygen_mol -= debit
            credit = 0.0
        else:
            take = remaining
            debit = 0.0
            credit = take * (-o2_per) if o2_per < 0.0 else 0.0
            # This credit is part of a proposal, not committed inventory.
            # Book it, but do not lend it to a later carrier's capture.
        products = {
            str(product): take * float(ratio)
            for product, ratio in reaction.products_mol_per_mol_vapour
            if take * float(ratio) > 0.0
        }
        legs.append({
            "reaction_id": reaction.reaction_id,
            "notices": reaction.notices,
            "products_mol": products,
            "oxygen_debit_mol": debit,
            "oxygen_credit_mol": credit,
            "vapour_mol": take,
        })
        remaining -= take
    return legs, oxygen_mol, remaining


def _keep_declared_wall_deposit(
    species: str,
    deposit_kg: float,
    *,
    surface: str,
    T_K: float,
    p_local_pa: float | None,
    pO2_Pa: float | None,
    oxygen_mol: float,
    vapor_pressure_data: Mapping[str, Any] | None,
    registry: Mapping[str, Any],
    bookings: dict[str, dict[str, Any]],
    stage_key: str | None = None,
    account: str | None = None,
) -> tuple[float, float]:
    """Assign captured vapor to its declared wall-reaction ladder.

    The returned oxygen balance is the walk balance after the assigned
    oxidative wall legs' debits. Stage-3 does not debit this walk balance; the
    batch owner reserves all recorded oxygen-consuming legs together before
    any route commits. A
    species with no wall block is unchanged. A declared ladder that leaves
    vapor unbooked returns that mass to the flowing stream.
    """

    from simulator.accounting.formulas import resolve_species_formula

    if not _species_declares_wall_reactions(species, vapor_pressure_data):
        return deposit_kg, oxygen_mol
    molar_mass = resolve_species_formula(
        species, registry,
    ).molar_mass_kg_per_mol()
    if molar_mass <= 0.0:
        raise WallSaturationPressureRefusal(
            species, float(T_K), "saturation_pressure_unavailable",
        )
    captured_mol = deposit_kg / molar_mass
    assigned = _assign_declared_wall_capture(
        species,
        captured_mol,
        T_K=T_K,
        p_local_pa=p_local_pa,
        pO2_Pa=pO2_Pa,
        oxygen_mol=oxygen_mol,
        vapor_pressure_data=vapor_pressure_data,
    )
    if assigned is None:
        return deposit_kg, oxygen_mol
    legs, oxygen_mol, unbooked_mol = assigned
    if legs:
        booking = bookings.setdefault(species, _empty_wall_reaction_booking())
        for leg in legs:
            booking.setdefault("reaction_legs", []).append({
                **leg, "surface": surface, "stage_key": stage_key, "account": account,
            })
        booking.update(_wall_reaction_booking_aggregates(booking["reaction_legs"]))
    kept_mol = max(0.0, captured_mol - unbooked_mol)
    return kept_mol * molar_mass, oxygen_mol


def _antoine_psat_pa(
    species: str,
    T_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
    antoine_extrapolation_warnings: list[str] | None = None,
    enforce_hot_train_applicability: bool = True,
    wall_pO2_Pa: float | None = None,
    diagnostic_out: MutableMapping[str, Any] | None = None,
) -> float | None:
    if enforce_hot_train_applicability:
        _assert_condensation_applicable(
            species,
            vapor_pressure_data=vapor_pressure_data,
        )
    data = _species_vapor_data(
        species,
        vapor_pressure_data=vapor_pressure_data,
    )
    sodium_pressure = _pure_sodium_saturation_pa(
        species,
        T_K,
        data,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_extrapolation_warnings,
    )
    if sodium_pressure is not None:
        return sodium_pressure
    # One call covers both former refusal sites: the source-exponent gate
    # (no legacy Antoine) and the empty wall fit (SiO's legacy block skipped
    # that gate). A species with a wall-reaction block never reaches either.
    wall_pressure = _declared_wall_saturation_pressure_pa(
        species,
        T_K,
        data,
        wall_pO2_Pa=wall_pO2_Pa,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_extrapolation_warnings,
        diagnostic_out=diagnostic_out,
    )
    if wall_pressure is not None:
        return wall_pressure
    has_legacy_antoine = any(
        isinstance(block, Mapping)
        for block_name in _ANTOINE_COEFFICIENT_BLOCKS
        if (block := data.get(block_name)) is not None
    )
    catalog_payload = _authoritative_vapour_catalog_payload(vapor_pressure_data)
    if not has_legacy_antoine and catalog_payload is not None:
        # Hot Psat path: reuse memoized compile; no U0 rule emission.
        # b-189-exempt: gated above unless diagnostic reproduction opts out
        evaluator = _condensation_catalog(
            vapor_pressure_data, catalog_payload
        ).evaluator_for(species)
        if evaluator.activity_exponent or evaluator.pO2_exponent:
            refusal = WallSaturationPressureRefusal(species, T_K,
                "no extrapolation available: source reaction requires "
                "source_activity/pO2 and is not a wall saturation curve; "
                f"valid_range_K={evaluator.valid_temperature_K} temperature_K={T_K}"
            )
            refusal.valid_range_K = evaluator.valid_temperature_K
            refusal.band_scope = "source_reaction_not_wall_saturation"
            raise refusal
        evaluation = evaluator.evaluate(T_K)
        if evaluation.out_of_range:
            if antoine_extrapolations is not None:
                antoine_extrapolations[species] = {
                    "temperature_K": float(T_K),
                    "valid_range_K": evaluator.valid_temperature_K,
                    "status": evaluation.status,
                    "acquisition_flag": evaluation.acquisition_flag,
                    "authority_level": "extrapolated",
                    "reason": evaluation.status,
                }
            if (
                antoine_extrapolation_warnings is not None
                and evaluation.status not in antoine_extrapolation_warnings
            ):
                antoine_extrapolation_warnings.append(str(evaluation.status))
        return evaluation.pressure_pa
    from engines.builtin.vapor_pressure import (
        VaporPressureComputationError,
        VaporPressureRangeError,
        _coefficient_mapping,
        reconstructed_vapor_pressure_authority_limit,
        require_antoine_source_certified_temperature,
        vapor_pressure_source_equation_range_K,
        vapor_pressure_valid_range_K,
        wall_condensation_antoine_coefficients,
    )

    reconstructed_limit = reconstructed_vapor_pressure_authority_limit(
        species,
        data,
        T_K,
        consumer="wall_condensation",
    )
    if reconstructed_limit is not None:
        authority_limits, _ = _resolve_antoine_telemetry(
            antoine_extrapolations,
            antoine_extrapolation_warnings,
        )
        if authority_limits is not None:
            authority_limits[species] = dict(reconstructed_limit)
        return float(reconstructed_limit["pressure_Pa"])

    try:
        antoine, coefficient_block = wall_condensation_antoine_coefficients(
            data,
            temperature_K=T_K,
        )
    except VaporPressureComputationError as exc:
        raise DepositionInputRefusal(
            "antoine_coefficients", species, str(exc)
        ) from exc
    source_band = vapor_pressure_source_equation_range_K(
        data, coefficient_block, T_K,
    ) or vapor_pressure_valid_range_K(data, coefficient_block, T_K)
    # A coefficient-free phase-gap marker has no flank to evaluate.
    # That is a typed wall refusal. When the selector has already
    # attached a finite flank, those coefficients are the prediction;
    # the extrapolation record carries the selector's flag. Choosing
    # the flank stays in the selector.
    selection_refusal = (
        antoine.get("selection_refusal") if isinstance(antoine, Mapping) else None
    )
    coefficients_finite = False
    if isinstance(antoine, Mapping):
        try:
            coefficients_finite = all(
                math.isfinite(float(antoine.get(key))) for key in ("A", "B", "C")
            )
        except (TypeError, ValueError):
            coefficients_finite = False
    if selection_refusal and not coefficients_finite:
        refusal = WallSaturationPressureRefusal(
            species,
            T_K,
            "no extrapolation available: "
            f"{selection_refusal}; "
            f"left_segment={antoine.get('left_segment')}({antoine.get('left_phase')}) "
            f"right_segment={antoine.get('right_segment')}({antoine.get('right_phase')}); "
            f"valid_range_K={source_band}",
        )
        refusal.valid_range_K = source_band
        refusal.band_scope = str(selection_refusal)
        raise refusal
    if not antoine:
        declared = _coefficient_mapping(data, coefficient_block, temperature_K=T_K)
        if declared:
            for key in ("A", "B", "C"):
                _deposition_finite_scalar(f"{coefficient_block}.{key}", declared.get(key))
        refusal = WallSaturationPressureRefusal(species, T_K,
            "no extrapolation available: wall fit absent or outside its finite positive-denominator branch; "
            f"valid_range_K={source_band}")
        refusal.valid_range_K = source_band
        raise refusal
    try:
        A, B, C = _read_antoine_coefficients(antoine)
    except _AntoineCoefficientRefusal as exc:
        raise DepositionInputRefusal(
            f"{coefficient_block}.{exc.coefficient}",
            exc.value,
            exc.input_category,
        ) from exc
    T_K = _deposition_finite_scalar("T_wall_K", T_K)
    # Pinned by test_coating_rate::test_unavailable_wall_saturation_does_not_hide_invalid_input.
    if T_K <= 0.0 or A <= 0.0:
        raise DepositionInputRefusal(
            coefficient_block,
            (A, T_K),
            "requires A > 0 and T > 0",
        )
    if T_K + C <= 0.0:
        refusal = WallSaturationPressureRefusal(species, T_K,
            f"no extrapolation available: Antoine denominator T+C <= 0; valid_range_K={source_band}")
        refusal.valid_range_K = source_band
        raise refusal
    domain_reason = None
    try:
        require_antoine_source_certified_temperature(
            species, data, coefficient_block, T_K, consumer="wall_condensation",
        )
    except VaporPressureRangeError as exc:
        domain_reason = str(exc)
    _record_antoine_extrapolation(
        species,
        T_K,
        data,
        coefficient_block,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_extrapolation_warnings,
    )
    if domain_reason is not None:
        if antoine_extrapolation_warnings is not None and domain_reason not in antoine_extrapolation_warnings:
            antoine_extrapolation_warnings.append(domain_reason)
        if antoine_extrapolations is not None:
            antoine_extrapolations[f"{species}#wall:{T_K}"] = {
                "temperature_K": T_K,
                "valid_range_K": source_band,
                "authority_level": "extrapolated",
                "reason": domain_reason,
                "status": "extrapolated",
            }
    # Same Antoine form used by equilibrium.py and builtin vapor pressure.
    try:
        pressure_pa = 10.0 ** _antoine_log10_pressure(A, B, C, T_K)
    except OverflowError:
        pressure_pa = math.inf
    if not math.isfinite(pressure_pa) or pressure_pa <= 0.0:
        refusal = WallSaturationPressureRefusal(species, T_K,
            f"no extrapolation available: Antoine pressure is not representable as finite positive; valid_range_K={source_band}")
        refusal.valid_range_K = source_band
        raise refusal
    return pressure_pa


def _try_antoine_psat_pa(
    species: str,
    T_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
    antoine_extrapolation_warnings: list[str] | None = None,
    enforce_hot_train_applicability: bool = True,
    wall_pO2_Pa: float | None = None,
) -> tuple[float | None, bool]:
    """Return a wall pressure or a named, fail-closed range refusal.

    ``(None, True)`` means typed refusal. The lower-level
    ``_antoine_psat_pa`` may raise ``WallSaturationPressureRefusal`` for an
    unusable fit or return ``None`` when an evaluator supplies no pressure;
    this adapter normalizes both outcomes. Never invent a pressure for that
    gap (b-127 fabricated 100 Pa).
    """

    from engines.builtin.vapor_pressure import VaporPressureRangeError
    from simulator.vapour_rail.catalog import CatalogCompileError
    from simulator.vapour_rail.nasa_cea import NasaCeaDomainError
    from simulator.vapour_rail.shomate import ShomateDomainError

    antoine_extrapolations, antoine_extrapolation_warnings = _resolve_antoine_telemetry(
        antoine_extrapolations, antoine_extrapolation_warnings,
    )

    try:
        pressure_pa = _antoine_psat_pa(
            species,
            T_K,
            vapor_pressure_data=vapor_pressure_data,
            antoine_extrapolations=antoine_extrapolations,
            antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            enforce_hot_train_applicability=enforce_hot_train_applicability,
            wall_pO2_Pa=wall_pO2_Pa,
        )
    except (CatalogCompileError, VaporPressureRangeError, NasaCeaDomainError, ShomateDomainError,
            WallSaturationPressureRefusal) as exc:
        if antoine_extrapolations is not None:
            antoine_extrapolations[f"{species}#wall:{T_K}"] = {
                "temperature_K": T_K, "status": "refused", "reason": str(exc),
                "authority_level": "unavailable",
                "valid_range_K": getattr(exc, "valid_range_K", None),
                "band_scope": getattr(exc, "band_scope", "wall_saturation_pressure"),
                "refusal_type": type(exc).__name__,
            }
        if (
            antoine_extrapolation_warnings is not None
            and str(exc) not in antoine_extrapolation_warnings
        ):
            antoine_extrapolation_warnings.append(str(exc))
        return None, True
    if pressure_pa is None:
        return None, True
    return float(pressure_pa), False


def _local_species_pressure_pa(
    species: str,
    T_cond_C: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
    antoine_extrapolation_warnings: list[str] | None = None,
) -> float:
    """Local stage pressure from the Antoine/catalog helper, or 0.0 on
    typed refusal.

    Refused / uncovered Antoine temperatures return 0.0. This helper
    returns 0.0 rather than a fabricated 100 Pa (b-127). It is not
    called from ``_condensation_efficiency``; that method inlines
    ``_try_antoine_psat_pa`` and mints its own pass-through via
    ``_mint_zero``.
    """
    P_local_pa, refused = _try_antoine_psat_pa(
        species,
        T_cond_C + CELSIUS_TO_KELVIN_OFFSET,
        vapor_pressure_data=vapor_pressure_data,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_extrapolation_warnings,
    )
    if refused:
        return 0.0
    if P_local_pa is not None and P_local_pa > 0.0:
        return P_local_pa
    return 0.0


def _record_wall_surface_antoine_telemetry(
    species: str,
    wall_temperature_C: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
    antoine_extrapolation_warnings: list[str] | None = None,
) -> None:
    if (
        antoine_extrapolations is None
        and antoine_extrapolation_warnings is None
    ):
        return
    if _species_declares_wall_reactions(
        species, vapor_pressure_data=vapor_pressure_data,
    ):
        # This telemetry probe has no segment composition. The actual wall
        # candidate records a reaction-law result with its local pO2; probing
        # here would turn missing probe input into a false pO2-free notice.
        return
    _try_antoine_psat_pa(
        species,
        wall_temperature_C + CELSIUS_TO_KELVIN_OFFSET,
        vapor_pressure_data=vapor_pressure_data,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_extrapolation_warnings,
    )


def _partial_pressure_roundoff_pa(partials: Mapping[str, float], total_pa: float) -> float:
    """Float64 summation bound, in Pa; not a physical carrier allowance."""
    return max(math.ulp(total_pa), math.ulp(sum(partials.values()))) * max(1, len(partials))


def _flowing_species_partial_pressures_pa(
    species_kg_hr: Mapping[str, float],
    total_pressure_pa: float,
    *,
    reported_partial_pressures_mbar: Mapping[str, float] | None = None,
) -> dict[str, float]:
    try:
        if not is_declared_real_scalar(
            total_pressure_pa,
            allow_numeric_str=True,
        ):
            raise TypeError
        pressure_pa = float(total_pressure_pa)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            'wall total pressure must be finite and non-negative'
        ) from exc
    if not math.isfinite(pressure_pa) or pressure_pa < 0.0:
        raise ValueError('wall total pressure must be finite and non-negative')

    # Premise: the flowing vapor is an ideal-gas mixture, so Dalton's law uses
    # its actual molar-flow composition rather than pure-component P_sat(T_melt).
    # Algebra: n_dot_i=m_dot_i/M_i, y_i,v=n_dot_i/sum_j(n_dot_j), then
    # p_i=y_i,v*P_vapor. Equivalently p_i=y_i,total*P_total only when carrier
    # gas is included in y_i,total; production supplies the P_vapor projection.
    # Unit check: (kg/hr)/(kg/mol)=mol/hr, y_i is dimensionless, and
    # y_i*pressure is Pa. Invariant: 0 <= p_i <= P_total. Sanity anchor: even
    # single-species Na or K at 10 mbar has p_i<=1000 Pa, below P_sat at a
    # 1500 C wall, so that wall cannot collect either alkali by condensation.
    if reported_partial_pressures_mbar is not None:
        partial_pressures_pa: dict[str, float] = {}
        for species, partial_pressure_mbar in reported_partial_pressures_mbar.items():
            if not is_declared_real_scalar(
                partial_pressure_mbar,
                allow_numeric_str=True,
            ):
                raise ValueError(
                    f'reported partial pressure for {species!r} must be numeric'
                )
            partial_pressures_pa[str(species)] = (
                float(partial_pressure_mbar) * 100.0
            )
    else:
        molar_flow_by_species: dict[str, float] = {}
        for species, raw_rate_kg_hr in species_kg_hr.items():
            molar_mass_g_mol = MOLAR_MASS.get(species)
            if molar_mass_g_mol is None or molar_mass_g_mol <= 0.0:
                continue
            try:
                if not is_declared_real_scalar(
                    raw_rate_kg_hr,
                    allow_numeric_str=True,
                ):
                    raise TypeError
                rate_kg_hr = float(raw_rate_kg_hr)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(rate_kg_hr) or rate_kg_hr <= 0.0:
                continue
            molar_flow_by_species[str(species)] = (
                rate_kg_hr / (molar_mass_g_mol / 1000.0)
            )
        if not molar_flow_by_species:
            return {}
        return _molar_flow_partials_pa(molar_flow_by_species, pressure_pa)

    for species, partial_pressure_pa in partial_pressures_pa.items():
        if not math.isfinite(partial_pressure_pa) or partial_pressure_pa < 0.0:
            raise ValueError(
                f'wall partial pressure for {species} must be finite and '
                'non-negative'
            )
        if partial_pressure_pa > pressure_pa:
            raise ValueError(
                'wall partial pressure invariant violated: '
                f'p_{species}={partial_pressure_pa:.12g} Pa exceeds '
                f'P_total={pressure_pa:.12g} Pa'
            )
    partial_pressure_sum_pa = sum(partial_pressures_pa.values())
    if partial_pressure_sum_pa > pressure_pa:
        roundoff_pa = _partial_pressure_roundoff_pa(partial_pressures_pa, pressure_pa)
        if (
            pressure_pa > 0.0
            and partial_pressure_sum_pa - pressure_pa <= roundoff_pa
        ):
            scale = pressure_pa / partial_pressure_sum_pa
            partial_pressures_pa = {
                species: partial_pressure_pa * scale
                for species, partial_pressure_pa in partial_pressures_pa.items()
            }
            normalized_sum_pa = sum(partial_pressures_pa.values())
            if normalized_sum_pa > pressure_pa:
                correction_species = max(
                    partial_pressures_pa,
                    key=lambda species: (
                        partial_pressures_pa[species],
                        species,
                    ),
                )
                correction_pa = normalized_sum_pa - pressure_pa
                partial_pressures_pa[correction_species] = max(
                    0.0,
                    partial_pressures_pa[correction_species] - correction_pa,
                )
                for _ in range(2 * len(partial_pressures_pa) + 4):
                    if sum(partial_pressures_pa.values()) <= pressure_pa:
                        break
                    partial_pressures_pa[correction_species] = math.nextafter(
                        partial_pressures_pa[correction_species],
                        -math.inf,
                    )
                if sum(partial_pressures_pa.values()) > pressure_pa:
                    raise ValueError(
                        'wall partial pressure invariant violated after '
                        'roundoff normalization'
                    )
        else:
            raise ValueError(
                'wall partial pressure invariant violated: '
                f'sum(p_i)={partial_pressure_sum_pa:.12g} Pa exceeds '
                f'P_total={pressure_pa:.12g} Pa'
            )
    return partial_pressures_pa


def _partial_pressure_closure_diagnostic(
    partials: Mapping[str, float], total_pa: float,
) -> dict[str, Any]:
    if not any(value > 0.0 for value in partials.values()):
        return {"status": "not_applicable", "reason": "no_advective_parcel",
                "relative_error": None}
    return {"status": "evaluated", "reason": None,
            "relative_error": abs(math.fsum(partials.values()) - total_pa) / total_pa
            if total_pa > 0.0 else 0.0}


def _molar_flow_partials_pa(
    molar_flows: Mapping[str, float], total_pressure_pa: float,
    *, background_molar_flow: float = 0.0,
) -> dict[str, float]:
    """Dalton mixture, with all flows in one common mol/time basis.

    p_i = P_total * n_dot_i / sum_j(n_dot_j). mol/time cancels, leaving Pa.
    Including carrier and oxygen makes sum(p_i) = P_total; removing a vapour
    renormalizes the remaining gas without adding an independent O2 pressure.
    """
    flows = {
        str(species): _finite_nonnegative_value(value, label=f"{species} molar flow")
        for species, value in molar_flows.items()
    }
    total = math.fsum(flows.values()) + background_molar_flow
    if total <= 0.0:
        return {species: 0.0 for species in flows}
    partials = {species: total_pressure_pa * (value / total)
                for species, value in flows.items()}
    return _flowing_species_partial_pressures_pa(
        {}, total_pressure_pa,
        reported_partial_pressures_mbar={sp: p / 100.0 for sp, p in partials.items()},
    )


def _segment_species_partial_pressures_pa(
    inlet_partial_pressures_pa: Mapping[str, float],
    total_pressure_pa: float,
    inlet_species_kg_hr: Mapping[str, float],
    species_kg_hr_by_segment: Mapping[str, Mapping[str, float]],
    *,
    inlet_molar_flows: Mapping[str, float] | None = None,
) -> dict[str, dict[str, float]]:
    # Premise: carrier molar flow persists while upstream capture reduces each
    # vapor flow. On a unit inlet-total-molar-flow basis, y_c=1-sum_i(y_i,0)
    # and n_i,s=y_i,0*(m_i,s/m_i,0). Algebra: y_i,s=n_i,s/(y_c+sum_j n_j,s)
    # and p_i,s=y_i,s*P_total. The same-species mass ratio equals its molar-flow
    # ratio, so units cancel before the final Pa multiplication. This preserves
    # p_i<=P_total and makes upstream capture reduce downstream supersaturation;
    # Na/K remain non-depositing on a 1500 C wall even at the 10 mbar ceiling.
    inlet_partials = _flowing_species_partial_pressures_pa(
        {},
        total_pressure_pa,
        reported_partial_pressures_mbar={
            species: float(partial_pressure_pa) / 100.0
            for species, partial_pressure_pa in inlet_partial_pressures_pa.items()
        },
    )
    pressure_pa = float(total_pressure_pa)
    if pressure_pa == 0.0:
        return {
            str(segment): {
                species: 0.0 for species in inlet_partials
            }
            for segment in species_kg_hr_by_segment
        }

    if inlet_molar_flows is None:
        # Compatibility for explicitly supplied partial maps: a common
        # pressure unit is a molar-flow basis. Only a resolved, non-roundoff
        # pressure remainder represents an implicit carrier.
        inlet_molar_flows = dict(inlet_partials)
        residual_pa = pressure_pa - math.fsum(inlet_partials.values())
        carrier_basis = (
            residual_pa
            if residual_pa > _partial_pressure_roundoff_pa(inlet_partials, pressure_pa)
            else 0.0
        )
    else:
        carrier_basis = 0.0  # Production includes carrier as an explicit flow.

    by_segment: dict[str, dict[str, float]] = {}
    for raw_segment, segment_rates in species_kg_hr_by_segment.items():
        segment = str(raw_segment)
        local_molar_basis: dict[str, float] = {}
        for species, inlet_flow in inlet_molar_flows.items():
            inlet_rate = float(inlet_species_kg_hr.get(species, 0.0))
            local_rate = float(segment_rates.get(species, 0.0))
            if (
                not math.isfinite(inlet_rate)
                or not math.isfinite(local_rate)
                or inlet_rate < 0.0
                or local_rate < 0.0
            ):
                raise ValueError(
                    f'wall flowing mass rate for {species} must be finite '
                    'and non-negative'
                )
            if species not in inlet_species_kg_hr:
                # This is a supplied background gas, not a tracked condensable
                # mass rate. It persists with the carrier; reaction
                # booking separately enforces the finite O2 inventory.
                depletion_fraction = 1.0
            elif inlet_rate <= 0.0:
                if local_rate > 0.0:
                    raise ValueError(
                        f'wall segment {segment} has {species} flow without '
                        'positive inlet flow'
                    )
                depletion_fraction = 0.0
            else:
                if local_rate > inlet_rate:
                    raise ValueError(
                        f'wall segment {segment} {species} flow exceeds inlet '
                        'flow'
                    )
                depletion_fraction = local_rate / inlet_rate
            local_molar_basis[species] = (
                inlet_flow * depletion_fraction
            )

        by_segment[segment] = _molar_flow_partials_pa(
            local_molar_basis, pressure_pa,
            background_molar_flow=carrier_basis,
        )
    return by_segment


class MolarMassUnavailable(ValueError):
    """No usable molar mass, so the HKL impingement flux has no honest input."""


def _molecular_mass_kg_per_molecule(
    species: str,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> float:
    data = _species_vapor_data(
        species,
        vapor_pressure_data=vapor_pressure_data,
    )
    value = data.get('molar_mass_g_mol') if isinstance(data, Mapping) else None
    if value is None:
        value = MOLAR_MASS.get(species)
    # b-193. This used to substitute 50.0 g/mol for any species whose molar
    # mass was missing or unusable, and hand that invented number to the HKL
    # impingement flux below. Hertz-Knudsen-Langmuir gives
    #     J = P / sqrt(2 * pi * m * k * T)      [molecules m^-2 s^-1]
    # so J scales as 1/sqrt(m) and a substituted mass rescales the DEPOSITION
    # RATE by sqrt(m_true / 50). Worked at the species that actually matter:
    # Na (22.990) would read 0.678x, i.e. 32% LOW; Mg (24.305) 0.697x; SiO
    # (44.084) 0.939x; Fe (55.845) 1.057x; SiO2 (60.083) 1.096x. A 32% error
    # on wall deposition is not a rounding detail - mandate section 4 makes
    # wall_deposit_kg by species the instrument that decides whether a recipe
    # ruins the furnace, so an invented mass there is a fabricated answer on
    # the one measurement the coating verdict rests on.
    #
    # A missing molar mass is fail-closed CATEGORY 1: missing input, refuse.
    # It is not category 2 (out-of-domain physics, compute and mark) - there
    # is no domain to extrapolate from, we simply do not know the mass.
    #
    # MEASURED ZERO-DELTA when this refusal replaced the substitution
    # (2026-08-18, tip b7014183): tests/test_coating_rate.py,
    # test_vr11_instrumentation.py, test_condensation_temperature_overrides.py,
    # test_knudsen_regime.py and test_sio_yield_regression.py give the
    # IDENTICAL 11 failed / 167 passed with and without it, same 11 node ids,
    # and an instrumented stack dump confirmed the branch never fires. Every
    # species on the exercised path resolves honestly (SiO, Na, K, Fe, Mg, O2,
    # SiO2 all have masses). So this closes a fabrication that was latent
    # rather than one that was corrupting numbers today.
    try:
        molar_mass_g_mol = float(value)
    except (TypeError, ValueError):
        raise MolarMassUnavailable(
            f"no usable molar mass for {species!r} (got {value!r}); the HKL "
            "impingement flux cannot be computed without it. Add the species "
            "to MOLAR_MASS or give its vapour-pressure row a "
            "'molar_mass_g_mol'. This refuses rather than substituting a "
            "placeholder because a wrong mass silently rescales the "
            "wall-deposit rate by sqrt(m_true/m_assumed)."
        ) from None
    if not math.isfinite(molar_mass_g_mol) or molar_mass_g_mol <= 0.0:
        raise MolarMassUnavailable(
            f"molar mass for {species!r} is not a positive finite number "
            f"({molar_mass_g_mol!r}); refusing rather than substituting a "
            "placeholder into the HKL impingement flux."
        )
    return (molar_mass_g_mol / 1000.0) / AVOGADRO_MOL


def _hkl_impingement_flux_mol_m2_s(
    species: str,
    pressure_pa: float,
    T_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
) -> float:
    if (
        not math.isfinite(pressure_pa)
        or not math.isfinite(T_K)
        or pressure_pa <= 0.0
        or T_K <= 0.0
    ):
        return 0.0
    molecule_kg = _molecular_mass_kg_per_molecule(
        species,
        vapor_pressure_data=vapor_pressure_data,
    )
    denominator = math.sqrt(
        2.0 * math.pi * molecule_kg * BOLTZMANN_CONSTANT_J_K * T_K
    )
    if denominator <= 0.0:
        return 0.0
    return pressure_pa / denominator / AVOGADRO_MOL


class WallSaturationPressureRefusal(RuntimeError):
    """Wall deposition cannot derive an authoritative saturation pressure."""

    terminal_refusal = True

    def __init__(self, species: str, T_surface_K: float, reason: str) -> None:
        self.species = str(species)
        self.temperature_K = float(T_surface_K)
        self.reason = str(reason)
        super().__init__(
            "wall_saturation_pressure_refused: "
            f"species={self.species} temperature_K={self.temperature_K:.3f} "
            f"reason={self.reason}"
        )


class DepositionInputRefusal(ValueError):
    """Category-1 refusal for degenerate wall-deposition flux inputs.

    Three-category fail-closed rule (b-304): for a deposition model,
    returning 0.0 on invalid input is failing OPEN — zero wall deposit is
    the OPTIMISTIC answer and propagates to ``campaigns_to_resinter`` ->
    "this furnace never needs re-sintering". A zero-diameter pipe is not
    a pipe that deposits nothing; it is not a pipe. So non-physical
    geometry/temperatures, sticking coefficients outside [0, 1], and any
    non-finite input raise instead of minting a silent zero.

    ValueError base matches the module's invalid-input convention
    (``coating_rate.continuous_wall_deposition_flux``,
    ``_alpha_s_evaluation``, ``_condensation_efficiency``);
    ``terminal_refusal`` lets the engine restore the attempted hour
    (``core._restore_terminal_refusal_hour_state``).
    """

    terminal_refusal = True

    def __init__(self, parameter: str, value: Any, reason: str) -> None:
        self.parameter = str(parameter)
        self.value = value
        self.reason = str(reason)
        super().__init__(
            "deposition_input_refused: "
            f"parameter={self.parameter} value={self.value!r} "
            f"reason={self.reason}"
        )


def _deposition_finite_scalar(parameter: str, raw: Any) -> float:
    """Coerce one deposition-flux input to a finite float or refuse."""
    if isinstance(raw, bool):
        raise DepositionInputRefusal(
            parameter, raw, "must be numeric, not boolean"
        )
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise DepositionInputRefusal(
            parameter, raw, "must be numeric"
        ) from exc
    if not math.isfinite(value):
        raise DepositionInputRefusal(parameter, raw, "must be finite")
    return value


def _validate_deposition_flux_inputs(
    P_local_pa: Any,
    T_surface_K: Any,
    alpha_s: Any,
) -> tuple[float, float, float]:
    """Category-1 gate shared by the wall-deposition flux helpers.

    Returns the coerced ``(P_local_pa, T_surface_K, alpha_s)`` floats or
    raises ``DepositionInputRefusal`` naming the offending parameter.

    Deliberately NOT refused here:

    * ``alpha_s == 0.0`` exactly — category-3 real limit (a perfectly
      non-sticking surface deposits nothing); ``_validate_sticking_value``
      admits 0.0 within [0, 1] at load time, so a contract-legal value
      cannot be a runtime refusal. The callers keep its true zero.
    * finite ``P_local_pa <= 0.0`` — category-3 no-driving-force zero
      (no supersaturation); the ``driving_pressure_pa <= 0.0`` path
      downstream owns it. Only non-finite pressure is category 1.

    ``alpha_s > 1.0`` IS refused: the sticking coefficient is a
    probability, and both the load-time validator and the runtime
    evaluator (``_alpha_s_evaluation``) already constrain it to [0, 1].
    """
    P_local_value = _deposition_finite_scalar("P_local_pa", P_local_pa)
    T_surface_value = _deposition_finite_scalar("T_surface_K", T_surface_K)
    alpha_value = _deposition_finite_scalar("alpha_s", alpha_s)
    if T_surface_value <= 0.0:
        raise DepositionInputRefusal(
            "T_surface_K",
            T_surface_K,
            "must be above absolute zero",
        )
    if not 0.0 <= alpha_value <= 1.0:
        raise DepositionInputRefusal(
            "alpha_s",
            alpha_s,
            "sticking coefficient must be within [0, 1]",
        )
    return P_local_value, T_surface_value, alpha_value


def _wall_antoine_temperature_relation(
    species: str,
    T_surface_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None,
    antoine_extrapolations: Mapping[str, Mapping[str, Any]] | None,
) -> str | None:
    from engines.builtin.vapor_pressure import (
        vapor_pressure_source_equation_range_K,
        wall_condensation_antoine_coefficients,
    )

    data = _species_vapor_data(
        species,
        vapor_pressure_data=vapor_pressure_data,
    )
    antoine, coefficient_block = wall_condensation_antoine_coefficients(
        data,
        temperature_K=T_surface_K,
    )
    candidate_ranges = [
        data.get("total_source_certified_range_K"),
        vapor_pressure_source_equation_range_K(
            data,
            coefficient_block,
            temperature_K=T_surface_K,
        ),
    ]
    if isinstance(antoine, Mapping):
        candidate_ranges.append(antoine.get("source_certified_range_K"))
    for key, record in (antoine_extrapolations or {}).items():
        if str(key).split("#", 1)[0] != species or not isinstance(record, Mapping):
            continue
        if record.get("temperature_K") == T_surface_K:
            candidate_ranges.append(record.get("valid_range_K"))

    for value in candidate_ranges:
        bounds = _valid_temperature_range_K(value)
        if bounds is None:
            continue
        low_K, high_K = bounds
        if T_surface_K < low_K:
            return "below"
        if T_surface_K > high_K:
            return "above"
    return None


def _declared_wall_driving_pressure_pa(
    species: str,
    local_pressure_pa: float,
    T_surface_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None,
    antoine_extrapolation_warnings: list[str] | None,
    diagnostic_out: MutableMapping[str, Any] | None,
    wall_pO2_Pa: float | None,
) -> float:
    """Driving pressure from the wall law, never from a Psat = 0 backstop.

    Premise. A declared wall reaction has a saturation pressure. The force
    on the wall is the supersaturation of that pressure.

    Algebra. ``driving = max(0, p_local − Psat)``. Units are pascals.
    ``Psat ≥ p_local`` gives 0, the same limit as
    ``equilibrium_capture_fraction``. ``Psat → +∞`` (oxidative reaction at
    pO2 = 0) is that limit, not a missing pressure.

    A law refusal is re-raised. It is not replaced by ``p_local``.
    """

    # Transport uses the minimum P_sat (trace pO2 can select the near-zero
    # oxidative route); booking later spends committed O2 and may send the
    # exhausted remainder through a supersaturated pO2-free route. This moves
    # f_eq by about 0.6% at the Stage-3 design peak; forecast O2 must not be
    # fed back to remove the coupling (d-402: committed O2 only).
    try:
        P_sat_pa = _antoine_psat_pa(
            species,
            T_surface_K,
            vapor_pressure_data=vapor_pressure_data,
            antoine_extrapolations=antoine_extrapolations,
            antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            wall_pO2_Pa=wall_pO2_Pa,
            diagnostic_out=diagnostic_out,
        )
    except WallSaturationPressureRefusal as exc:
        record = {
            "temperature_K": T_surface_K,
            "status": "refused",
            "reason": exc.reason,
            "authority_level": "unavailable",
            "valid_range_K": getattr(exc, "valid_range_K", None),
            "band_scope": getattr(exc, "band_scope", "wall_saturation_pressure"),
            "refusal_type": type(exc).__name__,
        }
        if antoine_extrapolations is not None:
            antoine_extrapolations[f"{species}#wall:{T_surface_K}"] = record
        if (
            antoine_extrapolation_warnings is not None
            and str(exc) not in antoine_extrapolation_warnings
        ):
            antoine_extrapolation_warnings.append(str(exc))
        if diagnostic_out is not None:
            diagnostic_out["wall_saturation_pressure_pa"] = None
            diagnostic_out["wall_saturation_pressure_refused"] = True
            diagnostic_out["wall_saturation_pressure_refusal_reason"] = exc.reason
            diagnostic_out["wall_saturation_pressure_notice"] = dict(record)
        raise
    if diagnostic_out is not None:
        diagnostic_out["wall_saturation_pressure_pa"] = P_sat_pa
        diagnostic_out["wall_saturation_pressure_refused"] = False
    if P_sat_pa is None or not math.isfinite(P_sat_pa):
        if P_sat_pa is not None and math.isinf(P_sat_pa) and P_sat_pa > 0.0:
            return 0.0
        raise WallSaturationPressureRefusal(
            species,
            T_surface_K,
            "saturation_pressure_unavailable",
        )
    return max(0.0, local_pressure_pa - P_sat_pa)


def _wall_deposition_driving_pressure_pa(
    species: str,
    P_local_pa: float,
    T_surface_K: float,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    reactive_product_backstop: bool = True,
    stable_condensation_product_backstop: bool = False,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
    antoine_extrapolation_warnings: list[str] | None = None,
    diagnostic_out: MutableMapping[str, Any] | None = None,
    wall_pO2_Pa: float | None = None,
) -> float:
    try:
        local_pressure_pa = float(P_local_pa)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(local_pressure_pa) or local_pressure_pa <= 0.0:
        return 0.0

    (
        antoine_extrapolations,
        antoine_extrapolation_warnings,
    ) = _resolve_antoine_telemetry(
        antoine_extrapolations,
        antoine_extrapolation_warnings,
    )
    if antoine_extrapolations is None:
        antoine_extrapolations = {}
    declared_reactivity_class = (
        _sticking_reactivity_class(species)
        if reactive_product_backstop
        else None
    )
    if reactive_product_backstop and declared_reactivity_class is None:
        refusal_reason = "missing_reactivity_class"
        antoine_extrapolations[f"{species}#wall:{T_surface_K}"] = {
            "temperature_K": T_surface_K,
            "status": "refused",
            "reason": refusal_reason,
            "authority_level": "unavailable",
            "valid_range_K": None,
            "band_scope": "wall_saturation_pressure",
            "refusal_type": "MissingReactivityClassRefusal",
        }
        if diagnostic_out is None:
            raise WallSaturationPressureRefusal(
                species,
                T_surface_K,
                refusal_reason,
            )
        diagnostic_out["wall_saturation_pressure_pa"] = None
        diagnostic_out["wall_saturation_pressure_refused"] = True
        diagnostic_out["wall_saturation_pressure_refusal_reason"] = refusal_reason
        diagnostic_out["wall_saturation_pressure_refusal_type"] = (
            "MissingReactivityClassRefusal"
        )
        return 0.0
    if _species_declares_wall_reactions(species, vapor_pressure_data):
        # The three Psat = 0 branches below are not a fallback for a
        # declared wall reaction. Driving force is max(0, p_local − Psat).
        # Psat ≥ p_local, including +∞ when an oxidative reaction is given
        # pO2 = 0, deposits nothing. A law refusal stays a refusal.
        return _declared_wall_driving_pressure_pa(
            species,
            local_pressure_pa,
            T_surface_K,
            vapor_pressure_data=vapor_pressure_data,
            antoine_extrapolations=antoine_extrapolations,
            antoine_extrapolation_warnings=antoine_extrapolation_warnings,
            diagnostic_out=diagnostic_out,
            wall_pO2_Pa=wall_pO2_Pa,
        )
    P_sat_pa, saturation_pressure_refused = _try_antoine_psat_pa(
        species,
        T_surface_K,
        vapor_pressure_data=vapor_pressure_data,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_extrapolation_warnings,
        wall_pO2_Pa=wall_pO2_Pa,
    )
    if stable_condensation_product_backstop:
        if not _stable_condensation_product_backstop_authorized(species):
            raise ValueError(
                'stable condensation-product backstop requires declared '
                f'wall_product_class stable_condensation_product, got {species!r}'
            )
        if diagnostic_out is not None:
            diagnostic_out["wall_saturation_pressure_pa"] = 0.0
            diagnostic_out["wall_saturation_pressure_refused"] = False
            diagnostic_out["wall_saturation_pressure_status"] = (
                "stable_condensation_product_backstop"
            )
        return max(0.0, local_pressure_pa)
    reactivity_class = declared_reactivity_class
    if P_sat_pa is None or not math.isfinite(P_sat_pa):
        if reactivity_class == 'reactive':
            # A declared wall reaction returned above and never reaches this
            # branch. What remains is a reactive species with no wall block
            # and no saturation pressure. Its driving force is the full
            # local pressure.
            if diagnostic_out is not None:
                diagnostic_out["wall_saturation_pressure_pa"] = 0.0
                diagnostic_out["wall_saturation_pressure_refused"] = False
                diagnostic_out["wall_saturation_pressure_status"] = (
                    "reactive_product_backstop"
                )
            return max(0.0, local_pressure_pa)
        admission_refusal = _condensation_admission_refusal(
            species,
            vapor_pressure_data=vapor_pressure_data,
        )
        refusal_record = (antoine_extrapolations or {}).get(f"{species}#wall:{T_surface_K}", {})
        if (
            admission_refusal is not None
            and refusal_record.get("refusal_type") != "DepositionInputRefusal"
        ):
            raise WallSaturationPressureRefusal(
                species,
                T_surface_K,
                admission_refusal,
            )
        range_relation = _wall_antoine_temperature_relation(
            species,
            T_surface_K,
            vapor_pressure_data=vapor_pressure_data,
            antoine_extrapolations=antoine_extrapolations,
        )
        if range_relation == "above":
            refusal_reason = "above_source_certified_range"
        elif saturation_pressure_refused:
            refusal_reason = "source_certified_range_refused"
        else:
            refusal_reason = "saturation_pressure_unavailable"
        if diagnostic_out is not None:
            diagnostic_out["wall_saturation_pressure_pa"] = None
            diagnostic_out["wall_saturation_pressure_refused"] = True
            diagnostic_out["wall_saturation_pressure_refusal_reason"] = (
                refusal_reason
            )
            record = (antoine_extrapolations or {}).get(f"{species}#wall:{T_surface_K}")
            if record is not None:
                diagnostic_out["wall_saturation_pressure_notice"] = dict(record)
                diagnostic_out["wall_saturation_pressure_refusal_reason"] = record["reason"]
            return 0.0
        raise WallSaturationPressureRefusal(
            species,
            T_surface_K,
            refusal_reason,
        )
    if diagnostic_out is not None:
        diagnostic_out["wall_saturation_pressure_pa"] = P_sat_pa
        diagnostic_out["wall_saturation_pressure_refused"] = False
        record = (antoine_extrapolations or {}).get(f"{species}#wall:{T_surface_K}")
        if record is None:
            record = next((value for key, value in (antoine_extrapolations or {}).items()
                if str(key).split('#', 1)[0] == species and value.get('temperature_K') == T_surface_K
                and value.get('authority_level') == 'extrapolated'), None)
        if record is not None:
            diagnostic_out["wall_saturation_pressure_notice"] = dict(record)
    if reactivity_class == 'reactive':
        if P_sat_pa < local_pressure_pa:
            return max(0.0, local_pressure_pa - P_sat_pa)
        # Same uncovered reactive species as above, now with a finite
        # saturation pressure at or above the local pressure. Driving force
        # stays the full local pressure. A declared wall reaction does not
        # reach this branch.
        effective_product_psat_pa = 0.0
        if diagnostic_out is not None:
            diagnostic_out["wall_saturation_pressure_pa"] = effective_product_psat_pa
            diagnostic_out["wall_saturation_pressure_status"] = (
                "reactive_product_backstop"
            )
        return max(0.0, local_pressure_pa - effective_product_psat_pa)
    return max(0.0, local_pressure_pa - P_sat_pa)


def _hkl_surface_deposition_flux_mol_m2_s(
    species: str,
    P_local_pa: float,
    T_surface_K: float,
    alpha_s: float,
    regime_factor: float = 1.0,
    *,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    reactive_product_backstop: bool = True,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
    antoine_extrapolation_warnings: list[str] | None = None,
    wall_pO2_Pa: float | None = None,
) -> float:
    # b-304: same category-1 gate as the series-resistance helper below.
    # Pre-fix this helper had NO input gate: alpha_s multiplies the flux
    # directly, so alpha_s = -1 returned a NEGATIVE deposition flux
    # (silently un-depositing wall inventory) and non-finite pressure
    # could mint +inf into the downstream ledger.
    P_local_pa, T_surface_K, alpha_s = _validate_deposition_flux_inputs(
        P_local_pa,
        T_surface_K,
        alpha_s,
    )
    if alpha_s == 0.0:
        # Category-3 real limit (see the series helper's gate comment):
        # a perfectly non-sticking surface deposits nothing.
        return 0.0
    driving_pressure_pa = _wall_deposition_driving_pressure_pa(
        species,
        P_local_pa,
        T_surface_K,
        vapor_pressure_data=vapor_pressure_data,
        reactive_product_backstop=reactive_product_backstop,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_extrapolation_warnings,
        wall_pO2_Pa=wall_pO2_Pa,
    )
    if driving_pressure_pa <= 0.0:
        return 0.0
    return (
        alpha_s
        * max(0.0, min(1.0, float(regime_factor)))
        * _hkl_impingement_flux_mol_m2_s(
            species,
            driving_pressure_pa,
            T_surface_K,
            vapor_pressure_data=vapor_pressure_data,
        )
    )


# Note: ``_viscous_mass_transfer_flux_mol_m2_s`` and
# ``_combined_deposition_flux_mol_m2_s`` (the v1 additive-blend
# pair from 0.5.0 → 0.5.1) were removed in 0.5.2 Phase B. They had
# zero remaining callers after both production call sites switched
# to the canonical Bird/Stewart/Lightfoot series-resistance form
# (``_series_resistance_deposition_flux_mol_m2_s`` below). Codex
# /code-review max-effort flagged the orphan helpers as
# maintenance-drift risk; removal keeps the viscous-MT physics in
# exactly one place. The legacy additive-blend physics is fully
# described in the 0.5.2 CHANGELOG entry + the docstring of
# ``_series_resistance_deposition_flux_mol_m2_s`` if a future
# investigator needs to reproduce the pre-Phase-B fluxes.


def _series_resistance_deposition_flux_mol_m2_s(
    species: str,
    P_local_pa: float,
    T_surface_K: float,
    alpha_s: float,
    pipe_diameter_m: float = DEFAULT_PIPE_DIAMETER_M,
    stir_factor: float = 1.0,
    regime_factor: float = 0.0,
    T_gas_K: float | None = None,
    overhead_pressure_pa: float | None = None,
    carrier_gas: str = DEFAULT_CARRIER_GAS,
    *,
    radial_stir_factor: float | None = None,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    reactive_product_backstop: bool = True,
    stable_condensation_product_backstop: bool = False,
    antoine_extrapolations: MutableMapping[str, Dict[str, Any]] | None = None,
    antoine_extrapolation_warnings: list[str] | None = None,
    diagnostic_out: MutableMapping[str, Any] | None = None,
    equilibrium_pressure_pa: float | None = None,
    diffusivity_temperature_K: float | None = None,
    wall_pO2_Pa: float | None = None,
) -> float:
    """Series-resistance deposition flux (Bird/Stewart/Lightfoot canonical
    form), regime-aware: ``1/k_total = 1/(α_s · k_HKL) + (1 − f) / k_MT``,
    where ``f = regime_factor = Kn/(Kn+0.01)`` weights the boundary-layer
    resistance OUT in free-molecular regime (no continuum boundary layer).

    Replaces the v1 *additive-blend*
    ``f·J_HKL + (1−f)·J_MT`` of 0.5.1's post-F3 viscous-regime model.
    The codex challenge against the v1 blend at C2A viscous regime correctly
    observed that:

      * the additive form let HKL contribute its absolute magnitude (which
        is hundreds of × the MT flux in viscous regime),
      * so even with the regime-factor weight of ~3×10⁻⁴ the resulting flux
        was dominated by HKL leakage (~95% of blended flux per the codex
        worked example),
      * which bypassed the required series composition: both gas-side and
        surface-uptake resistances must be traversed.

    The series-resistance form is the canonical mass-transfer composition:
    a flux must pass through both resistances sequentially, so the slower
    process limits the total. The ``(1 − f)`` factor on the MT term encodes
    that the boundary-layer resistance only exists when there IS a continuum
    boundary layer (viscous regime); in free-molecular regime molecules cross
    the gas ballistically and only HKL applies. Limits:

      * Free-molecular (Kn ≫ 0.01, f → 1): MT resistance → 0,
        ``1/k_total → 1/k_HKL``, ``J → J_HKL`` (correct: no boundary layer).
      * Viscous (Kn ≪ 0.01, f → 0): both terms retain full weight,
        ``1/k_total → 1/k_HKL + 1/k_MT``. The smaller coefficient controls
        the rate; low sticking can make HKL surface uptake slower than gas
        diffusion.
      * Transition: smooth, with both resistances active. The Knudsen
        diagnostic marks this band as a warning and callers evaluate the
        continuity correction rather than refusing it.

    The canonical 0.5.3 path enhances the Sherwood number through the
    ``radial_stir_factor`` axis, which drives gas-side bulk-to-wall
    transport. At radial factor 1 (no radial stirring), Sh = 3.66 (laminar
    pipe asymptote, BSL Eq 14.4-9). The C2A default
    ``StirState(axial=6.0, radial=1.0)`` leaves Sh = 3.66; operators must
    raise the radial axis to enhance k_MT. Legacy direct callers that pass
    only ``stir_factor=6`` are still treated as radial-equivalent and give
    Sh ≈ 9.0 for backward compatibility. See
    ``_stirring_enhanced_sherwood`` for the Frössling rationale.

    Returns 0 only for category-3 real limits: no driving force
    (``P_local <= P_sat`` at ``T_surface``; a declared wall reaction uses
    that law, and undersaturation is zero force) or ``alpha_s == 0.0``
    exactly (a
    perfectly non-sticking surface — see the gate comment below).
    Category-1 degenerate inputs — non-positive pipe diameter or
    absolute temperatures, sticking coefficient outside [0, 1], any
    non-finite input — raise ``DepositionInputRefusal`` instead of
    returning a silent 0.0: for a deposition model zero wall deposit is
    the OPTIMISTIC answer (it propagates to ``campaigns_to_resinter`` ->
    "never re-sinter"), so an invalid question must not mint it (b-304).
    """
    # b-304 three-category fail-closed discrimination. The pre-b-304 gate
    # here ("Fail closed at the gate") returned a silent 0.0 for every
    # degenerate input — but for a deposition model a returned 0.0 is
    # failing OPEN: zero wall deposit is the OPTIMISTIC answer and
    # propagates to campaigns_to_resinter -> "this furnace never needs
    # re-sintering". Split by category:
    #
    #   (1) MISSING / INVALID INPUT -> DepositionInputRefusal. A
    #       zero-diameter pipe is not a pipe that deposits nothing; it
    #       is not a pipe. Non-positive absolute temperatures, sticking
    #       coefficients outside [0, 1], and any non-finite input are
    #       malformed questions, not zero answers. The refusal raises
    #       even when diagnostic_out is provided: a flagged 0.0 would
    #       still mint the optimistic zero into the ledger for any
    #       caller that does not audit the flag, so no flux value is
    #       minted at all. terminal_refusal = True lets the engine
    #       restore the attempted hour
    #       (core._restore_terminal_refusal_hour_state).
    #   (3) PROVEN ZERO / REAL LIMIT -> keep the zero. alpha_s == 0.0
    #       exactly is the physical limit of a perfectly non-sticking
    #       surface: J = alpha_s * J_incident is a true zero there.
    #       _validate_sticking_value admits 0.0 within [0, 1] at load
    #       time, so runtime cannot refuse a contract-legal value; if
    #       policy ever wants alpha_s = 0 treated as "no data", that
    #       belongs in _validate_sticking_value at load time, not in
    #       this hot path. The other category-3 zero is
    #       driving_pressure_pa <= 0.0 below (P_local <= P_sat -> no
    #       supersaturation -> genuinely no deposition); it stays a
    #       plain 0.0.
    P_local_pa, T_surface_K, alpha_s = _validate_deposition_flux_inputs(
        P_local_pa,
        T_surface_K,
        alpha_s,
    )
    pipe_diameter_m = _deposition_finite_scalar(
        "pipe_diameter_m",
        pipe_diameter_m,
    )
    if pipe_diameter_m <= 0.0:
        raise DepositionInputRefusal(
            "pipe_diameter_m",
            pipe_diameter_m,
            "must be > 0; a zero-diameter pipe is not a pipe",
        )
    if T_gas_K is None:
        effective_T_gas_K = T_surface_K
    else:
        # T_gas_K is a temperature input, same category-1 class as
        # T_surface_K — refuse (pre-b-304 this was another silent 0.0).
        effective_T_gas_K = _deposition_finite_scalar("T_gas_K", T_gas_K)
        if effective_T_gas_K <= 0.0:
            raise DepositionInputRefusal(
                "T_gas_K",
                T_gas_K,
                "must be above absolute zero",
            )
    if alpha_s == 0.0:
        # Category 3 (see above): perfectly non-sticking surface; the
        # zero is real, not a refusal.
        return 0.0
    if equilibrium_pressure_pa is None:
        try:
            driving_pressure_pa = _wall_deposition_driving_pressure_pa(
                species,
                P_local_pa,
                T_surface_K,
                vapor_pressure_data=vapor_pressure_data,
                reactive_product_backstop=reactive_product_backstop,
                stable_condensation_product_backstop=(
                    stable_condensation_product_backstop
                ),
                antoine_extrapolations=antoine_extrapolations,
                antoine_extrapolation_warnings=antoine_extrapolation_warnings,
                diagnostic_out=diagnostic_out,
                wall_pO2_Pa=wall_pO2_Pa,
            )
        except WallSaturationPressureRefusal as exc:
            if diagnostic_out is not None:
                diagnostic_out['wall_saturation_pressure_pa'] = None
                diagnostic_out['wall_saturation_pressure_refused'] = True
                diagnostic_out['wall_saturation_pressure_refusal_reason'] = (
                    exc.reason
                )
            raise
        if (
            diagnostic_out is not None
            and diagnostic_out.get('wall_saturation_pressure_refused')
        ):
            raise WallSaturationPressureRefusal(
                species,
                T_surface_K,
                str(diagnostic_out.get(
                    'wall_saturation_pressure_refusal_reason',
                    'saturation_pressure_unavailable',
                )),
            )
    else:
        equilibrium_pressure_pa = _finite_nonnegative_value(
            equilibrium_pressure_pa, label='surface equilibrium pressure')
        driving_pressure_pa = max(0.0, P_local_pa - equilibrium_pressure_pa)
    if driving_pressure_pa <= 0.0:
        return 0.0

    # Incoming HKL incidence is J_inc = p/sqrt(2*pi*m*k_B*T_gas), so the
    # kinetic gas temperature belongs in this coefficient. T_surface remains
    # in P_sat(T_surface) above; conflating the two overstates cold-wall arrival.
    # Extract the per-Pa coefficient by calling the unit-pressure helper.
    collision_coefficient_per_pa = _hkl_impingement_flux_mol_m2_s(
        species,
        1.0,
        effective_T_gas_K,
        vapor_pressure_data=vapor_pressure_data,
    )
    k_hkl_per_pa = alpha_s * collision_coefficient_per_pa
    if not math.isfinite(k_hkl_per_pa) or k_hkl_per_pa <= 0.0:
        return 0.0

    # Sanitise ``regime_factor`` BEFORE computing mt_weight.
    # Finite out-of-range still clamps to [0, 1]: regime_factor=2 made
    # ``1.0 - 2.0 = -1.0`` → ``max(0.0, -1.0) = 0.0`` → free-mol
    # shortcut and the unbounded HKL flux (codex pre-0.5.2 Phase B P1).
    # That clamp is legitimate. Non-finite is not a bound: coercing NaN
    # to 0.0 (viscous) understates deposition ~120x, and coercing it to
    # 1.0 re-opens the HKL shortcut. Invalid input must refuse.
    _f = _deposition_finite_scalar("regime_factor", regime_factor)
    _f = max(0.0, min(1.0, _f))
    mt_weight = 1.0 - _f

    # Free-molecular shortcut: when the regime weight collapses the MT
    # resistance to zero, the series reduces to pure HKL. Skip the MT
    # branch entirely (avoids spurious dependence on the legacy fallback
    # D_AB constant in tests that don't configure overhead pressure).
    if mt_weight <= 0.0:
        flux = k_hkl_per_pa * driving_pressure_pa
        rate = continuous_wall_deposition_flux(
            bulk_pressure_pa=P_local_pa,
            equilibrium_pressure_pa=max(
                0.0, P_local_pa - driving_pressure_pa
            ),
            collision_coefficient_mol_m2_s_pa=(
                collision_coefficient_per_pa
            ),
            sticking_coefficient=alpha_s,
            gas_resistance_pa_m2_s_mol=0.0,
            wall_temperature_K=T_surface_K,
        )
        if diagnostic_out is not None:
            diagnostic_out.update(rate.to_dict())
        return flux

    # k_MT per Pa: Sh_eff × D_AB / (L_pipe × R × T_gas). T_gas (bulk)
    # sets the ideal-gas denominator; T_surface (wall) sets the
    # saturation pressure (already consumed by driving_pressure_pa).
    # D_AB is evaluated at diffusivity_temperature_K when the stage
    # path supplies the film temperature; otherwise at T_gas. Sh has no
    # Schmidt factor, so no other gas property moves. See
    # _stage_film_temperature_K. The denominator stays at bulk T_gas:
    # Q = n_dot*R*T_bulk/p_in, and NTU = (Sh*D/Dh)*A/Q equals
    # k_MT*A*p/n_dot only with that bulk T.
    # 0.5.3 Phase B: Sh enhancement reads the RADIAL stirring axis as a
    # configured gas-side transport proxy; no EM/vortex field is solved here.
    # Backward-compat: if the caller passes only the legacy positional
    # ``stir_factor`` (pre-Phase-B path, or a unit test exercising the
    # BSL Sh relation directly), the helper treats it as the radial
    # equivalent — see ``_stirring_enhanced_sherwood`` doc.
    sherwood_eff = _stirring_enhanced_sherwood(
        stir_factor,
        radial_stir_factor=radial_stir_factor,
    )
    if diffusivity_temperature_K is None:
        diffusivity_T_K = effective_T_gas_K
    else:
        diffusivity_T_K = _deposition_finite_scalar(
            'diffusivity_temperature_K', diffusivity_temperature_K,
        )
        if diffusivity_T_K <= 0.0:
            raise DepositionInputRefusal(
                'diffusivity_temperature_K',
                diffusivity_temperature_K,
                'must be above absolute zero',
            )
    if (overhead_pressure_pa is not None
            and math.isfinite(overhead_pressure_pa)
            and overhead_pressure_pa > 0.0):
        d_ab_m2_s = _chapman_enskog_d_ab_m2_s(
            species, diffusivity_T_K,
            float(overhead_pressure_pa),
            carrier=carrier_gas,
        )
        if not math.isfinite(d_ab_m2_s) or d_ab_m2_s <= 0.0:
            d_ab_m2_s = DEFAULT_BINARY_DIFFUSION_M2_S
    else:
        d_ab_m2_s = DEFAULT_BINARY_DIFFUSION_M2_S
    if not math.isfinite(d_ab_m2_s) or d_ab_m2_s <= 0.0:
        # MT diffusion coefficient invalid (species/carrier missing
        # from the LJ table AND the legacy fallback constant also
        # zeroed — pathological). In viscous regime where the
        # boundary-layer rate-limits, an invalid k_MT means INFINITE
        # boundary-layer resistance, not "HKL escapes the gate" — so
        # fail closed. Pure free-molecular (``mt_weight == 0``) already
        # returned the pure-HKL value above before reaching this
        # branch. Codex pre-0.5.2 Phase B P1+P2.
        return 0.0
    k_mt_per_pa = (
        sherwood_eff * d_ab_m2_s
        / (pipe_diameter_m * GAS_CONSTANT_J_MOL_K * effective_T_gas_K)
    )
    if not math.isfinite(k_mt_per_pa) or k_mt_per_pa <= 0.0:
        # Same fail-closed rationale.
        return 0.0

    # Series resistance with regime-weighted boundary-layer term. The
    # MT resistance ``1/k_MT`` is scaled DOWN by ``mt_weight`` (i.e.,
    # the apparent k_MT is INFLATED in free-molecular regime to make
    # the boundary-layer resistance negligible). At ``mt_weight=1``
    # (viscous) the form is pure series-resistance; at ``mt_weight=0``
    # (free-molecular, handled by the early return above) it would be
    # pure HKL.
    inv_k_total = 1.0 / k_hkl_per_pa + mt_weight / k_mt_per_pa
    if not math.isfinite(inv_k_total) or inv_k_total <= 0.0:
        return 0.0
    flux = driving_pressure_pa / inv_k_total
    rate = continuous_wall_deposition_flux(
        bulk_pressure_pa=P_local_pa,
        equilibrium_pressure_pa=max(0.0, P_local_pa - driving_pressure_pa),
        collision_coefficient_mol_m2_s_pa=collision_coefficient_per_pa,
        sticking_coefficient=alpha_s,
        gas_resistance_pa_m2_s_mol=mt_weight / k_mt_per_pa,
        wall_temperature_K=T_surface_K,
    )
    if not math.isfinite(flux):
        # Belt-and-suspenders: a non-finite product (e.g., +inf / +inf
        # → NaN) still escapes the per-branch checks above on some
        # platforms. Fail closed at the exit.
        return 0.0
    if diagnostic_out is not None:
        diagnostic_out.update(rate.to_dict())
    return flux


def _mean_free_path_m(
    pressure_pa: float,
    T_K: float,
    molecular_diameter_m: float | None = None,
    carrier_gas: str = DEFAULT_CARRIER_GAS,
) -> float:
    if molecular_diameter_m is None:
        molecular_diameter_m = _carrier_collision_diameter_m(carrier_gas)
    if pressure_pa <= 0.0:
        return math.inf
    if T_K <= 0.0 or molecular_diameter_m <= 0.0:
        return 0.0
    try:
        return _single_species_mean_free_path_m_unchecked(
            pressure_pa,
            T_K,
            molecular_diameter_m,
        )
    except ZeroDivisionError:
        # Preserve the prior limit when positive finite inputs underflow to a
        # zero denominator.
        return math.inf


def _knudsen_number(
    pressure_pa: float,
    T_K: float,
    characteristic_length_m: float,
    *,
    carrier_gas: str = DEFAULT_CARRIER_GAS,
    molecular_diameter_m: float | None = None,
) -> float:
    if characteristic_length_m <= 0.0:
        return math.inf
    return (
        _mean_free_path_m(
            pressure_pa,
            T_K,
            molecular_diameter_m=molecular_diameter_m,
            carrier_gas=carrier_gas,
        )
        / characteristic_length_m
    )


def minimum_pressure_mbar_for_knudsen(
    *,
    gas_temperature_C: float,
    pipe_diameter_m: float,
    pipe_segments: list[PipeSegment] | None = None,
    carrier_gas: str = DEFAULT_CARRIER_GAS,
    knudsen_ceiling: float = FREE_MOLECULAR_KNUDSEN_MIN,
) -> dict[str, Any]:
    """Return the total-pressure floor set by the controlling pipe diameter."""

    if not is_declared_real_scalar(
        gas_temperature_C,
        allow_numeric_str=True,
    ):
        raise _knudsen_input_refusal(
            reason='invalid_knudsen_gas_temperature',
            field='gas_temperature_C',
            value=gas_temperature_C,
            detail='gas_temperature_C must be finite and above absolute zero',
        )
    gas_temperature_C = float(gas_temperature_C)
    if (
        not math.isfinite(gas_temperature_C)
        or gas_temperature_C <= -CELSIUS_TO_KELVIN_OFFSET
    ):
        raise _knudsen_input_refusal(
            reason='invalid_knudsen_gas_temperature',
            field='gas_temperature_C',
            value=gas_temperature_C,
            detail='gas_temperature_C must be finite and above absolute zero',
        )
    ceiling = float(knudsen_ceiling)
    if not math.isfinite(ceiling) or ceiling <= 0.0:
        raise ValueError('knudsen_ceiling must be finite and positive')
    fallback_diameter_m = _require_knudsen_pipe_diameter(
        pipe_diameter_m,
        'pipe_diameter_m',
    )
    lengths = [('default_pipe', fallback_diameter_m)]
    for segment in pipe_segments or ():
        name = str(getattr(segment, 'name', 'default_pipe'))
        lengths.append((
            name,
            _require_knudsen_pipe_diameter(
                getattr(segment, 'inner_diameter_m', fallback_diameter_m),
                f'{name}.inner_diameter_m',
            ),
        ))
    controlling_name, controlling_length_m = min(
        lengths,
        key=lambda item: item[1],
    )
    temperature_K = max(
        gas_temperature_C + CELSIUS_TO_KELVIN_OFFSET,
        1.0,
    )
    collision = _carrier_collision_diameter_diagnostic(carrier_gas)
    collision_diameter_m = float(collision['carrier_collision_diameter_m'])

    # Premise: the typed refusal starts at Kn=lambda/L >= Kn_ceiling.
    # Algebra: lambda=k_B*T/(sqrt(2)*pi*d^2*P), hence
    # P_min=k_B*T/(sqrt(2)*pi*d^2*L*Kn_ceiling). Unit check: (J/K*K)/m^3
    # = N/m^2 = Pa; /100 gives mbar. Sanity: hotter gas or a smaller pipe
    # raises P_min, while a larger pipe lowers it.
    minimum_pressure_pa = _minimum_pressure_pa_for_knudsen(
        temperature_K,
        collision_diameter_m,
        controlling_length_m,
        ceiling,
    )
    return {
        'minimum_pressure_pa': minimum_pressure_pa,
        'minimum_pressure_mbar': minimum_pressure_pa / 100.0,
        'knudsen_ceiling': ceiling,
        'gas_temperature_C': gas_temperature_C,
        'carrier_gas': str(carrier_gas),
        'carrier_collision_diameter_m': collision_diameter_m,
        'controlling_segment': controlling_name,
        'controlling_characteristic_length_m': controlling_length_m,
        'formula': 'k_B*T/(sqrt(2)*pi*d^2*L*Kn_ceiling)',
    }


def _knudsen_regime_factor(knudsen_number: float) -> float:
    if not math.isfinite(knudsen_number):
        return 1.0
    if knudsen_number <= 0.0:
        return 0.0
    factor = knudsen_number / (knudsen_number + CONTINUUM_BUFFER_KN)
    return max(0.0, min(1.0, factor))


def _invalid_pipe_diameter_diagnostic(
    exc: KnudsenRegimeRefusal,
    *,
    field: str,
    raw_value: Any,
    overhead_pressure_mbar: float,
    gas_temperature_C: float,
    regime_factor: float | None,
    segment_name: str | None = None,
) -> dict[str, Any]:
    try:
        pipe_diameter_m = _finite_or_none(float(raw_value))
    except (TypeError, ValueError):
        pipe_diameter_m = None
    try:
        diagnostic_regime_factor = (
            None if regime_factor is None else float(regime_factor)
        )
    except (TypeError, ValueError):
        diagnostic_regime_factor = None
    segment: dict[str, Any] | None = None
    if segment_name is not None:
        segment = {
            'name': segment_name,
            'reason_refused': INVALID_PIPE_DIAMETER_REASON,
            'characteristic_length_m': pipe_diameter_m,
        }
    return {
        'status': 'refused',
        'reason': INVALID_PIPE_DIAMETER_REASON,
        'reason_refused': INVALID_PIPE_DIAMETER_REASON,
        'detail': str(exc.diagnostic.get('detail') or exc),
        'field': field,
        'regime': 'invalid',
        'knudsen_number': None,
        'mean_free_path_m': None,
        'overhead_pressure_mbar': max(0.0, float(overhead_pressure_mbar)),
        'gas_temperature_C': float(gas_temperature_C),
        'pipe_diameter_m': pipe_diameter_m,
        'regime_factor': diagnostic_regime_factor,
        'segments': [] if segment is None else [segment],
        'warnings': [
            'Pipe diameter is invalid; condensation routing refused.'
        ],
    }


def knudsen_regime_diagnostic(
    *,
    overhead_pressure_mbar: float,
    gas_temperature_C: float,
    pipe_diameter_m: float,
    pipe_segments: list[PipeSegment] | None = None,
    regime_factor: float | None = None,
    carrier_gas: str = DEFAULT_CARRIER_GAS,
) -> dict[str, Any]:
    if not is_declared_real_scalar(
        overhead_pressure_mbar,
        allow_numeric_str=True,
    ):
        raise _knudsen_input_refusal(
            reason='invalid_knudsen_overhead_pressure',
            field='overhead_pressure_mbar',
            value=overhead_pressure_mbar,
            detail=(
                'overhead_pressure_mbar must be finite and non-negative'
            ),
        )
    overhead_pressure_mbar = float(overhead_pressure_mbar)
    if (
        not math.isfinite(overhead_pressure_mbar)
        or overhead_pressure_mbar < 0.0
    ):
        raise _knudsen_input_refusal(
            reason='invalid_knudsen_overhead_pressure',
            field='overhead_pressure_mbar',
            value=overhead_pressure_mbar,
            detail=(
                'overhead_pressure_mbar must be finite and non-negative'
            ),
        )
    if not is_declared_real_scalar(
        gas_temperature_C,
        allow_numeric_str=True,
    ):
        raise _knudsen_input_refusal(
            reason='invalid_knudsen_gas_temperature',
            field='gas_temperature_C',
            value=gas_temperature_C,
            detail='gas_temperature_C must be finite and above absolute zero',
        )
    gas_temperature_C = float(gas_temperature_C)
    if (
        not math.isfinite(gas_temperature_C)
        or gas_temperature_C <= -CELSIUS_TO_KELVIN_OFFSET
    ):
        raise _knudsen_input_refusal(
            reason='invalid_knudsen_gas_temperature',
            field='gas_temperature_C',
            value=gas_temperature_C,
            detail='gas_temperature_C must be finite and above absolute zero',
        )

    pressure_pa = overhead_pressure_mbar * 100.0
    gas_temperature_K = max(
        gas_temperature_C + CELSIUS_TO_KELVIN_OFFSET,
        1.0,
    )
    carrier_diagnostic = _carrier_collision_diameter_diagnostic(carrier_gas)
    carrier_collision_diameter_m = float(
        carrier_diagnostic['carrier_collision_diameter_m']
    )
    try:
        fallback_diameter_m = _require_knudsen_pipe_diameter(
            pipe_diameter_m, 'pipe_diameter_m')
    except KnudsenRegimeRefusal as exc:
        return _invalid_pipe_diameter_diagnostic(
            exc,
            field='pipe_diameter_m',
            raw_value=pipe_diameter_m,
            overhead_pressure_mbar=overhead_pressure_mbar,
            gas_temperature_C=gas_temperature_C,
            regime_factor=regime_factor,
        )
    mean_free_path_m = _mean_free_path_m(
        pressure_pa,
        gas_temperature_K,
        molecular_diameter_m=carrier_collision_diameter_m,
        carrier_gas=carrier_gas,
    )

    segments: list[dict[str, Any]] = []
    source_segments = list(pipe_segments or ())
    if not source_segments:
        source_segments = [
            PipeSegment(
                name='default_pipe',
                upstream_stage='',
                downstream_stage='',
                wall_temperature_C=float(gas_temperature_C),
                length_m=0.0,
                inner_diameter_m=fallback_diameter_m,
            )
        ]

    worst_regime = KnudsenRegime.VISCOUS
    severity = {
        KnudsenRegime.VISCOUS: 0,
        KnudsenRegime.TRANSITIONAL: 1,
        KnudsenRegime.FREE_MOLECULAR: 2,
    }
    for segment in source_segments:
        raw_diameter_m = getattr(
            segment, 'inner_diameter_m', fallback_diameter_m)
        segment_name = str(getattr(segment, 'name', 'default_pipe'))
        try:
            diameter_m = _require_knudsen_pipe_diameter(
                raw_diameter_m, f'{segment_name}.inner_diameter_m')
        except KnudsenRegimeRefusal as exc:
            return _invalid_pipe_diameter_diagnostic(
                exc,
                field=f'{segment_name}.inner_diameter_m',
                raw_value=raw_diameter_m,
                overhead_pressure_mbar=overhead_pressure_mbar,
                gas_temperature_C=gas_temperature_C,
                regime_factor=regime_factor,
                segment_name=segment_name,
            )
        knudsen_number = _knudsen_number(
            pressure_pa,
            gas_temperature_K,
            diameter_m,
            carrier_gas=carrier_gas,
            molecular_diameter_m=carrier_collision_diameter_m,
        )
        regime = classify_knudsen_regime(knudsen_number)
        if severity[regime] > severity[worst_regime]:
            worst_regime = regime
        segments.append({
            'name': segment_name,
            'knudsen_number': _finite_or_none(knudsen_number),
            'regime': regime.value,
            'characteristic_length_m': diameter_m,
            'regime_factor': _knudsen_regime_factor(knudsen_number),
        })

    global_knudsen_number = _knudsen_number(
        pressure_pa,
        gas_temperature_K,
        fallback_diameter_m,
        carrier_gas=carrier_gas,
        molecular_diameter_m=carrier_collision_diameter_m,
    )
    global_regime = classify_knudsen_regime(global_knudsen_number)
    if severity[global_regime] > severity[worst_regime]:
        worst_regime = global_regime

    warnings: list[str] = []
    carrier_warning = carrier_diagnostic.get('warning')
    if carrier_warning:
        warnings.append(str(carrier_warning))
    carrier_status_fields: dict[str, Any] = {}
    if carrier_diagnostic['carrier_gas_status'] == 'unsupported_carrier_fallback':
        carrier_status_fields = {
            'requested_carrier_gas': carrier_diagnostic['requested_carrier_gas'],
            'applied_carrier_gas': carrier_diagnostic['applied_carrier_gas'],
            'carrier_gas_status': carrier_diagnostic['carrier_gas_status'],
            'carrier_gas_reason': carrier_diagnostic['carrier_gas_reason'],
            'carrier_collision_diameter_source': (
                carrier_diagnostic['carrier_collision_diameter_source']
            ),
        }
    status = 'ok'
    reason = ''
    if worst_regime is KnudsenRegime.FREE_MOLECULAR:
        status = 'warning'
        reason = KNUDSEN_REFUSAL_REASON
        warnings.append(
            'Knudsen number is outside viscous-flow validity; continuous '
            'free-molecular surface transport applied.'
        )
    elif worst_regime is KnudsenRegime.TRANSITIONAL:
        status = 'warning'
        reason = KNUDSEN_TRANSITION_REASON
        warnings.append(
            'Knudsen number is transitional; surface deposition carries '
            'extra uncertainty and uses the continuity correction.'
        )

    return {
        'status': status,
        'reason': reason,
        'regime': worst_regime.value,
        'knudsen_number': _finite_or_none(global_knudsen_number),
        'mean_free_path_m': _finite_or_none(mean_free_path_m),
        'overhead_pressure_mbar': max(0.0, float(overhead_pressure_mbar)),
        'gas_temperature_C': float(gas_temperature_C),
        'carrier_gas': str(carrier_gas),
        'carrier_collision_diameter_m': carrier_collision_diameter_m,
        **carrier_status_fields,
        'pipe_diameter_m': fallback_diameter_m,
        'regime_factor': (
            _knudsen_regime_factor(global_knudsen_number)
            if regime_factor is None else float(regime_factor)
        ),
        'segments': segments,
        'warnings': warnings,
    }


def _finite_or_none(value: float) -> float | None:
    value = float(value)
    return value if math.isfinite(value) else None


def _campaign_requires_viscous_flow(campaign_name: str | None) -> bool:
    if campaign_name is None:
        return True
    name = str(campaign_name)
    if not name:
        return True
    known_campaigns = {phase.name for phase in CampaignPhase} | {
        'C0b_p_cleanup', 'C2A_continuous', 'C2A_staged', 'C3',
    }
    if name not in known_campaigns:
        raise ValueError(f'unknown campaign for viscous-flow policy: {name!r}')
    return name in {
        'C2A',
        'C2A_continuous',
        'C2A_STAGED',
        'C2A_staged',
    }




def stage_visit_key(stage: CondensationStage) -> tuple[int, int]:
    """Visit order for route(). sub_order is 0 except the K trap, which is 1.

    Sorting by stage_number alone would visit the K trap with stage 4, but
    could not place it after stage 7: (4, any sub_order) stays before 5.
    A mutation that sets the trap's stage_number above 7 moves it after
    stage 7 and turns the visit-order pin red.
    """

    return (int(stage.stage_number), int(stage.sub_order))


def _stage_alpha_surface_key(stage: CondensationStage) -> str:
    if int(stage.sub_order) != 0 and getattr(stage, 'stage_key', ''):
        return str(stage.stage_key)
    return f'stage_{int(stage.stage_number)}'


def _allocate_total_by_weights(
    total: float,
    weights: Mapping[str, float],
) -> Dict[str, float]:
    if total <= 0.0:
        return {}
    positive = [
        (str(name), float(weight))
        for name, weight in weights.items()
        if float(weight) > 0.0
    ]
    weight_total = sum(weight for _, weight in positive)
    if weight_total <= 0.0:
        return {}
    allocated: Dict[str, float] = {}
    running = 0.0
    for name, weight in positive[:-1]:
        value = float(total) * weight / weight_total
        allocated[name] = value
        running += value
    last_name = positive[-1][0]
    allocated[last_name] = max(0.0, float(total) - running)
    return allocated




def _wall_segment_account_fractions(
    wall_deposit_by_segment_species: Mapping[str, Mapping[str, float]],
    species: str,
    wall_deposit_kg: float,
    pipe_segments: list[PipeSegment],
) -> Dict[str, float]:
    if wall_deposit_kg <= 0.0:
        return {}
    segment_by_name = {segment.name: segment for segment in pipe_segments}
    fractions: Dict[str, float] = {}
    for segment_name, species_kg in wall_deposit_by_segment_species.items():
        segment_kg = float(species_kg.get(species, 0.0))
        if segment_kg <= 0.0:
            continue
        segment = segment_by_name.get(segment_name)
        if segment is None:
            continue
        fractions[segment.wall_deposit_account] = segment_kg / wall_deposit_kg
    return _allocate_total_by_weights(1.0, fractions)


def _segment_stage_number(stage_name: str) -> int | None:
    token = str(stage_name)
    if not token.startswith('stage_'):
        return None
    suffix = token.removeprefix('stage_')
    return int(suffix) if suffix.isdecimal() else None


def _saturation_extrapolation_records(
    notes: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Copy out-of-domain saturation qualifications, excluding refusals.

    A refused fit is a typed refusal, not a best estimate. An extrapolated
    fit is a best estimate and must keep this qualification (d-367).
    """

    records: list[dict[str, Any]] = []
    for key, record in notes.items():
        if not isinstance(record, Mapping):
            continue
        status = record.get('status')
        authority = record.get('authority_level')
        if status == 'refused' or authority == 'unavailable':
            continue
        if authority != 'extrapolated' and status != 'extrapolated':
            continue
        published = dict(record)
        published['telemetry_key'] = str(key)
        records.append(published)
    return records


def cold_spot_diagnostic(
    pipe_segments: list[PipeSegment],
    vapor_species_kg_hr: Mapping[str, float],
    *,
    active_stage_numbers: tuple[int, ...] | None = None,
    margin_C: float = COLD_SPOT_MARGIN_C,
    upstream_hot_wall_min_C: float | None = None,
    temps: Mapping[str, float] | None = None,
    vapor_pressure_data: Mapping[str, Any] | None = None,
    species_partial_pressures_pa_by_segment: (
        Mapping[str, Mapping[str, float]] | None
    ) = None,
    surviving_species_kg_hr_by_segment: (
        Mapping[str, Mapping[str, float]] | None
    ) = None,
) -> dict[str, Any]:
    """Flag pipe segments that would condense flowing vapor too early.

    Landing-temperature cold spots stay a fixed engineering-threshold
    check. Upstream hot-wall fouling is the per-species dew point:
    the partial pressure of the mixture that arrives at that segment,
    after upstream capture, above the wall saturation pressure. That
    inversion gives Na about 425 C at 100 Pa (1 mbar), from the
    Browning-Potter saturation owner (extrapolated below its certified
    band); Fe bake-off is about 1775 C at that same pressure. A uniform
    temperature is not a second gate, and the inlet partial is not a
    stand-in for a later segment. ``upstream_hot_wall_min_C`` is
    accepted and ignored so a stage-0 schedule band cannot reintroduce
    one (b-282).

    Invariant: no arriving species flow is a silent 0.0. Every hot-wall
    judgement is one segment's arriving partial pressure compared with
    that species' P_sat(T_wall), or a typed refusal of that quantity.
    When a surviving-flow map is supplied, a missing segment or a
    missing species key is a typed refusal. Only an explicit finite
    zero (the species was captured upstream) skips the judgement. A
    positive flow at or below the 1e-15 kg/hr mass floor is still
    arriving: that floor is not the zero. With no surviving-flow map
    the inlet rate is the arriving flow, and the same predicate
    decides it. A missing or invalid arriving pressure, or a refused
    wall P_sat, is a typed refusal (d-367). It is not a clear and it
    is not a supersaturation finding. A computed P_sat outside the
    certified fit keeps that best estimate and publishes the
    extrapolation on the judgement. The coating gate reads those
    judgements. Declared reactive wall reactions use the same wall
    saturation law on deposition and diagnostic paths; a refused law
    is never replaced by P_sat = 0.
    """

    # The historical uniform floor is not a violation threshold.
    del upstream_hot_wall_min_C
    margin_C = _finite_nonnegative_value(margin_C, label='margin_C')
    findings: list[dict[str, Any]] = []
    upstream_hot_wall_findings: list[dict[str, Any]] = []
    upstream_hot_wall_judgements: list[dict[str, Any]] = []
    upstream_hot_wall_refusals: list[dict[str, Any]] = []

    def _hot_wall_refusal(
        segment: PipeSegment,
        species: str,
        kg_hr: float,
        wall_T_C: float,
        target_stage_number: int,
        **fields: Any,
    ) -> dict[str, Any]:
        return {
            'status': 'refused',
            'output_status': 'refused',
            'quantity': 'upstream_hot_wall',
            'segment': segment.name,
            'account': segment.wall_deposit_account,
            'species': str(species),
            'kg_hr': kg_hr,
            'wall_temperature_C': wall_T_C,
            'target_stage_number': target_stage_number,
            **fields,
        }

    def _flow_is_explicit_zero(flow_kg_hr: float) -> bool:
        """Only an exact 0.0 kg/hr skips a hot-wall judgement.

        Premise: upstream capture is stored as a finite 0.0, not as a
        mass-accounting floor. Algebra: the species arrives iff
        flow_kg_hr > 0. Units: kg/hr. Sanity: Fe at 1e-16 kg/hr with
        an arriving partial of 100 Pa at 1400 C has P_sat(1673.15 K)
        ≈ 1.14 Pa, so the wall is supersaturated and must be a
        violation. The 1e-15 kg/hr deposit-dust floor is not this
        predicate. Both the inlet rate (when no surviving-flow map is
        supplied) and the surviving rate go through this function.
        """

        return flow_kg_hr == 0.0

    for species, raw_kg_hr in vapor_species_kg_hr.items():
        kg_hr = _finite_nonnegative_value(
            raw_kg_hr,
            label=f'vapor flow for {species}',
        )
        # No surviving-flow map: the inlet rate is the arriving flow.
        # Explicit zero is absent. A positive inlet, however small,
        # stays in the chokepoint below. A supplied map can still name
        # a positive arriving flow when the inlet itself is zero.
        if (
            surviving_species_kg_hr_by_segment is None
            and _flow_is_explicit_zero(kg_hr)
        ):
            continue
        target_stage_number = (designated_stage_number(species)
                               if active_stage_numbers is None else
                               active_collector_stage_number(species, active_stage_numbers))
        if target_stage_number is None:
            continue
        # Cold spots keep the engineering dust floor. It is not a
        # hot-wall skip: a positive flow at or below 1e-15 kg/hr is
        # still judged below.
        cold_spot_limit: tuple[float, float] | None = None
        if kg_hr > 1e-15:
            condensation_T_C = _species_condensation_temperature_C(
                species,
                temps=temps,
                vapor_pressure_data=vapor_pressure_data,
            )
            cold_spot_limit = (
                condensation_T_C,
                condensation_T_C - margin_C,
            )
        species_name = str(species)
        for segment in pipe_segments:
            downstream_number = _segment_stage_number(segment.downstream_stage)
            if downstream_number is None:
                continue
            if downstream_number > target_stage_number:
                continue
            wall_T_C = float(segment.wall_temperature_C)
            # One lookup: this segment's arriving stream. There is no
            # inlet-pressure fallback. An explicit finite zero means the
            # species was captured upstream and is not judged here. A
            # missing species key is not that zero (b-282 / d-367).
            arriving_kg_hr: float | None = kg_hr
            flow_refusal: dict[str, Any] | None = None
            if surviving_species_kg_hr_by_segment is not None:
                segment_flows = surviving_species_kg_hr_by_segment.get(
                    segment.name
                )
                if (
                    segment_flows is None
                    or species_name not in segment_flows
                ):
                    # Absent segment and absent species are the same
                    # missing input. Neither one is an explicit 0.0.
                    arriving_kg_hr = None
                    flow_refusal = {
                        'refusal_type': 'DepositionInputRefusal',
                        'parameter': 'surviving_species_kg_hr',
                        'reason': 'missing',
                    }
                else:
                    raw_flow = segment_flows[species_name]
                    try:
                        arriving_kg_hr = float(raw_flow)
                    except (TypeError, ValueError):
                        arriving_kg_hr = math.nan
                    if (
                        not math.isfinite(arriving_kg_hr)
                        or arriving_kg_hr < 0.0
                    ):
                        arriving_kg_hr = None
                        flow_refusal = {
                            'refusal_type': 'DepositionInputRefusal',
                            'parameter': 'surviving_species_kg_hr',
                            'reason': 'must be finite and non-negative',
                        }
            species_reaches_segment = (
                flow_refusal is not None
                or (
                    arriving_kg_hr is not None
                    and not _flow_is_explicit_zero(arriving_kg_hr)
                )
            )
            if species_reaches_segment:
                judged_kg_hr = (
                    kg_hr if arriving_kg_hr is None else arriving_kg_hr
                )
                # Missing and non-positive pressures are not a completed
                # clear. The value has to be this segment's arriving
                # partial, finite and positive.
                p_local_pa = None
                pressure_refusal_fields: dict[str, Any] | None = flow_refusal
                if flow_refusal is None:
                    segment_partials = None
                    if species_partial_pressures_pa_by_segment is not None:
                        segment_partials = (
                            species_partial_pressures_pa_by_segment.get(
                                segment.name
                            )
                        )
                    if (
                        segment_partials is None
                        or species_name not in segment_partials
                    ):
                        pressure_refusal_fields = {
                            'refusal_type': 'DepositionInputRefusal',
                            'parameter': 'species_partial_pressure_pa',
                            'reason': 'missing',
                        }
                    else:
                        raw_partial = segment_partials[species_name]
                        try:
                            candidate_pa = float(raw_partial)
                        except (TypeError, ValueError):
                            candidate_pa = math.nan
                        if math.isfinite(candidate_pa) and candidate_pa > 0.0:
                            p_local_pa = candidate_pa
                        else:
                            pressure_refusal_fields = {
                                'refusal_type': 'DepositionInputRefusal',
                                'parameter': 'species_partial_pressure_pa',
                                'reason': 'must be finite and positive',
                            }
                if pressure_refusal_fields is not None:
                    refusal = _hot_wall_refusal(
                        segment,
                        species_name,
                        judged_kg_hr,
                        wall_T_C,
                        target_stage_number,
                        **pressure_refusal_fields,
                    )
                    upstream_hot_wall_refusals.append(refusal)
                    upstream_hot_wall_judgements.append({
                        **refusal,
                        'partial_pressure_pa': None,
                        'saturation_pressure_pa': None,
                        'extrapolations': [],
                    })
                else:
                    # Premise: fouling requires p_i > P_sat(T_wall) at the
                    # mixture that arrives here (mandate hot-wall invariant).
                    # Algebra: supersaturation iff p_local_Pa - P_sat_Pa > 0.
                    # Units: both pressures are Pa. Sanity: Fe
                    # P_sat(1673.15 K) ≈ 1.14 Pa, so 100 Pa Fe is ~88-fold
                    # supersaturated. Browning-Potter Na P_sat(773.15 K)
                    # ≈ 552 Pa (extrapolated), so 100 Pa Na is undersaturated.
                    # At total 5*P_sat, inlet Na/Fe/carrier = 0.5/4/0.5 times
                    # P_sat. After 90% Fe capture, Dalton gives Na pressure
                    # 5*P_sat*0.5/(0.5+0.4+0.5) = (25/14)*P_sat ≈ 986 Pa:
                    # Pa times a dimensionless ratio, now above saturation.
                    # A refused P_sat is not P_sat = 0.
                    # Out-of-domain P_sat is kept and qualified.
                    wall_T_K = wall_T_C + CELSIUS_TO_KELVIN_OFFSET
                    # Read this evaluation from a private dict, then copy it
                    # into any active route telemetry context. The private
                    # dict is what this diagnostic publishes. Leaving the
                    # records only in a context-or-discard dict dropped the
                    # qualification whenever no context was set (b-282).
                    context_notes, context_warnings = _resolve_antoine_telemetry(
                        None,
                        None,
                    )
                    call_notes: dict[str, dict[str, Any]] = {}
                    call_warnings: list[str] = []
                    wall_pO2_pa = None
                    if (
                        segment_partials is not None
                        and 'O2' in segment_partials
                    ):
                        wall_pO2_pa = _finite_nonnegative_value(
                            segment_partials['O2'],
                            label='O2 partial pressure',
                        )
                    P_sat_pa, saturation_refused = _try_antoine_psat_pa(
                        species_name,
                        wall_T_K,
                        vapor_pressure_data=vapor_pressure_data,
                        antoine_extrapolations=call_notes,
                        antoine_extrapolation_warnings=call_warnings,
                        wall_pO2_Pa=wall_pO2_pa,
                    )
                    if context_notes is not None:
                        for note_key, note_record in call_notes.items():
                            context_notes.setdefault(note_key, note_record)
                    if context_warnings is not None:
                        for warning in call_warnings:
                            if warning not in context_warnings:
                                context_warnings.append(warning)
                    extrapolations = _saturation_extrapolation_records(
                        call_notes
                    )
                    saturation_known = (
                        not saturation_refused
                        and P_sat_pa is not None
                        and math.isfinite(P_sat_pa)
                    )
                    if not saturation_known:
                        note = call_notes.get(
                            f'{species_name}#wall:{wall_T_K}',
                            {},
                        )
                        refusal = _hot_wall_refusal(
                            segment,
                            species_name,
                            judged_kg_hr,
                            wall_T_C,
                            target_stage_number,
                            refusal_type=str(
                                note.get('refusal_type')
                                or 'WallSaturationPressureRefusal'
                            ),
                            reason=str(
                                note.get('reason')
                                or 'saturation_pressure_unavailable'
                            ),
                        )
                        upstream_hot_wall_refusals.append(refusal)
                        upstream_hot_wall_judgements.append({
                            **refusal,
                            'partial_pressure_pa': p_local_pa,
                            'saturation_pressure_pa': None,
                            'extrapolations': [],
                        })
                    else:
                        violated = p_local_pa > P_sat_pa
                        judgement = {
                            'segment': segment.name,
                            'account': segment.wall_deposit_account,
                            'species': species_name,
                            'kg_hr': judged_kg_hr,
                            'wall_temperature_C': wall_T_C,
                            'target_stage_number': target_stage_number,
                            'status': 'violation' if violated else 'clear',
                            'partial_pressure_pa': p_local_pa,
                            'saturation_pressure_pa': P_sat_pa,
                            'extrapolations': extrapolations,
                        }
                        upstream_hot_wall_judgements.append(judgement)
                        if violated:
                            finding = {
                                'segment': segment.name,
                                'account': segment.wall_deposit_account,
                                'species': species_name,
                                'kg_hr': judged_kg_hr,
                                'wall_temperature_C': wall_T_C,
                                'target_stage_number': target_stage_number,
                                'warning': (
                                    f'upstream hot-wall violation {segment.name}: '
                                    f'{species} local pressure exceeds wall '
                                    f'saturation at {wall_T_C:.1f} C before stage '
                                    f'{target_stage_number}'
                                ),
                            }
                            if extrapolations:
                                finding['partial_pressure_pa'] = p_local_pa
                                finding['saturation_pressure_pa'] = P_sat_pa
                                finding['extrapolations'] = extrapolations
                            upstream_hot_wall_findings.append(finding)
            if cold_spot_limit is None:
                continue
            condensation_T_C, threshold_C = cold_spot_limit
            if wall_T_C >= threshold_C:
                continue
            findings.append({
                'segment': segment.name,
                'account': segment.wall_deposit_account,
                'species': str(species),
                'kg_hr': kg_hr,
                'wall_temperature_C': wall_T_C,
                'condensation_temperature_C': condensation_T_C,
                'margin_C': margin_C,
                'target_stage_number': target_stage_number,
                'warning': (
                    f'cold spot {segment.name}: {species} sees '
                    f'{wall_T_C:.1f} C before stage {target_stage_number}; '
                    f'threshold {threshold_C:.1f} C'
                ),
            })

    warnings = [str(finding['warning']) for finding in findings]
    upstream_hot_wall_warnings = [
        str(finding['warning'])
        for finding in upstream_hot_wall_findings
    ]
    upstream_hot_wall_extrapolations = [
        {
            'segment': judgement['segment'],
            'account': judgement['account'],
            'species': judgement['species'],
            'wall_temperature_C': judgement['wall_temperature_C'],
            'partial_pressure_pa': judgement['partial_pressure_pa'],
            'saturation_pressure_pa': judgement['saturation_pressure_pa'],
            'supersaturated': judgement['status'] == 'violation',
            'records': judgement['extrapolations'],
        }
        for judgement in upstream_hot_wall_judgements
        if judgement['extrapolations']
    ]
    return {
        'has_cold_spot': bool(findings),
        'margin_C': margin_C,
        'warnings': warnings,
        'findings': findings,
        'has_upstream_hot_wall_violation': bool(upstream_hot_wall_findings),
        'upstream_hot_wall_min_C': None,
        'upstream_hot_wall_warnings': upstream_hot_wall_warnings,
        'upstream_hot_wall_findings': upstream_hot_wall_findings,
        'upstream_hot_wall_judgements': upstream_hot_wall_judgements,
        'upstream_hot_wall_extrapolations': upstream_hot_wall_extrapolations,
        'upstream_hot_wall_refused': bool(upstream_hot_wall_refusals),
        'upstream_hot_wall_refusals': upstream_hot_wall_refusals,
    }


STAGE_PURITY_VERDICT_PURE = 'PURE'
STAGE_PURITY_VERDICT_MIXED = 'MIXED'
STAGE_PURITY_VERDICT_CONTAMINATED = 'CONTAMINATED'
STAGE_PURITY_VERDICT_INDETERMINATE = 'INDETERMINATE'
STAGE_PURITY_VERDICTS = frozenset((
    STAGE_PURITY_VERDICT_PURE,
    STAGE_PURITY_VERDICT_MIXED,
    STAGE_PURITY_VERDICT_CONTAMINATED,
    STAGE_PURITY_VERDICT_INDETERMINATE,
))
STAGE_PURITY_NO_CAPTURED_MASS = 'no_captured_mass'


def stage_purity_report(train: CondensationTrain) -> dict[str, dict[str, Any]]:
    """Classify each stage's accumulated product as designated or impurity."""

    report: dict[str, dict[str, Any]] = {}
    for stage in train.stages:
        stage_number = int(stage.stage_number)
        explicit_key = getattr(stage, 'stage_key', '') or ''
        stage_key = stage_key_for_stage(
            stage,
            falsey_sub_order_is_zero=True,
            include_collector_fallback=False,
        ) or f'stage_{stage_number}'
        collected_kg = {
            species: _finite_nonnegative_value(
                raw_kg,
                label=f'stage {stage_number} inventory for {species}',
            )
            for species, raw_kg in stage.collected_kg.items()
        }
        if explicit_key:
            accepted_species = accepted_species_for_stage_key(explicit_key)
            coproduct_species = frozenset(
                species for species in coproduct_species_for_stage_number(stage_number)
                if species in accepted_species
            )
        else:
            accepted_species = accepted_species_for_stage_number(stage_number)
            coproduct_species = coproduct_species_for_stage_number(stage_number)
        designated_species_kg: dict[str, float] = {}
        coproduct_species_kg: dict[str, float] = {}
        impurity_species_kg: dict[str, float] = {}
        activity = {
            species: collected_kg[species] > 1e-12
            for species in sorted(accepted_species)
            if species in collected_kg
        }
        for species, kg in sorted(collected_kg.items()):
            if abs(kg) <= 1e-12:
                continue
            if species in coproduct_species:
                coproduct_species_kg[species] = kg
            elif species in accepted_species:
                designated_species_kg[species] = kg
            else:
                impurity_species_kg[species] = kg

        designated_kg = (
            sum(designated_species_kg.values())
            + sum(coproduct_species_kg.values())
        )
        impurity_kg = sum(impurity_species_kg.values())
        total_kg = designated_kg + impurity_kg
        if total_kg <= 1e-12:
            purity_fraction = None
            verdict = STAGE_PURITY_VERDICT_INDETERMINATE
        else:
            purity_fraction = designated_kg / total_kg
            if purity_fraction > 0.95:
                verdict = STAGE_PURITY_VERDICT_PURE
            elif purity_fraction >= 0.80:
                verdict = STAGE_PURITY_VERDICT_MIXED
            else:
                verdict = STAGE_PURITY_VERDICT_CONTAMINATED

        stage_report = {
            'stage_number': stage_number,
            'label': stage.label,
            'accepted_species': sorted(accepted_species),
            'designated_species_kg': designated_species_kg,
            'coproduct_species_kg': coproduct_species_kg,
            'impurity_species_kg': impurity_species_kg,
            'designated_kg': designated_kg,
            'impurity_kg': impurity_kg,
            'total_kg': total_kg,
            'purity_fraction': purity_fraction,
            'verdict': verdict,
            'warning': (
                'non-designated condensate present'
                if impurity_kg > 1e-12 else ''
            ),
        }
        if verdict == STAGE_PURITY_VERDICT_INDETERMINATE:
            stage_report['reason'] = STAGE_PURITY_NO_CAPTURED_MASS
        if activity:
            stage_report['activity'] = activity
        report[stage_key] = stage_report
    return report


class Stage3SilicaExposureRefusal(DepositionInputRefusal):
    """An open fused-silica cartridge has positive or unknown alkali supply."""

    # Preserve already committed source vapor. The existing partial-commit
    # stop prevents replay; a silica admission refusal must not rewind an
    # unrelated evaporation/native-Fe transition made earlier in the hour.
    terminal_refusal = False

    def __init__(self, diagnostic: Mapping[str, Any]):
        self.stage3_route_diagnostic = copy.deepcopy(dict(diagnostic))
        super().__init__('stage3_route', diagnostic, 'silica_exposed_to_alkali')
