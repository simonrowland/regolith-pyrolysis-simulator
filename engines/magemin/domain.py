"""MAGEMin composition-domain gate.

MAGEMin and alphaMELTS share the 14-oxide MELTS basis (see
``docs-private/chemistry-engine-binding-spec-2026-05-14.md`` §4). Anything
non-silicate (native Fe, halides, sulfides, elemental S, etc.) must be
rejected before the chemistry call — these species violate MAGEMin's
solid-solution model and produce silent garbage on output.

This module exposes a single class, :class:`MAGEMinDomainGate`, that
returns ``(valid, warnings)`` and never raises. The caller (the kernel
planner post-carve-out; the today-hook adapter pre-carve-out) is
responsible for routing rejected compositions elsewhere (e.g. builtin
Stage 0 cleanup).
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Mapping, Tuple

from engines.domain_reason import OutOfDomainReason, reason_value


def __getattr__(name: str) -> object:
    """Keep the legacy scalar helper available without a package import cycle."""
    if name == 'is_finite':
        from simulator.scalar_boundary import is_finite

        return is_finite
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')

# Native melt activities exposed by the ig database. These are standard
# states, not liquid-endmember activities: periclase for MgO and quartz for
# SiO2 at the scorer's low-pressure default. Other formulas have no native
# activity/reference pair in this adapter.
MAGEMIN_NATIVE_MELT_ACTIVITIES = {
    'MgO': ('aMgO', 'periclase'),
    'SiO2': ('aSiO2', 'quartz'),
}

# Canonical MELTS 14-oxide basis, sourced from
# ``simulator.state.OXIDE_SPECIES`` (the single source of truth; also the
# basis declared in
# ``engines/magemin/provider.py::MAGEMinShadowProvider.capability_profile``).
_TOTAL_IRON_OXIDE_ALIASES: Dict[str, str] = {
    'feo_total': 'FeO_total',
    'feot': 'FeO_total',
    'feototal': 'FeO_total',
    'feo_tot': 'FeO_total',
}

# Species that disqualify the composition outright (regardless of amount).
# These appear in regolith feedstocks but break MAGEMin's solid-solution
# assumptions. Include common spellings.
_FORBIDDEN_SPECIES: Tuple[str, ...] = (
    # Native metals
    'Fe', 'Ni', 'Co', 'Cu', 'Cr', 'Mn', 'Si', 'Al', 'Mg', 'Ca',
    'Na', 'K', 'Ti',
    # Halides
    'Cl', 'F', 'Br', 'I',
    'NaCl', 'KCl', 'CaCl2', 'MgCl2', 'FeCl2', 'FeCl3', 'AlCl3',
    'NaF', 'KF', 'CaF2', 'MgF2',
    # Sulfides / elemental sulfur
    'S', 'S2', 'FeS', 'FeS2', 'NiS', 'Ni3S2', 'Cu2S', 'CuS',
    'CaS', 'MgS', 'Na2S', 'K2S',
    # Elemental carbon residues
    'C', 'graphite',
    # Perchlorates / chlorates (Mars regolith)
    'NaClO4', 'KClO4', 'Mg(ClO4)2', 'Ca(ClO4)2',
    # Carbonates / nitrates (Stage 0 territory, not melt)
    'CaCO3', 'MgCO3', 'Na2CO3', 'K2CO3', 'FeCO3',
    'NaNO3', 'KNO3', 'Ca(NO3)2',
)
_FORBIDDEN_SET = frozenset(_FORBIDDEN_SPECIES)

# Tolerance constants. Keep aligned with the AlphaMELTS DomainGate. The MELTS
# binding spec uses a strict silicate-network admission criterion: major oxide
# sum must be >95.0 wt%, so an exact 95.0 wt% boundary is rejected.
_SIO2_MIN_WT_PCT = 30.0
_SIO2_MAX_WT_PCT = 80.0
_MAJOR_OXIDE_MIN_TOTAL_WT_PCT = 95.0


def silica_in_calibration_band(sio2_wt_pct: float) -> bool:
    """Return whether SiO2 lies within the inclusive MAGEMin band."""
    from simulator.scalar_boundary import is_finite

    if isinstance(sio2_wt_pct, bool) or not is_finite(sio2_wt_pct):
        return False
    sio2 = float(sio2_wt_pct)
    return _SIO2_MIN_WT_PCT <= sio2 <= _SIO2_MAX_WT_PCT


class MAGEMinDomainGate:
    """Validate a melt composition against MAGEMin's 14-oxide MELTS basis.

    The gate does **not** raise. It returns ``(valid, warnings)`` so the
    caller can decide whether to route the composition to a different
    engine, run Stage 0 cleanup first, or fail loudly through the
    planner. Returning warnings rather than raising matches the
    binding-spec requirement that engine failures route through the
    planner instead of bypassing intent authority.
    """

    @staticmethod
    def validate(
        composition_wt_pct: Mapping[str, float],
    ) -> Tuple[bool, List[str]]:
        """Validate ``composition_wt_pct`` against MAGEMin's input contract.

        Parameters
        ----------
        composition_wt_pct:
            Mapping from species name to wt%. Expected to be the cleaned
            silicate-oxide composition from ``MeltState``. H2O is also
            accepted as MAGEMin's auxiliary bulk component; its mass still
            counts against the major-oxide threshold. Other non-oxide
            species are treated as a domain violation (Stage 0 cleanup must
            run first).

        Returns
        -------
        ``(valid, warnings)`` — ``valid`` is ``True`` iff the composition
        passes every check; ``warnings`` is the list of human-readable
        reasons and calibration notices.

        Checks
        ------
        1. Composition mapping is non-empty.
        2. No forbidden species (native metals, halides, sulfides,
           perchlorates, carbonates, nitrates, elemental S).
        3. Positive SiO2; calibration notice outside [30, 80] wt%.
        4. Sum of major oxides > 95 wt% (i.e. trace species must not
           dominate).
        5. All species except auxiliary H2O are in the 14-oxide MELTS basis.
        """
        valid, warnings, _reason = MAGEMinDomainGate.validate_with_reason(
            composition_wt_pct
        )
        return valid, warnings

    @staticmethod
    def validate_with_reason(
        composition_wt_pct: Mapping[str, float],
    ) -> Tuple[bool, List[str], str | None]:
        """Validate and return the structured out-of-domain reason code."""
        from simulator.scalar_boundary import is_finite
        from simulator.state import OXIDE_SPECIES

        oxide_basis = tuple(OXIDE_SPECIES)
        oxide_species = frozenset(oxide_basis)
        warnings: List[str] = []
        reason: OutOfDomainReason | None = None

        if not composition_wt_pct:
            warnings.append(
                'MAGEMinDomainGate: empty composition; cannot equilibrate.'
            )
            return False, warnings, OutOfDomainReason.MAJOR_SUM.value

        normalized: Dict[str, float] = {}
        for species, value in composition_wt_pct.items():
            if not is_finite(value):
                continue
            normalized_name = _canonical_domain_species(
                species,
                oxide_species,
            )
            # H2O is a positional bulk component in MAGEMin's ig database.
            # Keep its effect in the oxide wt% total (the input is already
            # normalized), but do not treat it as an unknown melt species.
            if normalized_name == 'H2O':
                continue
            normalized[normalized_name] = (
                normalized.get(normalized_name, 0.0) + float(value)
            )
        if not normalized:
            warnings.append(
                'MAGEMinDomainGate: no finite-valued species in composition.'
            )
            return False, warnings, OutOfDomainReason.MAJOR_SUM.value

        # Check 2: forbidden non-oxide species.
        forbidden_present = sorted(
            species
            for species, amount in normalized.items()
            if amount > 0.0 and species in _FORBIDDEN_SET
        )
        if forbidden_present:
            reason = OutOfDomainReason.FORBIDDEN_SPECIES
            warnings.append(
                'MAGEMinDomainGate: non-oxide species present '
                f'(must route through Stage 0 first): {forbidden_present}'
            )

        # Check 5: every species recognised.
        unknown = sorted(
            species
            for species, amount in normalized.items()
            if amount > 0.0
            and species not in oxide_species
            and species not in _FORBIDDEN_SET
            and species != 'FeO_total'
        )
        if unknown:
            reason = reason or OutOfDomainReason.FORBIDDEN_SPECIES
            warnings.append(
                'MAGEMinDomainGate: unrecognised species outside MELTS '
                f'14-oxide basis: {unknown}'
            )

        # Check 3: SiO2 in [30, 80] wt%.
        sio2 = normalized.get('SiO2', 0.0)
        if not silica_in_calibration_band(sio2):
            silica_bounds = (_SIO2_MIN_WT_PCT, _SIO2_MAX_WT_PCT)
            calibration_band = f'[{silica_bounds[0]}, {silica_bounds[1]}]'
            certified_band = f'[{silica_bounds[0]:g}, {silica_bounds[1]:g}]'
            if sio2 <= 0.0:
                reason = reason or OutOfDomainReason.SILICATE_WINDOW
            silica_warning = (
                f'MAGEMinDomainGate: SiO2 = {sio2:.2f} wt% outside MELTS '
                f'calibration range {calibration_band} wt%; '
                'reason=silicate_window;'
            )
            if sio2 <= 0.0:
                silica_warning += ' positive SiO2 is required.'
            else:
                silica_warning += (
                    ' authority=extrapolated; '
                    f'certified_band=SiO2 {certified_band} wt%.'
                )
            warnings.append(silica_warning)

        # Check 4: major oxides total > 95 wt%.
        major_total = sum(
            normalized.get(species, 0.0)
            for species in oxide_basis
        )
        if major_total <= _MAJOR_OXIDE_MIN_TOTAL_WT_PCT:
            reason = reason or OutOfDomainReason.MAJOR_SUM
            warnings.append(
                f'MAGEMinDomainGate: major-oxide total = {major_total:.2f} '
                f'wt% <= {_MAJOR_OXIDE_MIN_TOTAL_WT_PCT} wt%; '
                'composition is dominated by non-oxide species.'
            )

        return reason is None, warnings, reason_value(reason)

    @staticmethod
    def silica_extrapolation_diagnostic(
        composition_wt_pct: Mapping[str, float],
    ) -> Dict[str, object] | None:
        """Return structured authority for positive SiO2 outside its band."""
        from simulator.scalar_boundary import is_finite

        raw_sio2 = composition_wt_pct.get('SiO2', 0.0)
        if not is_finite(raw_sio2):
            return None
        sio2 = float(raw_sio2)
        if sio2 <= 0.0 or silica_in_calibration_band(sio2):
            return None
        return {
            'authority': 'extrapolated',
            'certified_band': {
                'sio2_wt_pct': [_SIO2_MIN_WT_PCT, _SIO2_MAX_WT_PCT],
            },
        }

    @staticmethod
    def oxide_basis() -> Tuple[str, ...]:
        """Return the canonical MELTS 14-oxide basis."""
        from simulator.state import OXIDE_SPECIES

        return tuple(OXIDE_SPECIES)

    @staticmethod
    def forbidden_species() -> Iterable[str]:
        """Return the species that disqualify a composition from MAGEMin."""
        return _FORBIDDEN_SPECIES


def _validate_magemin_projection_with_reason(
    composition_wt_pct: Mapping[str, float],
    *,
    dropped_mass_kg_by_species: Mapping[str, float] | None = None,
) -> Tuple[bool, List[str], str | None]:
    """Validate an oxide projection, including species dropped by its resolver."""
    from simulator.scalar_boundary import is_finite

    dropped = sorted(
        str(species)
        for species, mass_kg in (dropped_mass_kg_by_species or {}).items()
        if is_finite(mass_kg) and float(mass_kg) > 0.0
    )
    if dropped:
        return (
            False,
            [
                'MAGEMinDomainGate: non-oxide species present '
                '(must route through Stage 0 first): '
                f'{dropped}'
            ],
            OutOfDomainReason.FORBIDDEN_SPECIES.value,
        )
    return MAGEMinDomainGate.validate_with_reason(composition_wt_pct)


def _canonical_domain_species(
    name: object,
    oxide_species: frozenset[str],
) -> str:
    key = str(name).strip()
    if key in oxide_species:
        return key
    alias_key = key[:-4] if key.endswith('_Liq') else key
    return _TOTAL_IRON_OXIDE_ALIASES.get(alias_key.lower(), key)
