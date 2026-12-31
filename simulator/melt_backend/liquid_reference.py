"""OpenIMCC liquid standards relative to JANAF, in J/mol of parent oxide."""

from dataclasses import replace
from decimal import Decimal
from functools import lru_cache

from simulator.physical_constants import GAS_CONSTANT_DECIMAL


def melt_profile(version, digest):
    """Match the producing melt, retaining the default gas table for variants."""
    from openimcc.profiles import load_profile
    from simulator.melt_backend.openimcc_bridge import _PACK_RESOURCE_NAMES, _load_pack

    profile = None
    for name in _PACK_RESOURCE_NAMES:
        pack = _load_pack(name)
        if version == pack.version and digest == pack.binding_digest:
            if name != "default":
                # Alternate melts still use the battery's default gas table.
                profile = replace(load_profile("openimcc"), melt_pack=pack)
            return profile
    raise LookupError("openimcc_activity_standard_not_declared")


def liquid_offset(parent, temperature_K, profile, standard, declared):
    from openimcc.gas import ImccGasTemperatureOutsideDomainError
    from openimcc.liquid_reference import (
        feo_liquid_standard, parent_liquid_standard_offset,
    )
    from openimcc.profiles import load_profile

    if parent == "FeO" and declared != feo_liquid_standard().standard_id:
        profile = load_profile("published")
        standard = feo_liquid_standard(profile)
        if declared != standard.standard_id:
            raise LookupError("openimcc_liquid_standard_offset_unavailable")
    explanation = ""
    try:
        offset = parent_liquid_standard_offset(parent, float(temperature_K), profile)
    except ImccGasTemperatureOutsideDomainError as exc:
        if not standard.certified_T_K:
            raise
        low, high = standard.certified_T_K
        edge, step = (low, 1.0) if temperature_K < low else (high, -1.0)
        # One kelvin into the certified window gives the local slope
        # in J/(mol K). Extend that tangent only on a typed domain gap.
        anchor = parent_liquid_standard_offset(parent, edge, profile)
        inner = parent_liquid_standard_offset(parent, edge + step, profile)
        slope = (inner.value_J_per_mol - anchor.value_J_per_mol) / step
        offset = replace(
            anchor,
            value_J_per_mol=anchor.value_J_per_mol + slope * (float(temperature_K) - edge),
            authority="extrapolated",
        )
        explanation = f" (linear extension from {edge:g} K: {exc})"
    return standard, offset, explanation


def single_cation_offset(parent: str, offset: Decimal) -> Decimal:
    from simulator.chemistry.melt_activity import MELT_OXIDE_CATIONS_PER_FORMULA

    # NaO0.5 has half a Na2O formula unit, so log(a) and log(gamma) shift by half.
    return offset / Decimal(str(MELT_OXIDE_CATIONS_PER_FORMULA[parent]))


def _canonical_log10_activity(
    log10_engine_activity: Decimal,
    temperature_K: Decimal,
    offset_j_mol: Decimal,
) -> Decimal:
    """Convert activity or gamma on the scored formula unit to its JANAF basis."""

    if offset_j_mol == 0:
        return log10_engine_activity
    # Premise: μ = μ° + RT ln a for the same chemical potential. With
    # offset = G°(liquid | engine) - G°(liquid | JANAF), equating the two
    # μ values gives ln(a_canon) = ln(a_engine) + offset/(RT), then dividing
    # by ln(10) gives log10(a_canon) = log10(a_engine) + offset/(RT ln 10).
    # Unit check: J/mol divided by (J/(mol K) × K × ln 10) is dimensionless;
    # the ln-to-log10 conversion is the explicit ln(10) divisor. Sanity:
    # FeO +9438.6 J/mol at 1673.15 K gives +0.295 dex.
    denominator = (
        GAS_CONSTANT_DECIMAL
        * temperature_K
        * Decimal(10).ln()
    )
    return log10_engine_activity + offset_j_mol / denominator



@lru_cache(maxsize=256)
def _solved_vapour_factor(parent: str, temperature_K: float, version: str, digest: str):
    """Exact inputs only. Every pO2 trial at one temperature asks for the same offset."""
    from openimcc.liquid_reference import NoJANAFLiquidReference, parent_liquid_standard

    profile = melt_profile(version, digest)
    standard = parent_liquid_standard(parent, profile)
    _, offset, _ = liquid_offset(
        parent, temperature_K, profile, standard, standard.standard_id
    )
    if isinstance(offset, NoJANAFLiquidReference):
        raise ValueError(f"no JANAF liquid for {standard.standard_id}")
    # a_JANAF/a_pack = exp((G_pack - G_JANAF)/RT), dimensionless.
    # At 2200 K FeO(l) +3.7 kJ/mol gives about 1.22 times the activity.
    shift = single_cation_offset(parent, Decimal(str(offset.value_J_per_mol)))
    dex = _canonical_log10_activity(Decimal(0), Decimal(str(temperature_K)), shift)
    notice = None
    if offset.authority == "extrapolated" and shift:
        notice = (
            "openimcc_liquid_standard_offset_extrapolated",
            f"{parent} offset {standard.standard_id} to {offset.janaf_table_id} at "
            f"{temperature_K:g} K is outside its certified range "
            f"{standard.certified_T_K} K",
        )
    return 10.0 ** float(dex), offset.janaf_table_id, notice


def vapour_factor(parent: str, temperature_K: float, version: str, digest: str):
    """Return a single-cation multiplier, target table and any (code, reason) notice."""
    import openimcc

    try:
        return _solved_vapour_factor(parent, temperature_K, version, digest)
    except (LookupError, openimcc.ImccRefusal, OSError, RuntimeError, ValueError) as exc:
        return 1.0, "pack_native", (
            "openimcc_liquid_standard_offset_unavailable",
            f"{parent} kept on pack_native liquid standard: {type(exc).__name__}: {exc}",
        )
