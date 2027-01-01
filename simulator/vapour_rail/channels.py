"""Channel owner resolution, pathway composition and coverage gaps."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import math
import re

from openvapour import channels as _channels
from openvapour.channels import (
    CHANNEL_O2,
    CHANNEL_H2,
    CHANNEL_F2,
    CHANNEL_Cl2,
    CHANNEL_Br2,
    CHANNEL_I2,
    CHANNEL_S2,
    CHANNEL_N2,
    REACTION_PLANE_MELT_INTERFACE,
    REACTION_PLANE_TRANSPORT_HEADSPACE,
    REACTION_PLANES,
    LEGACY_FO2_PLANE,
    GAS_STANDARD_STATE_O2,
    GAS_STANDARD_STATE_H2,
    GAS_STANDARD_STATE_F2,
    GAS_STANDARD_STATE_Cl2,
    GAS_STANDARD_STATE_Br2,
    GAS_STANDARD_STATE_I2,
    GAS_STANDARD_STATE_S2,
    GAS_STANDARD_STATE_N2,
    ChannelRegistryEntry,
    CHANNEL_REGISTRY,
    FORMULA_TO_CHANNEL_ID,
    ReactionTermRole,
    CompiledReactionTerm,
    derived_exponent,
    compile_o2_channel_term,
    compile_channel_term_from_binding,
    ChannelVerdictKind,
    SOURCE_KIND_LEGACY_SCALAR_ADAPTER,
    SOURCE_KIND_RUNTIME_OWNER,
    SOURCE_KIND_REFUSED,
    RESOLVER_OWNER_PHASE1,
    ChannelConstructionError,
    ChannelEvaluationError,
    _GRANT_MINT_TOKEN,
    _MINTED_OWNER_GRANTS,
    _OwnerGrant,
    _mint_grant,
    _grant_for_registered_owner,
    _grant_for_resolver_refusal,
    GasChannelPotential,
    ReactionThermoInputs,
    is_dioxygen_formula,
)
from simulator.physical_constants import (
    GAS_CONSTANT,
    MELT_DISSOCIATION_PO2_MAX_BAR,
    MELT_DISSOCIATION_PO2_MIN_BAR,
)
from simulator.scalar_boundary import is_declared_real_scalar

logger = logging.getLogger(__name__)

# Stable refusal / disposition codes (design §9)
REFUSAL_MISSING_CHANNEL_INPUT = "refused_missing_channel_input"
REFUSAL_MISSING_EQUIPMENT_OWNER = "refused_missing_equipment_owner"
REFUSAL_INVENTORY_CANNOT_SUPPLY = "refused_inventory_cannot_supply_channel"
REFUSAL_STATE_FINGERPRINT_MISMATCH = "refused_state_fingerprint_mismatch"
REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING = "refused_halide_reservoir_owner_missing"
REFUSAL_SULFUR_RESERVOIR_OWNER_MISSING = "refused_sulfur_reservoir_owner_missing"
REFUSAL_UNBOUND_REACTION_PARTICIPANT = "refused_unbound_reaction_participant"
REFUSAL_CARBON_SIDE_OWNER_MISSING = "refused_carbon_side_owner_missing"
REFUSAL_CHANNEL_RUNTIME_OWNER_MISSING = "refused_channel_runtime_owner_missing"
REFUSAL_CHANNEL_PLANE_UNSUPPORTED = "refused_channel_plane_unsupported"


# ---------------------------------------------------------------------------
# O2 legacy adapter (design §7.2) — bit-identity carrier
# ---------------------------------------------------------------------------


def validate_physical_pO2_bar(pO2_bar: float) -> float:
    """Admit the actual finite-positive oxygen scalar for O2 evaluation."""

    if not is_declared_real_scalar(pO2_bar, allow_numeric_str=True):
        raise TypeError("pO2_bar must be numeric")
    oxygen = float(pO2_bar)
    if not math.isfinite(oxygen) or oxygen <= 0.0:
        raise ValueError(f"pO2_bar must be finite and positive; got {pO2_bar!r}")
    notice = _pO2_evaluation_notice(oxygen)
    if notice is not None:
        from simulator.engine_local_config import warn_once_with_summary

        warn_once_with_summary(
            'simulator.vapour_rail.channels.validate_physical_pO2_bar:'
            f'{notice["reason"]}',
            f'Physical pO2 evaluation notice: {notice}; physical pO2 is '
            'outside the MELT dissociation evaluator band; extrapolating '
            'without clamping.',
            stacklevel=2,
        )
    return oxygen


def _pO2_evaluation_notice(oxygen: float) -> dict[str, Any] | None:
    # The stated evaluator band limits evidence, not the supplied oxygen.
    # Mass action uses p/p_ref (bar/bar): a decade in p changes log10(P)
    # by the reaction exponent. Projecting to either edge would erase that
    # dependence outside the band; at either edge this remains continuous.
    if not MELT_DISSOCIATION_PO2_MIN_BAR <= oxygen <= MELT_DISSOCIATION_PO2_MAX_BAR:
        return {
            "reason": "pO2_outside_evaluator_band",
            "authority_level": "extrapolated",
            "certified_band": {
                "pO2_bar": (
                    MELT_DISSOCIATION_PO2_MIN_BAR,
                    MELT_DISSOCIATION_PO2_MAX_BAR,
                )
            },
            "pO2_bar_used": oxygen,
            "was_clamped": False,
        }
    return None


def _log_oxygen_ratio(
    oxygen: float, reference: float, *, base10: bool = False,
) -> float:
    """Log of a positive bar/bar ratio without losing finite oxygen to division."""

    logarithm = math.log10 if base10 else math.log
    ratio = oxygen / reference
    # Keep existing IEEE results whenever the ratio is representable. Otherwise
    # log(p/p_ref) = log(p)-log(p_ref); both logs remain finite for positive
    # finite inputs even if their dimensionless quotient under/overflows.
    return (
        logarithm(ratio) if 0.0 < ratio < math.inf
        else logarithm(oxygen) - logarithm(reference)
    )


def o2_potential_from_pO2_bar(
    *,
    pO2_bar: float,
    temperature_K: float,
    reaction_plane: str,
    pO2_reference_bar: float = 1.0,
    state_fingerprint: str | None = None,
    authority: bool = False,
) -> GasChannelPotential:
    """Wrap a legacy scalar pO2 into the typed O2 channel (1-bar standard state).

    The channel stores ``reduced_potential_ln = ln(p / 1 bar)`` against
    the design's 1-bar ideal-gas standard state.  The legacy
    ``pO2_reference_bar`` is retained on the potential so the evaluator can
    apply the bit-identical ratio form

        e · log10(p / p_ref)

    which is algebraically identical to the rebased composition

        e · log10(p / 1) − e · log10(p_ref / 1)

    (design §7.2). Within the stated evaluator band, the ratio form preserves
    IEEE identity with the pre-t-571 evaluator for every catalog row.
    """

    if reaction_plane not in REACTION_PLANES:
        raise ValueError(f"unknown reaction plane {reaction_plane!r}")
    if not is_declared_real_scalar(
        temperature_K,
        allow_numeric_str=True,
    ):
        raise TypeError("temperature_K must be numeric")
    temperature_K = float(temperature_K)
    if not math.isfinite(temperature_K) or temperature_K <= 0.0:
        raise ValueError(
            f"temperature_K must be finite and positive; got {temperature_K!r}"
        )
    if not is_declared_real_scalar(
        pO2_reference_bar,
        allow_numeric_str=True,
    ):
        raise TypeError("pO2_reference_bar must be numeric")
    p_ref = float(pO2_reference_bar)
    if not math.isfinite(p_ref) or p_ref <= 0.0:
        raise ValueError(
            f"pO2_reference_bar must be finite and positive; got {pO2_reference_bar!r}"
        )
    # Owner gate: this factory is the registered Phase-1 runtime owner for
    # the O2 channel.  The grant is minted against the registry entry, so
    # removing the owner from CHANNEL_REGISTRY closes this adapter too.
    grant = _grant_for_registered_owner(
        _channels.CHANNEL_REGISTRY[CHANNEL_O2],
        owner_id="legacy_pO2_adapter",
        source_kind=SOURCE_KIND_LEGACY_SCALAR_ADAPTER,
    )
    oxygen = validate_physical_pO2_bar(pO2_bar)
    # 1-bar ideal-gas standard state: (μ-μ0)/(R T) = ln(f / 1 bar).
    reduced = math.log(oxygen / 1.0)
    delta_mu = GAS_CONSTANT * temperature_K * reduced
    receipt: dict[str, Any] = {
        "kind": "legacy_pO2_bar",
        "pO2_bar_input": float(pO2_bar),
        # Historical receipt key retained; the value is now the actual input.
        "pO2_bar_clamped": oxygen,
        "pO2_reference_bar": p_ref,
        "standard_state_bar": 1.0,
    }
    notice = _pO2_evaluation_notice(oxygen)
    if notice is not None:
        from simulator.vapour_rail.instrumentation import merge_public_notice

        merge_public_notice(receipt, "extrapolation_notice", notice)
    return GasChannelPotential(
        channel_id=CHANNEL_O2,
        gas_formula="O2",
        gas_standard_state_id=GAS_STANDARD_STATE_O2,
        reaction_plane=reaction_plane,
        temperature_K=temperature_K,
        verdict=ChannelVerdictKind.POINT,
        reduced_potential_ln=reduced,
        delta_mu_J_per_mol=delta_mu,
        authority=authority,
        state_fingerprint=state_fingerprint,
        source_kind=SOURCE_KIND_LEGACY_SCALAR_ADAPTER,
        observation_or_setpoint_receipt=MappingProxyType(receipt),
        attempts=("legacy_scalar_adapter",),
        legacy_pO2_bar=oxygen,
        legacy_pO2_reference_bar=p_ref,
        _owner_grant=grant,
    )


def channel_log10_contribution(
    term: CompiledReactionTerm,
    potential: GasChannelPotential,
    *,
    legacy_pO2_reference_bar: float | None = None,
) -> float:
    """Convert one channel potential into a log10 pressure contribution.

    O2 + legacy adapter uses the bit-identical ratio form
    ``e · log10(p / p_ref)``.  All other finite-center potentials use the
    general natural-log form ``e · reduced_potential_ln / ln(10)``.

    Identity check in this function: ``potential.channel_id == term.input_id``.
    This function does not compare ``term.required_plane`` with
    ``potential.reaction_plane`` and does not read ``state_fingerprint``.
    A finite-center potential for the matching ``channel_id`` produces a
    numeric contribution even when those other identity fields disagree.
    """

    if term.role is not ReactionTermRole.EXCHANGE_CHANNEL:
        raise ChannelEvaluationError(
            "channel_log10_contribution requires an exchange term"
        )
    if potential.verdict is ChannelVerdictKind.REFUSAL:
        raise ChannelEvaluationError(
            f"refused channel {potential.channel_id}: {potential.refusal_code}"
        )
    if potential.verdict is ChannelVerdictKind.PROVEN_ZERO:
        raise ChannelEvaluationError(
            "proven-zero channel must be reduced pre-arithmetic by the composer"
        )
    if potential.verdict is ChannelVerdictKind.EXTENDED_BOUND:
        raise ChannelEvaluationError(
            "extended-bound channels require symbolic bound propagation"
        )
    if potential.channel_id != term.input_id:
        raise ChannelEvaluationError(
            f"potential channel {potential.channel_id} does not match term "
            f"{term.input_id}"
        )

    # Bit-identity path for O2 (design §7.2).
    if (
        term.input_id == CHANNEL_O2
        and potential.source_kind == SOURCE_KIND_LEGACY_SCALAR_ADAPTER
        and potential.legacy_pO2_bar is not None
    ):
        p_ref = (
            potential.legacy_pO2_reference_bar
            if potential.legacy_pO2_reference_bar is not None
            else legacy_pO2_reference_bar
        )
        if p_ref is None:
            p_ref = 1.0
        # Exact pre-t-571 expression.
        return float(term.derived_exponent) * _log_oxygen_ratio(
            float(potential.legacy_pO2_bar), float(p_ref), base10=True
        )

    if potential.reduced_potential_ln is None:
        raise ChannelEvaluationError(
            f"channel {potential.channel_id} has no reduced_potential_ln"
        )
    return (
        float(term.derived_exponent)
        * float(potential.reduced_potential_ln)
        / math.log(10.0)
    )


def channel_linear_mass_action_factor(
    term: CompiledReactionTerm,
    potential: GasChannelPotential,
) -> float:
    """Linear-space mass-action factor ``(f / f_ref) ** e``.

    Migration aid for the legacy linear-space composers in
    ``engines/builtin/vapor_pressure.py`` (design §12 Phase 1): those rails
    multiply pressure in linear space instead of summing log10 terms, so the
    log-space :func:`channel_log10_contribution` form cannot preserve IEEE
    identity there.  This helper applies the *same* channel potential through
    the exact pre-t-571 linear expression:

        factor = (legacy_pO2_bar / legacy_pO2_reference_bar) ** e

    Derivation: premise — the legacy rail computes
    ``P_eq = P_ref · a^ea · (p / p_ref)^e``. ``legacy_pO2_bar`` on the
    potential is the validated input, and ``term.derived_exponent = -(-e)/1
    = e`` bit-for-bit. Units: bar/bar is dimensionless. Within the stated
    evaluator band this is identical to the pre-migration expression; beyond
    it the actual oxygen is used and the potential carries a domain notice.

    Fail-closed: only the O2 channel carried by the legacy scalar adapter is
    linear-composable; every other channel / source kind must use the
    log-space composer (or refuse).
    """

    if term.role is not ReactionTermRole.EXCHANGE_CHANNEL:
        raise ChannelEvaluationError(
            "channel_linear_mass_action_factor requires an exchange term"
        )
    if potential.channel_id != term.input_id:
        raise ChannelEvaluationError(
            f"potential channel {potential.channel_id} does not match term "
            f"{term.input_id}"
        )
    if potential.verdict is not ChannelVerdictKind.POINT:
        raise ChannelEvaluationError(
            f"linear mass action requires a Point verdict; got "
            f"{potential.verdict.value} for {potential.channel_id} "
            f"({potential.refusal_code or 'no numeric potential'})"
        )
    if (
        term.input_id != CHANNEL_O2
        or potential.source_kind != SOURCE_KIND_LEGACY_SCALAR_ADAPTER
        or potential.legacy_pO2_bar is None
        or potential.legacy_pO2_reference_bar is None
    ):
        raise ChannelEvaluationError(
            "linear mass action is defined only for the O2 legacy scalar "
            f"adapter; got channel={term.input_id} "
            f"source_kind={potential.source_kind}"
        )
    # Exact pre-t-571 linear expression (bit-identity bar).
    oxygen = float(potential.legacy_pO2_bar)
    reference = float(potential.legacy_pO2_reference_bar)
    ratio = oxygen / reference
    exponent = float(term.derived_exponent)
    if 0.0 < ratio < math.inf:
        return ratio ** exponent
    return math.exp(exponent * _log_oxygen_ratio(oxygen, reference))


# ---------------------------------------------------------------------------
# Channel resolver (Phase 1: O2 only; others typed-refuse)
# ---------------------------------------------------------------------------


def resolve_channel_potential(
    channel_id: str,
    *,
    temperature_K: float | None = None,
    reaction_plane: str = REACTION_PLANE_MELT_INTERFACE,
    pO2_bar: float | None = None,
    pO2_reference_bar: float = 1.0,
    state_fingerprint: str | None = None,
    authority: bool = False,
) -> GasChannelPotential:
    """Resolve one channel potential, or return a typed owner-specific refusal.

    Phase 1 runtime owner: O2 only (via legacy pO2 adapter).  Halogen and
    sulfur channels refuse with the melt-side owner code even if a measured
    pX2 were hypothetically available — adoption is coupled to t-568 melt
    ownership by design (see :class:`ChannelRegistryEntry.missing_melt_owner_code`).

    ``channel_id`` not in ``CHANNEL_REGISTRY`` raises ``ValueError`` from
    this function (it is not converted to :class:`ChannelCompositionRefusal`
    here).  A ``reaction_plane`` outside the registry entry's
    ``required_planes`` returns ``REFUSAL_CHANNEL_PLANE_UNSUPPORTED``.
    O2's entry admits both members of ``REACTION_PLANES``; this function
    does not rewrite an unknown plane string to ``transport_headspace``.
    """

    entry = _channels.CHANNEL_REGISTRY.get(channel_id)
    if entry is None:
        raise ValueError(f"unknown channel_id {channel_id!r}")

    if reaction_plane not in entry.required_planes:
        # Each registry entry lists admitted planes in required_planes.
        # O2 admits both REACTION_PLANES; Phase-1 halogen / H / S / N
        # entries admit melt_interface only.
        return _refusal_potential(
            entry,
            reaction_plane=reaction_plane,
            temperature_K=temperature_K,
            refusal_code=REFUSAL_CHANNEL_PLANE_UNSUPPORTED,
            detail=(
                f"channel {channel_id} does not admit reaction plane "
                f"{reaction_plane!r}; required one of "
                f"{sorted(entry.required_planes)}"
            ),
            state_fingerprint=state_fingerprint,
        )

    if channel_id == CHANNEL_O2:
        if pO2_bar is None:
            return _refusal_potential(
                entry,
                reaction_plane=reaction_plane,
                temperature_K=temperature_K,
                refusal_code=REFUSAL_MISSING_CHANNEL_INPUT,
                detail="O2 channel requires explicit pO2_bar input",
                state_fingerprint=state_fingerprint,
            )
        if temperature_K is None:
            return _refusal_potential(
                entry,
                reaction_plane=reaction_plane,
                temperature_K=None,
                refusal_code=REFUSAL_MISSING_CHANNEL_INPUT,
                detail="O2 channel requires temperature_K",
                state_fingerprint=state_fingerprint,
            )
        return o2_potential_from_pO2_bar(
            pO2_bar=pO2_bar,
            temperature_K=temperature_K,
            reaction_plane=reaction_plane,
            pO2_reference_bar=pO2_reference_bar,
            state_fingerprint=state_fingerprint,
            authority=authority,
        )

    # Non-O2: no runtime owner in Phase 1.
    if entry.missing_melt_owner_code == "halide_reservoir_owner_missing":
        return _refusal_potential(
            entry,
            reaction_plane=reaction_plane,
            temperature_K=temperature_K,
            refusal_code=REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING,
            detail=(
                f"channel {channel_id} has no runtime potential owner; "
                f"melt-side owner missing: halide_reservoir_owner_missing "
                f"(t-568 Rev 3). Gas-side adoption is coupled to the melt "
                f"halide owner — a measured pX2 alone cannot unlock carriers."
            ),
            state_fingerprint=state_fingerprint,
            missing_melt_owner="halide_reservoir_owner_missing",
        )
    if entry.missing_melt_owner_code == "sulfur_reservoir_owner_missing":
        return _refusal_potential(
            entry,
            reaction_plane=reaction_plane,
            temperature_K=temperature_K,
            refusal_code=REFUSAL_SULFUR_RESERVOIR_OWNER_MISSING,
            detail=(
                f"channel {channel_id} has no runtime potential owner; "
                f"melt-side owner missing: sulfur_reservoir_owner_missing "
                f"(t-568). Gas-side adoption is coupled to the melt sulfur "
                f"owner."
            ),
            state_fingerprint=state_fingerprint,
            missing_melt_owner="sulfur_reservoir_owner_missing",
        )
    # H2 / N2: equipment / chemistry path missing.  H2 additionally carries
    # the t-583 melt-side hydrogen-reservoir owner receipt; N2 has no such
    # melt reservoir in Phase 1.
    missing_owner = entry.missing_melt_owner_code
    return _refusal_potential(
        entry,
        reaction_plane=reaction_plane,
        temperature_K=temperature_K,
        refusal_code=REFUSAL_CHANNEL_RUNTIME_OWNER_MISSING,
        detail=(
            f"channel {channel_id} has no runtime potential owner in Phase 1 "
            f"(equipment/chemistry path not landed; sources are a later chunk)"
            + (
                f"; melt-side owner missing: {missing_owner}"
                if missing_owner is not None
                else ""
            )
        ),
        state_fingerprint=state_fingerprint,
        missing_melt_owner=missing_owner,
    )


def _refusal_potential(
    entry: ChannelRegistryEntry,
    *,
    reaction_plane: str,
    temperature_K: float | None,
    refusal_code: str,
    detail: str,
    state_fingerprint: str | None = None,
    missing_melt_owner: str | None = None,
) -> GasChannelPotential:
    chemistry = {}
    if missing_melt_owner is not None:
        chemistry["missing_melt_owner"] = missing_melt_owner
        chemistry["missing_channel"] = entry.channel_id
    return GasChannelPotential(
        channel_id=entry.channel_id,
        gas_formula=entry.gas_formula,
        gas_standard_state_id=entry.gas_standard_state_id,
        reaction_plane=reaction_plane,
        temperature_K=temperature_K,
        verdict=ChannelVerdictKind.REFUSAL,
        refusal_code=refusal_code,
        detail=detail,
        state_fingerprint=state_fingerprint,
        chemistry_receipt=MappingProxyType(chemistry),
        source_kind=SOURCE_KIND_REFUSED,
        attempts=("phase1_resolver",),
        _owner_grant=_grant_for_resolver_refusal(entry),
    )


# ---------------------------------------------------------------------------
# Composer admission (design §9) — typed NEEDS-CHANNEL refusal
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChannelCompositionRefusal:
    """Typed refusal for a NEEDS-CHANNEL carrier composition attempt."""

    carrier: str
    element: str | None
    disposition: str
    missing_channels: tuple[str, ...]
    missing_melt_owners: tuple[str, ...]
    detail: str
    ledger_missing: str | None = None
    pathway: str | None = None

    def as_mapping(self) -> Mapping[str, Any]:
        return MappingProxyType(
            {
                "carrier": self.carrier,
                "element": self.element,
                "disposition": self.disposition,
                "missing_channels": list(self.missing_channels),
                "missing_melt_owners": list(self.missing_melt_owners),
                "detail": self.detail,
                "ledger_missing": self.ledger_missing,
                "pathway": self.pathway,
            }
        )


# Pathway tags used by the coverage gap free-text → typed reason map.
_PATHWAY_CHANNEL_TAGS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "parent_oxide_x_halogen_exchange": frozenset(),  # formula-driven
        "element_condensed_x_halogen_exchange": frozenset(),
        "catalog_base_x_halogen_exchange": frozenset(),
        "base_x_hydrogen_exchange": frozenset({CHANNEL_H2}),
        "halide_condensed_family": frozenset(),
        "related_binary_condensed": frozenset(),
    }
)

# Token hunt, not a Hill-system element parse.  Unlike _H/_S/_N_FORMULA_RE,
# there is no (?<![A-Z]) / (?![a-z]) boundary.  The F alternative therefore
# matches the leading F of Fe, Fr, Fm, Fl (and FeO, FeCl2, ...).  The I
# alternative matches In and Ir the same way.  Cl and Br are two-letter
# tokens and do not prefix a different element symbol.
_HALOGEN_FORMULA_RE = re.compile(
    r"(?P<el>F|Cl|Br|I)(?P<n>\d*)"
)
_H_FORMULA_RE = re.compile(r"(?<![A-Z])H(?P<n>\d*)(?![a-z])")
_S_FORMULA_RE = re.compile(r"(?<![A-Z])S(?P<n>\d*)(?![a-z])")
_N_FORMULA_RE = re.compile(r"(?<![A-Z])N(?P<n>\d*)(?![a-z])")

_HALOGEN_TO_CHANNEL = {
    "F": CHANNEL_F2,
    "Cl": CHANNEL_Cl2,
    "Br": CHANNEL_Br2,
    "I": CHANNEL_I2,
}


def infer_required_channels_from_carrier(
    carrier: str,
    *,
    pathway: str | None = None,
    missing_text: str | None = None,
) -> tuple[str, ...]:
    """Infer non-O2 channel requirements from a carrier formula / pathway prose.

    Used for typed refusal of the 878 NEEDS-CHANNEL cohort.  Not an admission
    authority — balanced catalog reactions remain the only path to COMPOSABLE.
    """

    text = missing_text or ""
    channels: set[str] = set()

    # Domain-aware ledger triage records explicit ligand deficits as
    # ``needs ligand fugacity channel for ['S']`` / ``['N', 'O']``.  Consume
    # that typed evidence before formula heuristics: uppercase adjacency in
    # BS/LiN defeated the earlier boundary regexes and produced an unhelpful
    # empty-channel refusal.  Carbon remains a typed carbon-side refusal below
    # because t-571 intentionally has no carbon gas-channel identity.
    ligand_tokens = set(
        re.findall(r"'([A-Z][a-z]?)'", text)
        if "ligand fugacity channel" in text
        else ()
    )
    for ligand, channel_id in {
        "F": CHANNEL_F2,
        "Cl": CHANNEL_Cl2,
        "Br": CHANNEL_Br2,
        "I": CHANNEL_I2,
        "H": CHANNEL_H2,
        "S": CHANNEL_S2,
        "N": CHANNEL_N2,
    }.items():
        if ligand in ligand_tokens:
            channels.add(channel_id)

    # Explicit tags in ledger free-text (when present).
    for token, channel_id in (
        ("F2", CHANNEL_F2),
        ("Cl2", CHANNEL_Cl2),
        ("Br2", CHANNEL_Br2),
        ("I2", CHANNEL_I2),
        ("H2", CHANNEL_H2),
        ("S2", CHANNEL_S2),
        ("N2", CHANNEL_N2),
    ):
        if re.search(rf"\b{token}\b", text):
            channels.add(channel_id)

    # Pathway-level defaults.
    if pathway == "base_x_hydrogen_exchange":
        channels.add(CHANNEL_H2)
    if pathway and "halogen" in pathway:
        # No pathway-level X2 is added here; the formula scan below is
        # what selects F2/Cl2/Br2/I2, including the F-prefix matches.
        pass
    if pathway == "related_binary_condensed" and "S" in carrier:
        # Sulfur-bearing related binaries.
        if re.search(r"(?<![A-Z])S\d*(?![a-z])", carrier):
            channels.add(CHANNEL_S2)

    # Formula scan: halogen regex as compiled above; H/S/N use
    # element-token boundaries.  This is not a chemically correct
    # element tokenizer for F.
    for match in _HALOGEN_FORMULA_RE.finditer(carrier):
        el = match.group("el")
        channels.add(_HALOGEN_TO_CHANNEL[el])
    if pathway == "base_x_hydrogen_exchange" or "hydrogen" in (pathway or ""):
        if _H_FORMULA_RE.search(carrier):
            channels.add(CHANNEL_H2)
    if _S_FORMULA_RE.search(carrier) and pathway in {
        "related_binary_condensed",
        "catalog_base_x_halogen_exchange",
        None,
    }:
        # Only tag S2 when the pathway prose or formula implies free S2, not
        # every SO2 carrier.  Prefer explicit text tags above.
        if "S2" in text or pathway == "related_binary_condensed":
            channels.add(CHANNEL_S2)
    if "C?" in text or "carbon" in text.lower():
        pass  # carbon-side is not a gas channel

    # Substring fallback when the regex produced nothing.  ``"F" in
    # carrier`` is true for Fe, so this path is not an independent
    # chemical check.
    if not channels and any(ch in carrier for ch in ("F", "Cl", "Br", "I")):
        for match in _HALOGEN_FORMULA_RE.finditer(carrier):
            channels.add(_HALOGEN_TO_CHANNEL[match.group("el")])

    return tuple(sorted(channels))


def attempt_channel_composition(
    *,
    carrier: str,
    element: str | None = None,
    pathway: str | None = None,
    missing_text: str | None = None,
    required_channels: Sequence[str] | None = None,
    temperature_K: float | None = 1800.0,
    reaction_plane: str = REACTION_PLANE_MELT_INTERFACE,
    state_fingerprint: str | None = None,
    pO2_bar: float | None = None,
) -> ChannelCompositionRefusal | Mapping[str, GasChannelPotential]:
    """Attempt to resolve every required channel for a carrier composition.

    For each ID in ``required_channels`` (or inferred from the carrier),
    this function calls :func:`resolve_channel_potential`.  A registered
    but unowned channel returns a :class:`ChannelCompositionRefusal`
    naming the missing channel IDs and the missing melt-side owners.
    BaF is the canonical test case: requires ``gas.F2.ideal_1bar.v1`` and
    refuses with ``refused_halide_reservoir_owner_missing``.

    An ID that is not in ``CHANNEL_REGISTRY`` is not converted to a
    composition refusal here: :func:`resolve_channel_potential` raises
    ``ValueError`` and that exception propagates.  Empty inference and
    carbon-side ledger text still return :class:`ChannelCompositionRefusal`.
    """

    channels = tuple(required_channels) if required_channels is not None else (
        infer_required_channels_from_carrier(
            carrier, pathway=pathway, missing_text=missing_text
        )
    )
    if not channels:
        # Carbon-side or unparseable: still a typed refusal.
        if missing_text and (
            "carbon" in missing_text.lower()
            or "C?" in missing_text
            or bool(
                re.search(
                    r"ligand fugacity channel for \[[^\]]*'C'",
                    missing_text,
                )
            )
        ):
            disposition = REFUSAL_CARBON_SIDE_OWNER_MISSING
        else:
            disposition = REFUSAL_MISSING_CHANNEL_INPUT
        return _empty_channel_composition_refusal(
            carrier=carrier,
            element=element,
            disposition=disposition,
            ledger_missing=missing_text,
            pathway=pathway,
        )

    resolved: dict[str, GasChannelPotential] = {}
    missing_channel_ids: list[str] = []
    missing_melt_owners: list[str] = []
    details: list[str] = []
    for channel_id in channels:
        pot = resolve_channel_potential(
            channel_id,
            temperature_K=temperature_K,
            reaction_plane=reaction_plane,
            pO2_bar=pO2_bar if channel_id == CHANNEL_O2 else None,
            state_fingerprint=state_fingerprint,
        )
        if pot.verdict is ChannelVerdictKind.REFUSAL:
            missing_channel_ids.append(channel_id)
            melt_owner = pot.chemistry_receipt.get("missing_melt_owner")
            if melt_owner:
                missing_melt_owners.append(str(melt_owner))
            details.append(pot.detail or pot.refusal_code or channel_id)
        else:
            resolved[channel_id] = pot

    if missing_channel_ids:
        # Prefer the most specific melt-owner disposition when present.
        if "halide_reservoir_owner_missing" in missing_melt_owners:
            disposition = REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING
        elif "sulfur_reservoir_owner_missing" in missing_melt_owners:
            disposition = REFUSAL_SULFUR_RESERVOIR_OWNER_MISSING
        else:
            disposition = REFUSAL_CHANNEL_RUNTIME_OWNER_MISSING
        return ChannelCompositionRefusal(
            carrier=carrier,
            element=element,
            disposition=disposition,
            missing_channels=tuple(missing_channel_ids),
            missing_melt_owners=tuple(sorted(set(missing_melt_owners))),
            detail="; ".join(details),
            ledger_missing=missing_text,
            pathway=pathway,
        )
    return MappingProxyType(resolved)


def _empty_channel_composition_refusal(
    *,
    carrier: str,
    element: str | None,
    disposition: str,
    ledger_missing: str | None,
    pathway: str | None,
) -> ChannelCompositionRefusal:
    """Build the typed refusal used when no channel is required."""

    if disposition == REFUSAL_CARBON_SIDE_OWNER_MISSING:
        detail = (
            f"carrier {carrier}: carbon-side owner missing "
            "(not a gas channel in t-571)"
        )
    else:
        detail = (
            f"carrier {carrier}: NEEDS-CHANNEL but no channel requirement "
            "could be inferred; balanced reaction still required"
        )
    return ChannelCompositionRefusal(
        carrier=carrier,
        element=element,
        disposition=disposition,
        missing_channels=(),
        missing_melt_owners=(),
        detail=detail,
        ledger_missing=ledger_missing,
        pathway=pathway,
    )


# ---------------------------------------------------------------------------
# Coverage-ledger consumption of typed NEEDS-CHANNEL reasons
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TypedGapReason:
    """Typed coverage verdict projected onto the t-571 channel vocabulary."""

    element: str
    carrier: str
    pathway: str | None
    required_channels: tuple[str, ...]
    missing_melt_owners: tuple[str, ...]
    disposition: str
    raw_missing: str


def parse_needs_channel_entry(entry: Mapping[str, Any]) -> TypedGapReason | None:
    """Read one typed NEEDS-CHANNEL verdict; prose is retained for display."""

    missing = str(entry.get("missing") or "")
    if entry.get("verdict") != "NEEDS-CHANNEL":
        return None
    element = str(entry.get("element") or "")
    carrier = str(entry.get("carrier") or "")
    raw_pathway = entry.get("pathway")
    if raw_pathway is not None and not isinstance(raw_pathway, str):
        raise TypeError("coverage verdict pathway must be a string or null")
    pathway = raw_pathway
    raw_required = entry.get("required_channels")
    if not isinstance(raw_required, (list, tuple)) or any(
        not isinstance(channel_id, str) for channel_id in raw_required
    ):
        raise TypeError("NEEDS-CHANNEL required_channels must be a string list")
    required = tuple(raw_required)
    if len(required) != len(set(required)):
        raise ValueError("NEEDS-CHANNEL required_channels must be unique")
    disposition = entry.get("refusal_code")
    if not isinstance(disposition, str) or not disposition:
        raise TypeError("NEEDS-CHANNEL refusal_code must be a non-empty string")
    melt_owners: list[str] = []
    for channel_id in required:
        entry_reg = _channels.CHANNEL_REGISTRY.get(channel_id)
        if entry_reg and entry_reg.missing_melt_owner_code:
            melt_owners.append(entry_reg.missing_melt_owner_code)
    return TypedGapReason(
        element=element,
        carrier=carrier,
        pathway=pathway,
        required_channels=required,
        missing_melt_owners=tuple(sorted(set(melt_owners))),
        disposition=disposition,
        raw_missing=missing,
    )


def _compose_typed_gap_entry(
    entry: Mapping[str, Any],
) -> ChannelCompositionRefusal | Mapping[str, GasChannelPotential] | None:
    """Resolve typed coverage inputs and carry ``missing`` as display text."""

    typed = parse_needs_channel_entry(entry)
    if typed is None:
        return None
    if not typed.required_channels:
        result = _empty_channel_composition_refusal(
            carrier=typed.carrier,
            element=typed.element,
            disposition=typed.disposition,
            ledger_missing=typed.raw_missing,
            pathway=typed.pathway,
        )
        return result

    result = attempt_channel_composition(
        carrier=typed.carrier,
        element=typed.element,
        pathway=typed.pathway,
        required_channels=typed.required_channels,
    )
    if isinstance(result, ChannelCompositionRefusal):
        if result.disposition != typed.disposition:
            raise ValueError(
                f"{typed.carrier}: typed disposition {typed.disposition!r} "
                f"does not match channel resolution {result.disposition!r}"
            )
        return replace(result, ledger_missing=typed.raw_missing)
    return result


def load_typed_needs_channel_reasons(
    gaps_path: str | Path | None = None,
    *,
    entries: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[TypedGapReason, ...]:
    """Load coverage-gap entries and project NEEDS-CHANNEL rows to typed reasons.

    Callers must pass either ``entries`` or an explicit ``gaps_path``.  The
    coverage-gap ledger is a review/instrumentation artifact, not a simulation
    runtime input — this helper never hard-codes a path under ``data/``.
    """

    if entries is None:
        if gaps_path is None:
            raise ValueError(
                "load_typed_needs_channel_reasons requires entries= or gaps_path="
            )
        path = Path(gaps_path)
        from simulator.yaml_cache import load_cached_safe_yaml

        payload = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
        raw_entries = payload.get("entries") if isinstance(payload, Mapping) else None
        if not isinstance(raw_entries, list):
            return ()
        entries = [e for e in raw_entries if isinstance(e, Mapping)]

    reasons: list[TypedGapReason] = []
    for entry in entries:
        typed = parse_needs_channel_entry(entry)
        if typed is not None:
            reasons.append(typed)
    return tuple(reasons)


def reconstruct_878_pathway_cohort(
    entries: Sequence[Mapping[str, Any]] | None = None,
    *,
    gaps_path: str | Path | None = None,
) -> Mapping[str, Any]:
    """Reproduce the design §2.2 878-row cohort from typed ledger verdicts.

    Returns counts by pathway label plus the total.  The 878 figure is the
    sum of these disjoint pathway labels (not a per-channel count).

    Callers must pass either ``entries`` or an explicit ``gaps_path``.  The
    coverage-gap ledger is not a simulation runtime input.
    """

    if entries is None:
        if gaps_path is None:
            raise ValueError(
                "reconstruct_878_pathway_cohort requires entries= or gaps_path="
            )
        path = Path(gaps_path)
        from simulator.yaml_cache import load_cached_safe_yaml

        payload = load_cached_safe_yaml(path.read_text(encoding="utf-8"))
        raw_entries = payload.get("entries") if isinstance(payload, Mapping) else None
        if not isinstance(raw_entries, list):
            entries = []
        else:
            entries = [e for e in raw_entries if isinstance(e, Mapping)]

    pathway_labels = (
        "parent_oxide_x_halogen_exchange",
        "element_condensed_x_halogen_exchange",
        "catalog_base_x_halogen_exchange",
        "base_x_hydrogen_exchange",
        "halide_condensed_family",
        "related_binary_condensed",
    )
    counts: dict[str, int] = {label: 0 for label in pathway_labels}
    # Only the typed NEEDS-CHANNEL verdict contributes the halide ratio subset;
    # COMPOSABLE-NOW rows in that pathway do not.
    halide_ratio_mismatch = 0
    for entry in entries:
        pathway = entry.get("pathway")
        if not isinstance(pathway, str):
            continue
        verdict = entry.get("verdict")
        if pathway == "halide_condensed_family":
            if verdict == "NEEDS-CHANNEL":
                counts["halide_condensed_family"] += 1
                halide_ratio_mismatch += 1
            continue
        if pathway in counts and (
            verdict == "NEEDS-CHANNEL" or pathway == "related_binary_condensed"
        ):
            counts[pathway] += 1

    total = sum(counts.values())
    return MappingProxyType(
        {
            "by_pathway": MappingProxyType(dict(counts)),
            "total": total,
            "design_total": 878,
            "halide_ratio_mismatch_rows": halide_ratio_mismatch,
            "reproducible": total == 878,
        }
    )


def count_o2_dependent_compiled_evaluators(
    catalog: Any,
) -> Mapping[str, Any]:
    """Count compiled evaluators that consume the O2 channel (P3 fold).

    Design review P3: the prose figure "11 models with pO2_reference_bar =
    1e-9" counted YAML declaration sites.  The semantic count is the number
    of **compiled pressure-model evaluators**.  This helper returns both the
    1e-9-ref evaluator count and the total O2-dependent evaluator count so
    the figure is machine-reproducible from the live catalog.
    """

    total_o2 = 0
    ref_1e9 = 0
    ref_1bar = 0
    species_ids_1e9: list[str] = []
    for species_id, species in getattr(catalog, "species", {}).items():
        evaluator = getattr(species, "evaluator", None)
        if evaluator is None:
            continue
        exp = float(getattr(evaluator, "pO2_exponent", 0.0) or 0.0)
        if exp == 0.0:
            # Also accept reaction_terms carrying O2.
            terms = getattr(evaluator, "reaction_terms", ()) or ()
            has_o2 = any(
                getattr(t, "input_id", None) == CHANNEL_O2 for t in terms
            )
            if not has_o2:
                continue
        total_o2 += 1
        pref = float(getattr(evaluator, "pO2_reference_bar", 1.0) or 1.0)
        if abs(pref - 1.0e-9) <= 1.0e-20:
            ref_1e9 += 1
            species_ids_1e9.append(str(species_id))
        elif abs(pref - 1.0) <= 1.0e-15:
            ref_1bar += 1
    return MappingProxyType(
        {
            "o2_dependent_evaluators": total_o2,
            "pO2_reference_1e9_evaluators": ref_1e9,
            "pO2_reference_1bar_evaluators": ref_1bar,
            "species_ids_1e9": tuple(sorted(species_ids_1e9)),
            # Corrected wording (P3): these are compiled evaluators, not YAML
            # declaration sites.  Design §7.2 previously said "11 models".
            "wording": (
                f"{ref_1e9} compiled pressure-model evaluators with "
                "pO2_reference_bar = 1e-9 "
                f"({', '.join(sorted(species_ids_1e9)) or 'none'})"
            ),
        }
    )


__all__ = [
    "CHANNEL_O2",
    "CHANNEL_H2",
    "CHANNEL_F2",
    "CHANNEL_Cl2",
    "CHANNEL_Br2",
    "CHANNEL_I2",
    "CHANNEL_S2",
    "CHANNEL_N2",
    "CHANNEL_REGISTRY",
    "FORMULA_TO_CHANNEL_ID",
    "REACTION_PLANE_MELT_INTERFACE",
    "REACTION_PLANE_TRANSPORT_HEADSPACE",
    "REACTION_PLANES",
    "LEGACY_FO2_PLANE",
    "ChannelRegistryEntry",
    "ReactionTermRole",
    "CompiledReactionTerm",
    "derived_exponent",
    "compile_o2_channel_term",
    "compile_channel_term_from_binding",
    "ChannelVerdictKind",
    "GasChannelPotential",
    "ReactionThermoInputs",
    "ChannelConstructionError",
    "ChannelEvaluationError",
    "RESOLVER_OWNER_PHASE1",
    "SOURCE_KIND_LEGACY_SCALAR_ADAPTER",
    "REFUSAL_MISSING_CHANNEL_INPUT",
    "REFUSAL_HALIDE_RESERVOIR_OWNER_MISSING",
    "REFUSAL_SULFUR_RESERVOIR_OWNER_MISSING",
    "REFUSAL_CHANNEL_RUNTIME_OWNER_MISSING",
    "REFUSAL_CARBON_SIDE_OWNER_MISSING",
    "validate_physical_pO2_bar",
    "o2_potential_from_pO2_bar",
    "channel_log10_contribution",
    "channel_linear_mass_action_factor",
    "resolve_channel_potential",
    "ChannelCompositionRefusal",
    "infer_required_channels_from_carrier",
    "attempt_channel_composition",
    "TypedGapReason",
    "parse_needs_channel_entry",
    "load_typed_needs_channel_reasons",
    "reconstruct_878_pathway_cohort",
    "count_o2_dependent_compiled_evaluators",
    "is_dioxygen_formula",
]
