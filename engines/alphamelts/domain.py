"""AlphaMELTS composition-domain gate.

AlphaMELTS operates on the MELTS 14-oxide basis (see
``docs-private/chemistry-engine-binding-spec-2026-05-14.md`` §7 -- "VapoRock
receiving metal/sulfide/salt accounts. Filter at entry."). Anything
non-silicate (native metals, halides, sulfides, elemental S, chlorates,
carbonates, nitrates, etc.) must be rejected before the chemistry call —
these species violate MELTS solid-solution / liquid models and produce
silent garbage on output.

Mirrors :meth:`simulator.melt_backend.alphamelts.AlphaMELTSBackend._domain_gate`
exactly (same thresholds, same non-oxide detection heuristic) so the
provider-side and adapter-side gates report identical rejection reasons
for the same composition. Centralising the rules here means a future
threshold change touches one place.

The gate does **not** raise. It returns ``(valid, warnings)`` so the
kernel planner / provider can decide whether to surface
``status='out_of_domain'`` or short-circuit with an empty diagnostic.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

from engines.domain_reason import OutOfDomainReason, reason_value
from engines.engine_commissioning import engine_commissioning

# Canonical MELTS 14-oxide basis. Sourced verbatim from
# ``simulator.melt_backend.alphamelts.MELTS_OXIDE_BASIS`` so the provider
# domain matches what the adapter actually feeds AlphaMELTS.
MELTS_OXIDE_BASIS: Tuple[str, ...] = (
    'SiO2', 'TiO2', 'Al2O3', 'FeO', 'Fe2O3', 'MgO', 'CaO',
    'Na2O', 'K2O', 'Cr2O3', 'MnO', 'P2O5', 'NiO', 'CoO',
)
_MELTS_OXIDE_SET = frozenset(MELTS_OXIDE_BASIS)

# Aliases the adapter recognises (same map as
# ``alphamelts.MELTS_OXIDE_ALIASES``); kept duplicated rather than
# imported because the provider package must stay importable without
# pulling in the legacy adapter module.
_OXIDE_ALIASES: Dict[str, str] = {oxide.lower(): oxide for oxide in MELTS_OXIDE_BASIS}
_OXIDE_ALIASES.update({
    'feo_total': 'FeO_total',
    'feot': 'FeO_total',
    'feototal': 'FeO_total',
    'feo_tot': 'FeO_total',
})
# Default SiO2 calibration band. Within [CRASH_FLOOR, 100] it is a trust
# window the rail owns; BELOW the floor it is not a trust question at all,
# because the engine dies.
#
# MEASURED 2026-08-16 (docs-private/research/2026-08-16-rump-hotwire/report.md):
# with the band lowered, alphaMELTS SIGABRTs on ALL 40 multi-component
# sub-30 wt% points, in 2-4.5 s, reproduced in fresh isolated processes.
# Alkali basalt, dunite and komatiite die at 34.0 wt%; tholeiite returns at
# 33.96 (with no activities) and dies at 31.65. This was NOT the
# Fe-free + imposed-absolute-fO2 guard -- these are full multi-oxide
# Fe-bearing rump compositions, and the crash happens anyway.
#
# So the earlier comment here, that outside the band MELTS can still compute
# and the rail merely distrusts it, is FALSE below the floor and has been
# removed. A configurable band without a floor would let an operator set
# 28 wt% on the strength of that claim and take a SIGABRT.
#
# The floor is set at the most conservative observed death (34.0), not the
# most permissive (31.65): tholeiite survives slightly lower, but a floor
# must hold for every composition the rail can present, and three of four
# basalts die at 34.
#
# t-894: these names are aliases of data/engine_commissioning.yaml
# (alphamelts.sio2_wt_pct). Do not re-hardcode a second band here.
# FALLBACK values that used to live on these lines:
#   _SIO2_CRASH_FLOOR_WT_PCT = 34.0
#   DEFAULT_SIO2_MIN_WT_PCT = 30.0
#   DEFAULT_SIO2_MAX_WT_PCT = 80.0
_ALPHAMELTS_COMMISSIONING = engine_commissioning('alphamelts')
if _ALPHAMELTS_COMMISSIONING.sio2_wt_pct.observed_crash_floor_wt_pct is None:
    raise RuntimeError(
        'alphamelts commissioning row is missing '
        'sio2_wt_pct.observed_crash_floor_wt_pct'
    )
_SIO2_CRASH_FLOOR_WT_PCT = float(
    _ALPHAMELTS_COMMISSIONING.sio2_wt_pct.observed_crash_floor_wt_pct
)
DEFAULT_SIO2_MIN_WT_PCT = float(
    _ALPHAMELTS_COMMISSIONING.sio2_wt_pct.certified.minimum
)
DEFAULT_SIO2_MAX_WT_PCT = float(
    _ALPHAMELTS_COMMISSIONING.sio2_wt_pct.certified.maximum
)
DEFAULT_SILICATE_NETWORK_BAND_WT_PCT: Tuple[float, float] = (
    DEFAULT_SIO2_MIN_WT_PCT,
    DEFAULT_SIO2_MAX_WT_PCT,
)
_MAJOR_OXIDE_MIN_TOTAL_WT_PCT = 95.0

CONSTRAINT_OXIDE_BASIS = 'oxide_basis'
CONSTRAINT_SILICATE_NETWORK_BAND = 'silicate_network_band'
CONSTRAINT_MAJOR_OXIDE_SUM = 'major_oxide_sum'

# Halides / sulfur that, if encountered as elements in a species name,
# disqualify the species outright (mirrors
# ``alphamelts._is_non_oxide_species_name``).
_NON_OXIDE_ELEMENT_FLAGS = frozenset({'Cl', 'F', 'Br', 'I', 'S'})


@dataclass(frozen=True)
class DomainGateAssessment:
    """Structured domain-gate result, including every failed constraint."""

    valid: bool
    warnings: Tuple[str, ...]
    reason: str | None
    failed_constraints: Tuple[str, ...]
    silicate_network_band_wt_pct: Tuple[float, float]

    @property
    def outside_certified_band(self) -> bool:
        """Whether any composition constraint names a certified-band miss."""
        return CONSTRAINT_SILICATE_NETWORK_BAND in self.failed_constraints


def _resolve_silicate_network_band(
    silicate_network_band: Sequence[float] | None,
) -> Tuple[float, float]:
    if silicate_network_band is None:
        # The DEFAULT is grandfathered and deliberately NOT floor-checked.
        # Note what that means: the default lower bound is 30.0, which is
        # BELOW the measured 34.0 crash floor, so the default band admits a
        # 30-34 wt% sliver in which three of four basalts SIGABRT. That is a
        # PRE-EXISTING hazard, not one the rail-owned band introduced, and
        # narrowing the default is golden-affecting -- it must be a separate,
        # deliberate decision rather than a side effect of adding the floor.
        # Filed rather than silently changed.
        return DEFAULT_SILICATE_NETWORK_BAND_WT_PCT
    if len(silicate_network_band) != 2:
        raise ValueError(
            'silicate_network_band must be a (min_wt_pct, max_wt_pct) pair'
        )
    minimum = float(silicate_network_band[0])
    maximum = float(silicate_network_band[1])
    if (
        minimum != minimum
        or maximum != maximum
        or minimum in (float('inf'), float('-inf'))
        or maximum in (float('inf'), float('-inf'))
        or minimum > maximum
    ):
        raise ValueError(
            'silicate_network_band must be a finite min<=max wt% interval, '
            f'got {tuple(silicate_network_band)!r}'
        )
    # Non-bypassable for an EXPLICIT band. Below the floor alphaMELTS SIGABRTs rather than
    # returning a distrusted number, so this is doctrine category (1) -- the
    # engine CANNOT compute -- not category (2) out-of-domain physics. It is
    # the same class as the adapter's Fe-free + imposed-absolute-fO2
    # SIGSEGV guard and is
    # equally not a knob. Widening the band is a trust decision; lowering it
    # past the floor is a crash.
    # Passing the default explicitly must behave exactly like passing nothing;
    # an API where the documented default is itself rejected is a trap.
    if (minimum, maximum) == DEFAULT_SILICATE_NETWORK_BAND_WT_PCT:
        return DEFAULT_SILICATE_NETWORK_BAND_WT_PCT
    if minimum < _SIO2_CRASH_FLOOR_WT_PCT:
        raise ValueError(
            f'silicate_network_band lower bound {minimum} wt% is below the '
            f'measured alphaMELTS crash floor of {_SIO2_CRASH_FLOOR_WT_PCT} '
            'wt%. All 40 multi-component sub-30 wt% points SIGABRT '
            '(2026-08-16 rump-hotwire); three of four basalts die at 34.0. '
            'The rump is MELTS-INOPERABLE, not MELTS-untrusted -- route it '
            'to IMCC, which returns on 38 of the same 40 points.'
        )
    return (minimum, maximum)


class AlphaMELTSDomainGate:
    """Validate a melt composition against MELTS' 14-oxide basis.

    The gate enforces the four constraints listed in goal #8 checklist
    item 2:

    1. **MELTS oxide basis** — species must canonicalise into the
       :data:`MELTS_OXIDE_BASIS` set (or its alias map). Non-oxide
       species (native metals, halides, sulfides, elemental S) are
       rejected.
    2. **Fe redox policy** — the gate does not encode the redox split
       (Fe3Fet ratio / fO2 buffer) itself, but flags compositions where
       Fe is supplied as elemental ``Fe`` (which violates the oxide
       basis); the redox enforcement is performed by
       ``AlphaMELTSBackend._normalize_composition_to_melts_basis`` which
       raises if FeO_total is supplied without an explicit redox policy.
    3. **Silicate-network criteria** — SiO2 inside the rail-owned
       calibration band (default [30, 80] wt%) is recorded as an
       uncertified constraint, not a provider veto; sum of major oxides
       > 95 wt% remains a malformed-composition refusal. The observed
       crash floor at 34.0 wt% is evidence metadata used to annotate
       an actual subprocess death, not a pre-run refusal.
    4. **Composition-only gate** — operating-point checks live at the
       transport/provider layer where temperature and pressure are available.
       This validator has no T/P inputs and must not claim to certify them.

    Returns ``(valid, warnings)``; never raises. The caller routes the
    rejected composition elsewhere (e.g. Stage 0 cleanup) or surfaces
    the warning through the kernel diagnostic channel.
    """

    @staticmethod
    def validate(
        composition_wt_pct: Mapping[str, float],
        *,
        silicate_network_band: Sequence[float] | None = None,
    ) -> Tuple[bool, List[str]]:
        """Validate ``composition_wt_pct`` against the MELTS 14-oxide basis.

        Parameters
        ----------
        composition_wt_pct:
            Mapping ``species_name -> wt%``. Must be derived from the
            silicate-oxide melt projection (``MeltState.composition_wt_pct``
            or the kernel's account-view oxide projection). Non-oxide
            species in this mapping are treated as a domain violation.
        silicate_network_band:
            Rail-owned ``(min, max)`` SiO2 wt% interval. ``None`` uses
            :data:`DEFAULT_SILICATE_NETWORK_BAND_WT_PCT` ([30, 80]).

        Returns
        -------
        ``(valid, warnings)`` -- ``valid`` is ``True`` iff every check
        passed; ``warnings`` lists the human-readable rejection reasons.
        """
        assessment = AlphaMELTSDomainGate.assess(
            composition_wt_pct,
            silicate_network_band=silicate_network_band,
        )
        return assessment.valid, list(assessment.warnings)

    @staticmethod
    def validate_with_reason(
        composition_wt_pct: Mapping[str, float],
        *,
        silicate_network_band: Sequence[float] | None = None,
    ) -> Tuple[bool, List[str], str | None]:
        """Validate and return the structured out-of-domain reason code."""
        assessment = AlphaMELTSDomainGate.assess(
            composition_wt_pct,
            silicate_network_band=silicate_network_band,
        )
        return assessment.valid, list(assessment.warnings), assessment.reason

    @staticmethod
    def assess(
        composition_wt_pct: Mapping[str, float],
        *,
        silicate_network_band: Sequence[float] | None = None,
    ) -> DomainGateAssessment:
        """Validate and report every failed constraint by name.

        ``failed_constraints`` distinguishes the rail-owned silicate-
        network band from the oxide-basis and major-oxide-sum checks.
        ``reason`` keeps the existing first-wins ``OutOfDomainReason``
        token so current callers stay golden-neutral.
        """
        band = _resolve_silicate_network_band(silicate_network_band)
        sio2_min_wt_pct, sio2_max_wt_pct = band
        warnings: List[str] = []
        failed: List[str] = []
        reason: OutOfDomainReason | None = None

        if not composition_wt_pct:
            warnings.append(
                'AlphaMELTSDomainGate: empty composition; cannot equilibrate.'
            )
            return DomainGateAssessment(
                valid=False,
                warnings=tuple(warnings),
                reason=OutOfDomainReason.MAJOR_SUM.value,
                failed_constraints=(CONSTRAINT_MAJOR_OXIDE_SUM,),
                silicate_network_band_wt_pct=band,
            )

        canonical_wt: Dict[str, float] = {}
        non_oxides: List[str] = []
        unrecognised: List[str] = []
        for raw_name, raw_wt in composition_wt_pct.items():
            try:
                wt = float(raw_wt)
            except (TypeError, ValueError):
                warnings.append(
                    f'AlphaMELTSDomainGate: unparseable wt% for {raw_name!r}'
                )
                continue
            if wt != wt or wt in (float('inf'), float('-inf')):
                warnings.append(
                    f'AlphaMELTSDomainGate: non-finite wt% for {raw_name!r}'
                )
                continue
            if wt < 0.0:
                reason = reason or OutOfDomainReason.MAJOR_SUM
                if CONSTRAINT_MAJOR_OXIDE_SUM not in failed:
                    failed.append(CONSTRAINT_MAJOR_OXIDE_SUM)
                warnings.append(
                    f'AlphaMELTSDomainGate: negative wt% for {raw_name!r}'
                )
                continue
            if wt == 0.0:
                continue
            oxide = _canonical_oxide_name(raw_name)
            if oxide is None:
                if _is_non_oxide_species_name(raw_name):
                    non_oxides.append(str(raw_name))
                else:
                    unrecognised.append(str(raw_name))
                continue
            if oxide == 'FeO_total':
                # FeO_total is recognised by the adapter (it triggers the
                # explicit-redox-policy gate) but is NOT a MELTS 14-oxide
                # basis member. Keep it in the canonical accounting map so
                # the major-oxide gate sees valid total-iron basalt while the
                # adapter's redox split still runs cleanly downstream.
                canonical_wt[oxide] = canonical_wt.get(oxide, 0.0) + wt
            else:
                canonical_wt[oxide] = canonical_wt.get(oxide, 0.0) + wt

        if non_oxides:
            reason = OutOfDomainReason.FORBIDDEN_SPECIES
            failed.append(CONSTRAINT_OXIDE_BASIS)
            warnings.append(
                'AlphaMELTSDomainGate: non-oxide species present '
                f'(metal / sulfide / halide -- must route through Stage 0 '
                f'first): {sorted(non_oxides)}'
            )
        if unrecognised:
            reason = reason or OutOfDomainReason.FORBIDDEN_SPECIES
            if CONSTRAINT_OXIDE_BASIS not in failed:
                failed.append(CONSTRAINT_OXIDE_BASIS)
            warnings.append(
                'AlphaMELTSDomainGate: unrecognised species outside MELTS '
                f'14-oxide basis: {sorted(unrecognised)}'
            )

        sio2_pct = canonical_wt.get('SiO2', 0.0)
        missing_silica = sio2_pct <= 0.0
        if missing_silica or sio2_pct < sio2_min_wt_pct or sio2_pct > sio2_max_wt_pct:
            # SiO2=0 is the ordinary no-silicate-network basis gate (a
            # malformed melt, not an uncertified one). Other band misses
            # are uncertified: the provider must not veto; the adapter
            # notice path (authority=extrapolated) runs the engine.
            failed.append(CONSTRAINT_SILICATE_NETWORK_BAND)
            warnings.append(
                f'AlphaMELTSDomainGate: SiO2 = {sio2_pct:.3f} wt% outside '
                f'MELTS calibration range '
                f'[{sio2_min_wt_pct}, {sio2_max_wt_pct}] wt%.'
            )
            if missing_silica:
                reason = reason or OutOfDomainReason.SILICATE_WINDOW

        # Major oxide sum: MELTS 14-oxide basis members plus FeO_total.
        # FeO_total is not sent to MELTS directly; it is admitted into the
        # silicate-network criterion so the downstream explicit redox split
        # can reject or project it under the redox-policy gate instead of this
        # composition-only gate undercounting valid total-iron basalt.
        major_total = (
            sum(canonical_wt.get(oxide, 0.0) for oxide in MELTS_OXIDE_BASIS)
            + canonical_wt.get('FeO_total', 0.0)
        )
        if major_total <= _MAJOR_OXIDE_MIN_TOTAL_WT_PCT:
            reason = reason or OutOfDomainReason.MAJOR_SUM
            if CONSTRAINT_MAJOR_OXIDE_SUM not in failed:
                failed.append(CONSTRAINT_MAJOR_OXIDE_SUM)
            warnings.append(
                f'AlphaMELTSDomainGate: major-oxide sum = {major_total:.3f} '
                f'wt% <= {_MAJOR_OXIDE_MIN_TOTAL_WT_PCT} wt%; composition '
                'is dominated by non-MELTS species.'
            )

        malformed = (
            CONSTRAINT_OXIDE_BASIS in failed
            or CONSTRAINT_MAJOR_OXIDE_SUM in failed
            or missing_silica
        )
        if malformed and warnings and reason is None:
            reason = OutOfDomainReason.MAJOR_SUM
            if CONSTRAINT_MAJOR_OXIDE_SUM not in failed:
                failed.append(CONSTRAINT_MAJOR_OXIDE_SUM)
        return DomainGateAssessment(
            valid=not malformed,
            warnings=tuple(warnings),
            reason=reason_value(reason) if malformed else None,
            failed_constraints=tuple(failed),
            silicate_network_band_wt_pct=band,
        )

    @staticmethod
    def oxide_basis() -> Tuple[str, ...]:
        """Return the canonical MELTS 14-oxide basis."""
        return MELTS_OXIDE_BASIS

    @staticmethod
    def reject_unsupported_accounts(
        composition_mol_by_account: Mapping[str, Mapping[str, float]],
    ) -> List[str]:
        """Report unsupported ledger accounts present in the input.

        Mirrors :meth:`AlphaMELTSBackend._unsupported_accounts`: any
        account other than ``process.cleaned_melt`` that carries positive
        mol material is reported as a single warning string per
        ``account=species_list`` entry. Returns an empty list when only
        ``process.cleaned_melt`` is populated.

        The provider's :class:`CapabilityProfile.declared_accounts` set
        already filters non-cleaned-melt accounts out at the kernel
        level; this helper is a belt-and-braces gate the provider uses
        when the caller supplies an explicit account mapping (e.g. the
        legacy adapter path) so the same rejection text appears in both
        the kernel-routed and adapter-routed call sites.
        """
        unsupported = []
        for account, species_mol in composition_mol_by_account.items():
            if str(account) == 'process.cleaned_melt':
                continue
            species = sorted(
                str(sp) for sp, mol in (species_mol or {}).items()
                if _safe_float(mol) > 0.0
            )
            if species:
                unsupported.append(f'{account}={species}')
        return sorted(unsupported)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _canonical_oxide_name(name: object) -> str | None:
    """Map a species name to the MELTS oxide basis or return None.

    Mirrors :meth:`AlphaMELTSBackend._canonical_oxide_name`. Strips a
    trailing ``_Liq`` suffix (PetThermoTools convention) and lowercases
    before alias lookup.
    """
    key = str(name).strip()
    if key.endswith('_Liq'):
        key = key[:-4]
    return _OXIDE_ALIASES.get(key.lower())


# MELTS v1.0 / ThermoEngine LiquidMelts endmembers that ARE the parent oxide.
# Identity conversion is valid only for these labels (see
# melts_endmember_to_parent_oxide_activity).
MELTS_LIQUID_OXIDE_ENDMEMBERS: frozenset[str] = frozenset({
    'SiO2',
    'TiO2',
    'Al2O3',
    'Fe2O3',
    'H2O',
})

# Compound MELTS v1.0 liquid endmembers and the parent oxides they carry.
# These are regular-solution coordinates, not parent-oxide activities.
MELTS_LIQUID_COMPOUND_ENDMEMBER_PARENTS: Dict[str, Tuple[str, ...]] = {
    'CaSiO3': ('CaO', 'SiO2'),
    'Ca3(PO4)2': ('CaO', 'P2O5'),
    'Mg2SiO4': ('MgO', 'SiO2'),
    'MgCr2O4': ('MgO', 'Cr2O3'),
    'Fe2SiO4': ('FeO', 'SiO2'),
    'MnSi0.5O2': ('MnO', 'SiO2'),
    'NiSi0.5O2': ('NiO', 'SiO2'),
    'CoSiO3': ('CoO', 'SiO2'),
    'Na2SiO3': ('Na2O', 'SiO2'),
    'KAlSiO4': ('K2O', 'Al2O3', 'SiO2'),
}

MELTS_PARENT_OXIDE_NOT_ENDMEMBER = (
    'typed-refusal:melts_endmember_not_parent_oxide'
)
_ALPHAMELTS_ACTIVITY_REPAIR_NOTICE_PREFIX = 'AlphaMELTS provider omitted'


def canonical_melt_oxide_activity_name(name: object) -> str | None:
    """Map an exact oxide-basis activity label to a canonical key.

    This helper deliberately does not convert endmember, cation, vapor, or
    component labels such as ``Na``, ``Na2SiO3``, or ``Mg2SiO4`` into oxide
    activities. Those labels can be reported diagnostically, but without a
    thermodynamic basis conversion they are not ``Na2O``/``MgO`` activities.
    Compound-endmember refusal (CaO, MgO, Na2O, ...) lives in
    :func:`melts_endmember_to_parent_oxide_activity`.
    """

    key = str(name).strip().strip('"\'')
    if not key:
        return None
    match = re.match(r'^(?:a|activity)\(([^)]+)\)$', key, flags=re.IGNORECASE)
    if match:
        key = match.group(1).strip()
    if key.endswith('_Liq'):
        key = key[:-4]
    oxide = _canonical_oxide_name(key)
    if oxide == 'FeO_total':
        return 'FeO'
    if oxide in _MELTS_OXIDE_SET:
        return oxide
    return None


def canonical_oxide_activity_map(values: Mapping[str, object] | None) -> dict[str, float]:
    """Parent-oxide activities from reported labels.

    This is the map stored as ``diagnostic_oxide_activities``. ``SiO2_Liq``
    becomes ``SiO2``. A raw element label (``Na``, ``K``, ``Fe``) is not an
    oxide activity and is omitted. The first positive value for an oxide wins.
    """

    activities, _notices = _canonical_oxide_activity_map_with_notices(values)
    return activities


def _canonical_oxide_activity_map_with_notices(
    values: Mapping[str, object] | None,
) -> tuple[dict[str, float], tuple[str, ...]]:
    """Project oxide activities and describe values omitted from the map."""

    return _canonical_oxide_value_map_with_notices(
        values,
        field="diagnostic_oxide_activities",
        phase="liquid",
    )


def _canonical_oxide_value_map_with_notices(
    values: Mapping[str, object] | None,
    *,
    field: str,
    phase: str,
) -> tuple[dict[str, float], tuple[str, ...]]:
    """Project canonical oxide values and describe values omitted from the map.

    The map remains numerically identical to :func:`canonical_oxide_activity_map`.
    Notices follow the AlphaMELTS/MAGEMin provider warning convention so a
    projection can surface an invalid value without changing the values
    retained for downstream consumers. ``field`` and ``phase`` identify the
    source map in the warning.
    """
    activities: dict[str, float] = {}
    notices: list[str] = []
    for raw_name, raw_value in dict(values or {}).items():
        oxide = canonical_melt_oxide_activity_name(raw_name)
        if oxide is None:
            continue
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            reason = 'nonnumeric'
        else:
            if math.isfinite(value):
                reason = 'nonpositive' if value <= 0.0 else ''
            else:
                reason = 'nonfinite'
        if reason:
            notices.append(
                f'{_ALPHAMELTS_ACTIVITY_REPAIR_NOTICE_PREFIX} '
                f'{reason} {field} field '
                f'{str(raw_name)!r} for phase {phase}: {raw_value!r}'
            )
            continue
        activities.setdefault(oxide, value)
    return activities, tuple(notices)


def melts_endmember_to_parent_oxide_activity(
    endmember_activities: Mapping[str, float],
    parent_oxide: str,
) -> tuple[float | None, str]:
    """Map MELTS liquid-endmember activities onto one parent-oxide activity.

    Premise: ThermoEngine MELTS liquid is a regular solution on 15
    endmembers. Chemical potential of endmember i is
    ``μ_i = μ_i° + RT ln a_i``, with ``a_i`` referenced to the *pure
    endmember* (Raoultian). The bench set scores parent-oxide activities
    ``a(SiO2)``, ``a(Al2O3)``, ``a(CaO)``, ``a(MgO)``.

    Algebra, identity case: SiO2, TiO2, Al2O3, Fe2O3, and H2O *are*
    liquid endmembers, so the parent-oxide activity is the reported
    endmember activity. ``a_parent = a_endmember``. Both sides are
    dimensionless. Sanity: if the engine reports ``a(SiO2)=0.42``, the
    parent-oxide value is 0.42; at the pure-SiO2 limit both are 1.
    H2O is not in the 14-oxide composition basis, so the basis
    canonical name does not see an ``H2O`` or ``H2O_Liq`` label. The
    identity still holds: the label is the endmember.

    Algebra, compound case: CaO is not an endmember. The Ca-bearing
    liquid endmembers are CaSiO3 and Ca3(PO4)2. Component inversion
    would write ``μ_CaO = μ_CaSiO3 − μ_SiO2`` and
    ``a(CaO) = (a_CaSiO3 / a_SiO2) · exp((μ°_CaSiO3 − μ°_SiO2 − μ°_CaO)/RT)``.
    The exponential requires ``μ°`` of *pure liquid CaO*. Pure CaO is
    not a realizable MELTS liquid composition — every Ca endmember also
    carries SiO2 or P2O5 — so the model does not define that standard
    state. The vapor-rail proxy ``a ≈ ν · a_endmember`` in
    ``_oxide_component_stoichiometry`` is explicitly *not* a pure-oxide
    chemical-potential standard state. Using either formula as a scored
    residual against experimental ``a(CaO)`` would fabricate a number
    the model does not produce.

    Same obstruction for every compound parent when this function is
    called without a temperature. Na2O, MgO, FeO, CaO, K2O, and Cr2O3
    have a separate owner, :func:`parent_oxide_janaf_endmember_bridge`,
    which returns a number only when the solve also reports the engine
    pure-endmember μ°. This function does not apply that bridge. A
    same-named key is still not the parent-oxide activity.

    Therefore: identity when the parent is a reported oxide endmember.
    A same-named key is not that identity for any other oxide. Na2O,
    CaO, MgO, FeO, and K2O are typed refusals even when the map
    contains their names. Typed refusal otherwise, naming the compound
    carriers.
    """
    parent = canonical_melt_oxide_activity_name(parent_oxide)
    if parent is None:
        parent = _liquid_oxide_endmember_label(parent_oxide) or str(parent_oxide).strip()
    if not parent:
        return None, f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}: empty parent oxide'

    # Membership before the number. A literal Na2O key is not a(Na2O):
    # Na2O is not a liquid endmember.
    if parent not in MELTS_LIQUID_OXIDE_ENDMEMBERS:
        return _parent_oxide_not_endmember(parent, endmember_activities)

    for label, raw in endmember_activities.items():
        oxide = canonical_melt_oxide_activity_name(label)
        if oxide is None and _liquid_oxide_endmember_label(label) == parent:
            oxide = parent
        if oxide != parent:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0.0 and math.isfinite(value):
            return value, ''

    return None, f'engine returned no positive activity for {parent}'


def _endmember_activity_repair_notices(
    values: Mapping[str, object] | None,
) -> tuple[str, ...]:
    notices: list[str] = []
    for label, raw in dict(values or {}).items():
        parent = canonical_melt_oxide_activity_name(label)
        if parent is None:
            parent = _liquid_oxide_endmember_label(label)
        if parent not in MELTS_LIQUID_OXIDE_ENDMEMBERS:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0.0 and math.isfinite(value):
            continue
        reason = 'nonfinite' if not math.isfinite(value) else 'nonpositive'
        notices.append(
            'SR04:alphamelts_endmember_activity_repaired '
            f'producer=AlphaMELTS field=endmember_activity '
            f'endmember={str(label)!r} parent_oxide={parent} '
            f'action=omitted reason={reason}'
        )
    return tuple(notices)


def _liquid_oxide_endmember_label(name: object) -> str | None:
    """Oxide endmember label, including H2O outside the 14-oxide basis."""

    key = str(name).strip().strip('"\'')
    if not key:
        return None
    match = re.match(r'^(?:a|activity)\(([^)]+)\)$', key, flags=re.IGNORECASE)
    if match:
        key = match.group(1).strip()
    if key.endswith('_Liq'):
        key = key[:-4]
    if key in MELTS_LIQUID_OXIDE_ENDMEMBERS:
        return key
    return None


def _parent_oxide_not_endmember(
    parent: str,
    endmember_activities: Mapping[str, float],
) -> tuple[float | None, str]:
    reported_labels = tuple(str(label) for label in endmember_activities)
    model_carriers = tuple(
        endmember
        for endmember, oxides in MELTS_LIQUID_COMPOUND_ENDMEMBER_PARENTS.items()
        if parent in oxides
    )
    if model_carriers:
        reported_carriers = tuple(
            label
            for label in reported_labels
            if parent in MELTS_LIQUID_COMPOUND_ENDMEMBER_PARENTS.get(label, ())
        )
        reported_text = (
            ', '.join(reported_carriers)
            if reported_carriers
            else f'no {parent}-bearing endmember'
        )
        return None, (
            f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
            f'MELTS liquid endmember basis has no {parent} coordinate; '
            f'{parent} appears only inside {", ".join(model_carriers)} '
            f'and this solve reported {reported_text}; converting those '
            f'endmembers to a({parent}) requires a pure-{parent} liquid '
            f'standard state the model does not define'
        )
    return None, (
        f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
        f'MELTS liquid endmember basis has no {parent} activity'
    )


# Scored parent-oxide activities. The carrier and every engine cofactor
# use the solve's pure-endmember apparent Gibbs energy. The parent uses
# JANAF liquid ΔfG plus element g_ref, except K2O, whose liquid is the
# crystal table plus the cited fusion estimate. The token is the
# flagged-stratum reason prefix.
PARENT_OXIDE_ENDMEMBER_BRIDGE = 'parent_oxide_endmember_bridge'


@dataclass(frozen=True)
class ParentOxideCofactor:
    """One oxide beside the parent in ``carrier = nu_oxide*parent + sum nu_j*j``.

    ``source`` is ``engine`` when ``j`` is a MELTS liquid endmember: both
    ``a_j`` and ``μ°_j`` come from the solve. ``source`` is ``bridge`` when
    ``j`` is itself a parent on this owner: ``a_j`` is that route's activity
    and ``μ°_j`` is that parent's apparent Gibbs energy. ``nu`` is the
    stoichiometric coefficient of ``j`` in the carrier reaction.
    """

    oxide: str
    nu: int | Decimal
    source: str


@dataclass(frozen=True)
class ParentOxideJanafBridge:
    """Carrier reaction that defines one parent-oxide activity.

    ``nu_oxide`` and ``nu_silica`` stay so a silica-only route still prints
    the landed notice. Extra oxides live in ``cofactors``. SiO2, when it is
    in the reaction, is one of those cofactors with ``source='engine'``.
    ``parent_standard`` is ``janaf_liquid`` when ``parent_table`` is the
    liquid ΔfG, or ``nasa_glenn_k2o_liquid`` when the liquid is the cited
    NASA thermo.inp K2O(L) polynomial.
    """

    parent: str
    carrier: str
    nu_oxide: int | Decimal
    nu_silica: int | Decimal
    carrier_table: str
    parent_table: str
    silica_table: str
    reaction: str
    cofactors: tuple[ParentOxideCofactor, ...] = ()
    parent_standard: str = 'janaf_liquid'


_HALF = Decimal('0.5')


PARENT_OXIDE_JANAF_BRIDGES: dict[str, ParentOxideJanafBridge] = {
    'Na2O': ParentOxideJanafBridge(
        parent='Na2O',
        carrier='Na2SiO3',
        nu_oxide=1,
        nu_silica=1,
        carrier_table='Na-017',
        parent_table='Na-013',
        silica_table='O-038',
        reaction='Na2SiO3(l) = Na2O(l) + SiO2(l)',
        cofactors=(ParentOxideCofactor('SiO2', 1, 'engine'),),
    ),
    'MgO': ParentOxideJanafBridge(
        parent='MgO',
        carrier='Mg2SiO4',
        nu_oxide=2,
        nu_silica=1,
        carrier_table='Mg-029',
        parent_table='Mg-009',
        silica_table='O-038',
        reaction='Mg2SiO4(l) = 2 MgO(l) + SiO2(l)',
        cofactors=(ParentOxideCofactor('SiO2', 1, 'engine'),),
    ),
    # 2 FeO + SiO2 = Fe2SiO4. Fe2O3 is a separate MELTS endmember and is
    # not a term. The activity is a(FeO) of Fe2+ only.
    'FeO': ParentOxideJanafBridge(
        parent='FeO',
        carrier='Fe2SiO4',
        nu_oxide=2,
        nu_silica=1,
        carrier_table='',
        parent_table='Fe-019',
        silica_table='O-038',
        reaction='Fe2SiO4(l) = 2 FeO(l) + SiO2(l)',
        cofactors=(ParentOxideCofactor('SiO2', 1, 'engine'),),
    ),
    'CaO': ParentOxideJanafBridge(
        parent='CaO',
        carrier='CaSiO3',
        nu_oxide=1,
        nu_silica=1,
        carrier_table='',
        parent_table='Ca-028',
        silica_table='O-038',
        reaction='CaSiO3(l) = CaO(l) + SiO2(l)',
        cofactors=(ParentOxideCofactor('SiO2', 1, 'engine'),),
    ),
    # 1/2 K2O + 1/2 Al2O3 + SiO2 = KAlSiO4. K2O has no liquid JANAF
    # table. Parent μ° is NASA thermo.inp K2O(L), not K-012 plus fusion.
    'K2O': ParentOxideJanafBridge(
        parent='K2O',
        carrier='KAlSiO4',
        nu_oxide=_HALF,
        nu_silica=1,
        carrier_table='',
        parent_table='K2O(L)',
        silica_table='O-038',
        reaction='KAlSiO4(l) = 1/2 K2O(l) + 1/2 Al2O3(l) + SiO2(l)',
        cofactors=(
            ParentOxideCofactor('Al2O3', _HALF, 'engine'),
            ParentOxideCofactor('SiO2', 1, 'engine'),
        ),
        parent_standard='nasa_glenn_k2o_liquid',
    ),
    # MgO + Cr2O3 = MgCr2O4. a(MgO) is the Mg2SiO4 route, not an endmember.
    'Cr2O3': ParentOxideJanafBridge(
        parent='Cr2O3',
        carrier='MgCr2O4',
        nu_oxide=1,
        nu_silica=0,
        carrier_table='',
        parent_table='Cr-015',
        silica_table='',
        reaction='MgCr2O4(l) = MgO(l) + Cr2O3(l)',
        cofactors=(ParentOxideCofactor('MgO', 1, 'bridge'),),
    ),
}


@dataclass(frozen=True)
class ParentOxideBridgeResult:
    """One bridge decision. ``notice`` is empty unless ``value`` is set.

    ``parent_table``, ``carrier``, and ``parent_standard`` are the
    standard the activity is already on. Callers read these fields.
    They do not search the notice prose for a table id or a carrier.
    """

    value: float | None
    refusal: str
    notice: str
    parent_table: str = ''
    carrier: str = ''
    parent_standard: str = ''


def parent_oxide_endmember_bridge_admits(
    formula: str, quantity: str | None,
) -> bool:
    """Activity rows whose parent has a bridge route.

    Activity coefficients are not this conversion. An empty activity map
    is not the test: the engine has not been called yet.
    """

    if quantity != 'activity':
        return False
    parent = canonical_melt_oxide_activity_name(formula)
    if parent is None:
        parent = _liquid_oxide_endmember_label(formula)
    return parent in PARENT_OXIDE_JANAF_BRIDGES


def _positive_endmember_activity(
    activities: Mapping[str, float], name: str,
) -> float | None:
    for label, raw in activities.items():
        key = str(label).strip().strip('"\'')
        if key.endswith('_Liq'):
            key = key[:-4]
        if key != name:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0.0 and math.isfinite(value):
            return value
    return None


def _reported_standard_gibbs_J_mol(
    standard_gibbs: Mapping[str, float] | None, name: str,
) -> float | None:
    """Finite pure-endmember μ° in J/mol, or None when the solve omitted it."""

    if not isinstance(standard_gibbs, Mapping):
        return None
    for label, raw in standard_gibbs.items():
        key = str(label).strip().strip('"\'')
        if key.endswith('_Liq'):
            key = key[:-4]
        if key != name:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            return value
    return None


def _bridge_nu(nu: int | Decimal) -> Decimal:
    return nu if isinstance(nu, Decimal) else Decimal(nu)


def _bridge_reference_factor(
    delta_J: Decimal, nu_oxide: int | Decimal, temperature_K: Decimal,
) -> Decimal:
    """exp(Δ / (nu_oxide R T)) with the R that built the engine activity.

    Δ is J/mol. R is ``GAS_CONSTANT`` (J/(mol·K)), the same constant
    ``activity_from_chem_potential`` divides by, not the JANAF 8.31441
    used inside a tabulated ΔfG. T is kelvin. The exponent is
    dimensionless. At Δ = 0 the factor is 1.

    The constant is imported here, not at module import. ``domain`` is
    on the path ``simulator`` uses to finish importing.
    """

    from simulator.physical_constants import GAS_CONSTANT_DECIMAL

    exponent = delta_J / (_bridge_nu(nu_oxide) * GAS_CONSTANT_DECIMAL * temperature_K)
    return exponent.exp()


_TOTAL_IRON_SPECIES = frozenset({
    'feo_total', 'feot', 'feototal', 'feo_tot', 'feo_t', 'feo*',
})
_WUSTITE_SPECIES = frozenset({
    'fe(1-x)o', 'fe0.947o', 'fe_to',
})


def _feo_basis_clause(
    species: str | None,
    endmember: str | None,
    component_basis: str | None,
) -> str:
    """d-460 flag when the measured FeO label is not stoichiometric Fe2+.

    The bridge always returns a(FeO) from Fe2SiO4. A total-iron label or a
    wüstite formula is not that quantity. The clause names the default and
    the original label. A stoichiometric FeO row adds nothing.
    """

    labels: list[str] = []
    for role, raw in (
        ('species', species),
        ('endmember', endmember),
        ('component_basis', component_basis),
    ):
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        folded = text.casefold().replace(' ', '')
        if folded in _TOTAL_IRON_SPECIES or folded in _WUSTITE_SPECIES or text != 'FeO':
            labels.append(f'{role}={text}')
    if not labels:
        return ''
    return (
        'feo_basis=default_stoichiometric_Fe2+; '
        'stated_default=a(FeO) from Fe2SiO4 (Fe2+ only); '
        'Fe2O3 is a separate MELTS endmember and is not included; '
        'original=' + '; '.join(labels)
    )


# Oeltjen 1999 p.58: QUAS sits nearly ×3 above KEMS for sample 1 and
# about ×10 above for sample 2. The scored bridge residuals
# (1.5202538318710048 dex at s1 p01, 1889.11 K; 2.139875245391906 dex
# at s2 p01, 1841.65 K) exceed that band by the amounts below.
# excess_kJ = (residual − quas) * R * T * ln(10) / 1000, with
# quas = log10(3) and log10(10), R = GAS_CONSTANT. That energy is the
# half-coefficient lever on μ°(K2O). μ°(KAlSiO4) is the double lever,
# half those energies. MELTS K-bearing liquid mixing is the third open
# candidate. Engine μ°(Al2O3) minus JANAF Al-100 is +1.19 and +1.43
# kJ/mol. Engine μ°(SiO2) minus JANAF O-038 is −0.06 kJ/mol. Those two
# are cleared. The excesses are named and not subtracted. Do not retune.
_K2O_FLAGGED_EXCESS_S1_P01_KJ = Decimal('37.72650982784437319241310445')
_K2O_FLAGGED_EXCESS_S2_P01_KJ = Decimal('40.18965640961800625313569164')
_K2O_LIQUID_NASA_CITATION = (
    'Gurvich 1982 pt1 p377 pt2 p406, carried by McBride, Zehe and '
    'Gordon, NASA/TP-2002-211556 thermo.inp K2O(L) NG-1599; '
    'interval 1013-6000 K; apparent G = (G/(RT))*R*T '
    'with R=8.314510 J/(mol K)'
)


def _published_record_float(node: object, what: str) -> float:
    if isinstance(node, Mapping) and 'value' in node:
        node = node['value']
    try:
        number = float(node)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'NG-1599 {what} is not a float') from exc
    return number


def _k2o_liquid_nasa_segment():
    """The published K2O(L) interval as one Nasa9Segment.

    Coefficients are the NG-1599 record. This does not evaluate G.
    ``Nasa9Segment.evaluate_ratios`` is the only evaluator.
    """

    from simulator.reference_data.nasa_glenn import (
        COMPILATION_ROOT,
        load_record_document,
    )
    from simulator.vapour_rail.nasa_cea import Nasa9Segment

    path = COMPILATION_ROOT / 'records' / 'NG-1599.json'
    document = load_record_document(path)
    if document.get('name_as_published') != 'K2O(L)':
        raise ValueError(f'{path.name} is not K2O(L)')
    intervals = document.get('intervals')
    if not isinstance(intervals, list) or len(intervals) != 1:
        raise ValueError(f'{path.name} does not have one K2O(L) interval')
    interval = intervals[0]
    coefficients = interval.get('a_coefficients')
    if not isinstance(coefficients, list) or len(coefficients) != 7:
        raise ValueError('NG-1599 is missing 7 a-coefficients')
    return Nasa9Segment(
        _published_record_float(interval.get('T_min_K'), 'T_min_K'),
        _published_record_float(interval.get('T_max_K'), 'T_max_K'),
        tuple(
            _published_record_float(coefficient, 'a')
            for coefficient in coefficients
        ),
        _published_record_float(interval.get('b1'), 'b1'),
        _published_record_float(interval.get('b2'), 'b2'),
    )


def _k2o_liquid_parent_clause() -> str:
    """K2O notice text. The flagged excess is not applied to the activity."""

    return (
        'parent_mu0=NASA thermo.inp K2O(L) apparent G = H-T*S '
        'via Nasa9Segment.evaluate_ratios; '
        'k2o_liquid=nasa_thermo_inp_K2O(L); '
        'record=NG-1599; '
        'valid_K=1013-6000; '
        'not JANAF K-012 crystal plus fusion; '
        'not a JANAF liquid table; '
        'b1_does_not_set_H298_to_header_delta_f_H=true; '
        'header_delta_f_H_J_mol=-361700; '
        'liquid_segment_not_valid_at_298.15_K=true; '
        f'{_K2O_LIQUID_NASA_CITATION}; '
        'apparent-G convention, 1 bar; g_ref is not added again; '
        'flagged_offset=not_applied; '
        'flagged_species=mu0_K2O_or_mu0_KAlSiO4_or_K_liquid_mixing; '
        'flagged_lever_mu0_K2O=half_coefficient; '
        'flagged_lever_mu0_KAlSiO4=double_coefficient; '
        'cleared_Al2O3_vs_Al-100_kJ_mol=+1.19/+1.43; '
        'cleared_SiO2_vs_O-038_kJ_mol=-0.06; '
        'flagged_comparator=Oeltjen_1999_p58_QUAS; '
        'quas_s1_factor=3; '
        'quas_s2_factor=10; '
        'flagged_excess_s1_p01_kJ_mol='
        f'+{format(_K2O_FLAGGED_EXCESS_S1_P01_KJ, "f")}; '
        'flagged_excess_s2_p01_kJ_mol='
        f'+{format(_K2O_FLAGGED_EXCESS_S2_P01_KJ, "f")}; '
        'never_retune=true'
    )


def _bridge_parent_apparent_kJ(route: ParentOxideJanafBridge, temperature: Decimal):
    """Parent μ° in kJ/mol on the apparent-G convention, plus its notice.

    ``janaf_liquid`` is ΔfG(parent_table) + Σ n_el g_ref.
    ``nasa_glenn_k2o_liquid`` is NASA thermo.inp K2O(L), record NG-1599,
    evaluated by ``Nasa9Segment.evaluate_ratios``. Apparent G is
    (G/(R T)) · R · T with the NASA CEA R, 8.314510 J/(mol·K). That G
    is already apparent. Do not add g_ref.

    Premise. The card has one interval, 1013 K through 6000 K, and only
    a3, b1, and b2 are nonzero. ``evaluate_ratios`` does not test that
    interval, so this function does, and it does not extrapolate.

    Algebra. G/(R T) comes from ``evaluate_ratios``. For this card that
    is a3·T + b1 − T·(a3·ln T + b2), times R, then divided by 1000.
    The return is ``Decimal(str(that float))`` so the notice and the
    bridge share one value.

    Units. T is kelvin. The return is kJ/mol.

    Sanity. At 1889.11 K, G is −746.148 kJ/mol. The liquid segment is
    not valid at 298.15 K: the header ΔfH is −361700 J/mol, and the
    same coefficients at 298.15 K give H ≈ −335180 J/mol, so b1 does
    not make H(298.15) = ΔfH(298.15). Below 1013 K or above 6000 K
    this raises. JANAF K-012 plus ΔH(1−T/Tm) is a different Cp and is
    not this polynomial.

    The K2O clause names the Oeltjen p.58 QUAS excess. It is not
    subtracted from G or from the activity. The open candidates are
    μ°(K2O) on the half lever, μ°(KAlSiO4) on the double lever, and
    MELTS K-bearing liquid mixing. Engine μ°(Al2O3) versus JANAF
    Al-100 and engine μ°(SiO2) versus JANAF O-038 are cleared on
    that clause.
    """

    if route.parent_standard == 'nasa_glenn_k2o_liquid':
        from simulator.physical_constants import NASA_CEA_R_J_MOL_K
        from simulator.vapour_rail.nasa_cea import NasaCeaSegmentError

        try:
            segment = _k2o_liquid_nasa_segment()
        except (KeyError, TypeError, ValueError, NasaCeaSegmentError) as exc:
            raise ValueError(
                f'NASA thermo.inp K2O(L) NG-1599 is not usable ({exc})'
            ) from exc
        t_min = Decimal(str(segment.T_min_K))
        t_max = Decimal(str(segment.T_max_K))
        if temperature < t_min or temperature > t_max:
            raise ValueError(
                'NASA thermo.inp K2O(L) is tabulated from '
                f'{t_min} K to {t_max} K; '
                f'{temperature} K is outside that interval'
            )
        _cp_r, _h_rt, _s_r, g_over_rt = segment.evaluate_ratios(float(temperature))
        g_kJ = g_over_rt * float(NASA_CEA_R_J_MOL_K) * float(temperature) / 1000.0
        return Decimal(str(g_kJ)), _k2o_liquid_parent_clause()
    if route.parent_standard != 'janaf_liquid':
        raise ValueError(f'unknown parent_standard {route.parent_standard}')
    from simulator.melt_backend.pure_phase_janaf_score import (
        ELEMENT_REFERENCE_TABLES,
        apparent_gibbs_from_janaf_formation_kJ_mol,
        janaf_apparent_element_counts,
    )

    g_app = apparent_gibbs_from_janaf_formation_kJ_mol(
        route.parent, float(temperature), formation_table_id=route.parent_table,
    )
    element_tables = ','.join(
        f'{name}:{ELEMENT_REFERENCE_TABLES[name]}'
        for name in sorted(janaf_apparent_element_counts(route.parent))
    )
    clause = (
        f'parent_mu0=JANAF {route.parent_table} liquid ΔfG plus element '
        f'reference g_ref ({element_tables}), apparent-G convention, 1 bar'
    )
    return g_app, clause


def _silica_only_engine_route(route: ParentOxideJanafBridge) -> bool:
    """Landed Na2O/MgO shape: one engine SiO2 cofactor and a liquid parent."""

    if route.parent_standard != 'janaf_liquid' or len(route.cofactors) != 1:
        return False
    cofactor = route.cofactors[0]
    return cofactor.oxide == 'SiO2' and cofactor.source == 'engine'


def parent_oxide_janaf_endmember_bridge(
    parent_oxide: str,
    *,
    quantity: str,
    temperature_K: float | Decimal | None,
    endmember_activities: Mapping[str, float] | None,
    engine_standard_gibbs_J_mol: Mapping[str, float] | None = None,
    measured_species: str | None = None,
    measured_endmember: str | None = None,
    measured_basis: str | None = None,
    _stack: frozenset[str] = frozenset(),
) -> ParentOxideBridgeResult | None:
    """Parent-oxide activity in one Gibbs frame.

    Returns None when this parent has no closed route. The caller then
    uses :func:`melts_endmember_to_parent_oxide_activity`, which is the
    identity for SiO2, TiO2, Al2O3, Fe2O3, and H2O and a typed refusal
    otherwise. A missing engine μ° is a typed refusal. This function
    does not fall back to putting JANAF ΔfG in for the carrier and SiO2.

    Premise. MELTS reports ``a_i = exp((μ_i − μ°_i,engine) / RT)`` with
    ``R = GAS_CONSTANT``. ``μ°_i,engine`` is ``liq_phase.gibbs_energy``
    of the pure liquid endmember at the solve T and P, in J/mol. That
    number is an apparent Gibbs energy of formation (Berman/Ghiorso,
    Benson-Helgeson): elements are referenced at 298.15 K, so
    ``G_app(T) = ΔfH°(298.15) + ∫Cp dT − T·S°(T)``. JANAF prints
    ``ΔfG(T)``, formation from the elements in their reference states at
    T. The two differ by ``Σ n_el g_ref_el(T)``, and those element terms
    cancel across a balanced reaction only when every species is on the
    same convention. Converting the carrier and SiO2 to JANAF as well
    would cancel the element terms and leave the engine-versus-JANAF
    residual in the activity. That is not this formula.

    Algebra. One carrier reaction,
    ``carrier = nu_oxide * parent + Σ_j nu_j * j``. Reconstruct
    ``μ_i = μ°_i + RT ln a_i`` and
    ``μ_parent = (μ_carrier − Σ_j nu_j μ_j) / nu_oxide``. The activity
    against the pure parent in that frame is
    ``a_parent = exp((μ_parent − μ°_parent) / RT)``. Expanding gives

        a_parent = (a_carrier / Π_j a_j**nu_j)**(1/nu_oxide)
                   * exp(Δ / (nu_oxide R T))
        Δ = μ°_carrier − Σ_j nu_j μ°_j − nu_oxide * G_app(parent)

    The brief's ``Δ_r G°`` of ``carrier → products`` is ``−Δ``. Na2O
    and MgO are this formula with one engine cofactor, SiO2, and the
    same operation order as the landed silica expression, so their
    activities are unchanged. An engine cofactor takes both ``a_j`` and
    ``μ°_j`` from the solve. A bridge cofactor (Cr2O3's MgO) takes
    ``a_j`` from this function and ``μ°_j`` from that parent's apparent
    Gibbs energy, not from an engine endmember. K2O's ``G_app`` is NASA
    thermo.inp K2O(L) via ``Nasa9Segment.evaluate_ratios`` (record
    NG-1599, valid from 1013 K through 6000 K), not K-012 plus fusion.
    b1 on that liquid segment does not set H(298.15) = ΔfH(298.15).
    The excess of the scored K2O residual over Oeltjen's printed QUAS
    band is named on the notice and is not applied. The open
    candidates are μ°(K2O), μ°(KAlSiO4), and MELTS K-bearing liquid
    mixing. Al2O3 versus Al-100 and SiO2 versus O-038 are cleared
    there. Na2O, MgO, FeO,
    and CaO use only an SiO2 cofactor. FeO is the Fe2+ activity from
    Fe2SiO4; Fe2O3 is not a term. A measured label that is not
    stoichiometric FeO is flagged and still scored as that Fe2+
    activity.

    Units. Engine μ° and ``R T`` are J/mol. ``G_app`` is kJ/mol and is
    multiplied by 1000 before the subtraction. ``R`` is J/(mol·K) and T
    is kelvin, so the exponent is dimensionless. Activities stay
    dimensionless. The engine values are the solve's T,P. The parent
    value is 1 bar. This function does not add a parent ``∫V dP``.

    Limiting case, not a JANAF round-trip. At 1673.15 K take engine
    μ°(SiO2) = −1_800_000 J/mol and μ°(Na2SiO3) = −2_400_000 J/mol
    (apparent-G scale; neither is the JANAF ΔfG of that liquid). With
    every cofactor activity 1 and
    ``a(carrier) = exp(−Δ / RT)`` for the Δ above, a(parent) = 1.
    Substituting the JANAF ΔfG of the carrier for the engine μ° does
    not return 1. A pure carrier liquid (every activity 1) is not the
    limit either, unless those μ° equal ``Σ nu_j μ°_j + nu_oxide G_app``.

    The carrier and engine-cofactor standard states are the engine's.
    The parent standard state is moved onto that convention. The result
    is a bridge. Solid references are not converted here;
    ``fusion_comparison_reference`` already moved those onto the liquid
    before this call. This function does not read the constant gamma
    table.
    """

    parent = canonical_melt_oxide_activity_name(parent_oxide)
    if parent is None:
        parent = _liquid_oxide_endmember_label(parent_oxide) or str(parent_oxide).strip()
    route = PARENT_OXIDE_JANAF_BRIDGES.get(parent)
    if route is None:
        return None
    if parent in _stack:
        return ParentOxideBridgeResult(
            None,
            (
                f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                f'parent-oxide bridge recursion returned to {parent}; '
                f'no a({parent}) was invented'
            ),
            '',
        )
    activities = endmember_activities or {}
    if quantity != 'activity':
        _value, reason = melts_endmember_to_parent_oxide_activity(activities, parent)
        return ParentOxideBridgeResult(None, reason, '')
    if temperature_K is None:
        _value, reason = melts_endmember_to_parent_oxide_activity(activities, parent)
        return ParentOxideBridgeResult(None, reason, '')
    try:
        temperature = Decimal(str(temperature_K))
    except (InvalidOperation, TypeError, ValueError):
        return ParentOxideBridgeResult(
            None,
            (
                f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                f'JANAF bridge {route.reaction} needs a finite temperature; '
                f'no a({parent}) was invented'
            ),
            '',
        )
    if not temperature.is_finite() or temperature <= 0:
        return ParentOxideBridgeResult(
            None,
            (
                f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                f'JANAF bridge {route.reaction} needs a finite temperature; '
                f'no a({parent}) was invented'
            ),
            '',
        )
    def _missing_activity(missing: str) -> ParentOxideBridgeResult:
        return ParentOxideBridgeResult(
            None,
            (
                f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                f'JANAF bridge {route.reaction} needs a positive {missing} '
                f'endmember activity and this solve reported none; '
                f'no a({parent}) was invented'
            ),
            '',
        )

    def _missing_mu(missing: str) -> ParentOxideBridgeResult:
        return ParentOxideBridgeResult(
            None,
            (
                f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                f'engine pure-endmember standard-state Gibbs energy was '
                f'not reported for {missing}; no a({parent}) was invented'
            ),
            '',
        )

    carrier_activity = _positive_endmember_activity(activities, route.carrier)
    if carrier_activity is None:
        return _missing_activity(route.carrier)
    for cofactor in route.cofactors:
        if cofactor.source == 'engine':
            if _positive_endmember_activity(activities, cofactor.oxide) is None:
                return _missing_activity(cofactor.oxide)
        elif cofactor.source != 'bridge':
            return ParentOxideBridgeResult(
                None,
                (
                    f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                    f'JANAF bridge {route.reaction} has an unknown cofactor '
                    f'source {cofactor.source!r} for {cofactor.oxide}; '
                    f'no a({parent}) was invented'
                ),
                '',
            )
    # JANAF stays off the module-import path. ``domain`` is imported while
    # ``simulator`` is still initialising, and the helper imports ThermoEngine.
    from simulator.reference_data.janaf import JanafParseError

    try:
        g_app_parent_kJ, parent_clause = _bridge_parent_apparent_kJ(
            route, temperature,
        )
    except (
        JanafParseError, KeyError, ValueError, InvalidOperation,
        OverflowError, ArithmeticError,
    ) as exc:
        if route.parent_standard == 'nasa_glenn_k2o_liquid':
            standard_name = (
                f'NASA thermo.inp {route.parent_table} apparent Gibbs energy'
            )
        else:
            standard_name = (
                f'JANAF apparent Gibbs energy for {route.parent}(l) '
                f'({route.parent_table})'
            )
        return ParentOxideBridgeResult(
            None,
            (
                f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                f'{standard_name} is not usable at '
                f'{temperature} K ({exc}); no extrapolation and '
                f'no a({parent}) was invented'
            ),
            '',
        )
    mu_carrier_J = _reported_standard_gibbs_J_mol(
        engine_standard_gibbs_J_mol, route.carrier,
    )
    if mu_carrier_J is None:
        return _missing_mu(route.carrier)
    # (cofactor, activity, mu_J as Decimal, mu as printed). Engine μ° keeps
    # the float the solve reported so the landed notice text is unchanged.
    ordered: list[tuple[ParentOxideCofactor, float, Decimal, object]] = []
    for cofactor in route.cofactors:
        if cofactor.source == 'engine':
            activity_j = _positive_endmember_activity(activities, cofactor.oxide)
            mu_j = _reported_standard_gibbs_J_mol(
                engine_standard_gibbs_J_mol, cofactor.oxide,
            )
            if activity_j is None:
                return _missing_activity(cofactor.oxide)
            if mu_j is None:
                return _missing_mu(cofactor.oxide)
            ordered.append((cofactor, activity_j, Decimal(str(mu_j)), mu_j))
            continue
        if cofactor.oxide == parent or cofactor.oxide in _stack:
            return ParentOxideBridgeResult(
                None,
                (
                    f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                    f'parent-oxide bridge recursion returned to '
                    f'{cofactor.oxide}; no a({parent}) was invented'
                ),
                '',
            )
        nested = parent_oxide_janaf_endmember_bridge(
            cofactor.oxide,
            quantity=quantity,
            temperature_K=temperature,
            endmember_activities=activities,
            engine_standard_gibbs_J_mol=engine_standard_gibbs_J_mol,
            _stack=_stack | {parent},
        )
        if nested is None or nested.value is None:
            nested_reason = '' if nested is None else nested.refusal
            return ParentOxideBridgeResult(
                None,
                (
                    f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                    f'JANAF bridge {route.reaction} needs a({cofactor.oxide}) '
                    f'from the {cofactor.oxide} bridge and that bridge refused '
                    f'({nested_reason}); no a({parent}) was invented'
                ),
                '',
            )
        nested_route = PARENT_OXIDE_JANAF_BRIDGES.get(cofactor.oxide)
        if nested_route is None:
            return ParentOxideBridgeResult(
                None,
                (
                    f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                    f'{cofactor.oxide} has no parent-oxide bridge; '
                    f'no a({parent}) was invented'
                ),
                '',
            )
        try:
            g_nested_kJ, _nested_clause = _bridge_parent_apparent_kJ(
                nested_route, temperature,
            )
        except (
            JanafParseError, KeyError, ValueError, InvalidOperation,
            OverflowError, ArithmeticError,
        ) as exc:
            return ParentOxideBridgeResult(
                None,
                (
                    f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                    f'JANAF apparent Gibbs energy for {cofactor.oxide} '
                    f'({nested_route.parent_table}) is not usable at '
                    f'{temperature} K ({exc}); no extrapolation and '
                    f'no a({parent}) was invented'
                ),
                '',
            )
        mu_nested = g_nested_kJ * Decimal('1000')
        ordered.append((cofactor, float(nested.value), mu_nested, mu_nested))
    try:
        # Same order as the landed silica expression: start at the carrier,
        # subtract each cofactor, then the parent. An int coefficient uses
        # an int power so Na2O/MgO stay Decimal-identical.
        delta_J = Decimal(str(mu_carrier_J))
        ratio = Decimal(str(carrier_activity))
        for cofactor, activity_j, mu_j, _printed in ordered:
            coeff = _bridge_nu(cofactor.nu)
            delta_J = delta_J - coeff * mu_j
            base = Decimal(str(activity_j))
            if isinstance(cofactor.nu, int):
                ratio = ratio / (base ** cofactor.nu)
            else:
                ratio = ratio / (base ** coeff)
        coeff_p = _bridge_nu(route.nu_oxide)
        delta_J = delta_J - coeff_p * g_app_parent_kJ * Decimal('1000')
        factor = _bridge_reference_factor(delta_J, route.nu_oxide, temperature)
        if isinstance(route.nu_oxide, int):
            powered = ratio ** (Decimal(1) / Decimal(route.nu_oxide))
        else:
            powered = ratio ** (Decimal(1) / coeff_p)
        activity = powered * factor
        value = float(activity)
    except (ValueError, InvalidOperation, OverflowError, ArithmeticError):
        return ParentOxideBridgeResult(
            None,
            (
                f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                f'engine-frame bridge {route.reaction} is not usable at '
                f'{temperature} K; no a({parent}) was invented'
            ),
            '',
        )
    if not math.isfinite(value) or value <= 0.0:
        return ParentOxideBridgeResult(
            None,
            (
                f'{MELTS_PARENT_OXIDE_NOT_ENDMEMBER}:{parent}: '
                f'JANAF bridge {route.reaction} produced a non-positive '
                f'activity at {temperature} K; no a({parent}) was invented'
            ),
            '',
        )
    basis = ''
    if parent == 'FeO':
        basis = _feo_basis_clause(
            measured_species, measured_endmember, measured_basis,
        )
    basis_text = f'{basis}; ' if basis else ''
    if _silica_only_engine_route(route):
        _cofactor, silica_activity, _mu_decimal, mu_silica_J = ordered[0]
        notice = (
            f'{PARENT_OXIDE_ENDMEMBER_BRIDGE}; '
            f'authority=bridge; '
            f'route={route.reaction}; '
            f'carrier={route.carrier}; '
            f'nu_oxide={route.nu_oxide}; nu_SiO2={route.nu_silica}; '
            f'engine_mu0=ThermoEngine pure-liquid-endmember apparent Gibbs '
            f'(Berman/MELTS, elements at 298.15 K) at the solve T,P; '
            f'{parent_clause}; '
            f'pressure=engine mu0 is the solve pressure and the parent apparent '
            f'Gibbs energy is 1 bar; no volume integral; '
            f'T_K={temperature}; '
            f'mu0_{route.carrier}_J_mol={mu_carrier_J}; '
            f'mu0_SiO2_J_mol={mu_silica_J}; '
            f'a_{route.carrier}={carrier_activity}; a_SiO2={silica_activity}; '
            f'{basis_text}a_{parent}={value}'
        )
    else:
        parts = [
            PARENT_OXIDE_ENDMEMBER_BRIDGE,
            'authority=bridge',
            f'route={route.reaction}',
            f'carrier={route.carrier}',
            f'nu_oxide={route.nu_oxide}',
            (
                'engine_mu0=ThermoEngine pure-liquid-endmember apparent Gibbs '
                '(Berman/MELTS, elements at 298.15 K) at the solve T,P'
            ),
            parent_clause,
        ]
        for cofactor, activity_j, _mu_j, printed_mu in ordered:
            if cofactor.source == 'bridge':
                nested_route = PARENT_OXIDE_JANAF_BRIDGES[cofactor.oxide]
                parts.append(
                    f'nu_{cofactor.oxide}={cofactor.nu}; '
                    f'a_{cofactor.oxide} from the {nested_route.carrier} bridge; '
                    f'mu0_{cofactor.oxide}_J_mol={printed_mu}; '
                    f'mu0_{cofactor.oxide} is the parent apparent Gibbs energy, '
                    f'not an engine endmember; '
                    f'a_{cofactor.oxide}={activity_j}'
                )
            else:
                parts.append(
                    f'nu_{cofactor.oxide}={cofactor.nu}; '
                    f'mu0_{cofactor.oxide}_J_mol={printed_mu}; '
                    f'a_{cofactor.oxide}={activity_j}'
                )
        parts.append(
            'pressure=engine mu0 is the solve pressure and the parent apparent '
            'Gibbs energy is 1 bar; no volume integral'
        )
        parts.append(f'T_K={temperature}')
        parts.append(f'mu0_{route.carrier}_J_mol={mu_carrier_J}')
        parts.append(f'mu0_{parent}_kJ_mol={g_app_parent_kJ}')
        parts.append(f'a_{route.carrier}={carrier_activity}')
        if basis:
            parts.append(basis)
        parts.append(f'a_{parent}={value}')
        notice = '; '.join(parts)
    return ParentOxideBridgeResult(
        value,
        '',
        notice,
        parent_table=route.parent_table,
        carrier=route.carrier,
        parent_standard=route.parent_standard,
    )


def _is_non_oxide_species_name(name: object) -> bool:
    """Detect non-oxide species names (metals, halides, sulfides).

    Mirrors :meth:`AlphaMELTSBackend._is_non_oxide_species_name`:

    * No element regex match -> non-oxide-like.
    * No ``O`` element present -> non-oxide.
    * Any of {Cl, F, Br, I, S} present -> halide / sulfide / sulfate /
      chlorate / etc.

    Used by the domain gate to distinguish "wrong oxide name"
    (unrecognised) from "wrong species class" (non-oxide). The latter
    must route through Stage 0 cleanup.
    """
    text = str(name).strip()
    elements = re.findall(r'[A-Z][a-z]?', text)
    if not elements:
        return True
    if 'O' not in elements:
        return True
    return any(element in _NON_OXIDE_ELEMENT_FLAGS for element in elements)


def _safe_float(value: object) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# Re-export the non-oxide detector so tests can pin it directly.
__all__: Iterable[str] = (
    'AlphaMELTSDomainGate',
    'CONSTRAINT_MAJOR_OXIDE_SUM',
    'CONSTRAINT_OXIDE_BASIS',
    'CONSTRAINT_SILICATE_NETWORK_BAND',
    'DEFAULT_SILICATE_NETWORK_BAND_WT_PCT',
    'DEFAULT_SIO2_MAX_WT_PCT',
    'DEFAULT_SIO2_MIN_WT_PCT',
    'DomainGateAssessment',
    'MELTS_LIQUID_COMPOUND_ENDMEMBER_PARENTS',
    'MELTS_LIQUID_OXIDE_ENDMEMBERS',
    'MELTS_OXIDE_BASIS',
    'MELTS_PARENT_OXIDE_NOT_ENDMEMBER',
    'PARENT_OXIDE_ENDMEMBER_BRIDGE',
    'PARENT_OXIDE_JANAF_BRIDGES',
    'ParentOxideBridgeResult',
    'ParentOxideCofactor',
    'ParentOxideJanafBridge',
    'canonical_melt_oxide_activity_name',
    'canonical_oxide_activity_map',
    'melts_endmember_to_parent_oxide_activity',
    'parent_oxide_endmember_bridge_admits',
    'parent_oxide_janaf_endmember_bridge',
)
