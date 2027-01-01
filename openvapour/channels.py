"""Chemical-potential channel map (t-571 Phase 1).

A channel identity in this vocabulary is a named gas species, a standard
state, and a reaction plane.  A :class:`GasChannelPotential` stores those
fields plus an optional ``state_fingerprint``.  The reduced potential is
``mu_q - mu0_q = R T ln(f_q / f0_q)``.  Phase 1 admits the full vocabulary
and makes ``gas.O2.ideal_1bar.v1`` the first runtime citizen: the existing
``source_activity`` + ``pO2_bar`` evaluator path becomes the O2 channel
under this interface with bit-identical pressure evaluation.

Composition in this module matches on ``channel_id`` only.
:func:`channel_log10_contribution` compares ``potential.channel_id`` to
``term.input_id``; it does not compare ``term.required_plane`` to
``potential.reaction_plane``.  :class:`ReactionThermoInputs` ``__post_init__``
freezes the activity and channel mappings; it does not compare the
container ``state_fingerprint`` to each potential's fingerprint.

Non-O2 channels (H2, F2, Cl2, Br2, I2, S2, N2) have no runtime owners yet.
Resolving them yields typed refusals that name both the missing channel and
the missing melt-side owner (t-568 Rev 3 halide / sulfur coupling).  No new
carrier admissions are unlocked in this chunk.

Construction owner gate (design §1/§3), as implemented in this module:

- ``GasChannelPotential`` requires keyword-only ``_owner_grant``.  Omitting
  it raises ``TypeError`` at the dataclass signature (no unbound default).
- ``_OwnerGrant.__init__`` accepts a call only when ``_mint_token is
  _GRANT_MINT_TOKEN``.  The token is a module-level ``object()``.  Python
  name privacy is conventional: ``_mint_grant`` and ``_GRANT_MINT_TOKEN``
  are ordinary importable module attributes.
- ``_mint_grant`` registers one grant object per
  ``(channel_id, owner_id, source_kind, refusal_only)`` key.  It does not
  consult ``CHANNEL_REGISTRY`` or ``entry.runtime_owner``.
- ``GasChannelPotential.__post_init__`` accepts a grant when it is the
  identity-registered object for its key, the grant ``channel_id`` matches
  the potential, ``source_kind`` matches, and a ``refusal_only`` grant is
  paired only with ``verdict=REFUSAL``.  A field-perfect look-alike that
  is not the registered object fails that identity check.
- ``_grant_for_registered_owner`` refuses a numeric grant when
  ``entry.runtime_owner is None`` or disagrees with ``owner_id``.
  ``o2_potential_from_pO2_bar`` uses that path.  A Point potential is
  therefore proof of construction through a registered grant object for
  that key, not proof that the key's owner is the registry-declared
  runtime owner.

Ownership invariants (design §3) — hard boundaries:

1. Melt side stays in t-568 (condensed activities).
2. Gas side stays in t-571 (exchange potentials only).
3. Stoichiometry stays in the catalog/compiler; exponents are derived, never
   free-fitted or editable on the row.
4. The composer combines once; no double application of a channel term.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any

from .numeric import is_declared_real_scalar
from .physical_constants import GAS_CONSTANT

# ---------------------------------------------------------------------------
# Channel vocabulary (design §4)
# ---------------------------------------------------------------------------

CHANNEL_O2 = "gas.O2.ideal_1bar.v1"
CHANNEL_H2 = "gas.H2.ideal_1bar.v1"
CHANNEL_F2 = "gas.F2.ideal_1bar.v1"
CHANNEL_Cl2 = "gas.Cl2.ideal_1bar.v1"
CHANNEL_Br2 = "gas.Br2.ideal_1bar.v1"
CHANNEL_I2 = "gas.I2.ideal_1bar.v1"
CHANNEL_S2 = "gas.S2.ideal_1bar.v1"
CHANNEL_N2 = "gas.N2.ideal_1bar.v1"

REACTION_PLANE_MELT_INTERFACE = "melt_interface"
REACTION_PLANE_TRANSPORT_HEADSPACE = "transport_headspace"
REACTION_PLANES = frozenset(
    {
        REACTION_PLANE_MELT_INTERFACE,
        REACTION_PLANE_TRANSPORT_HEADSPACE,
    }
)

# Legacy oxygen_fugacity_channel labels map onto reaction planes.
LEGACY_FO2_PLANE: Mapping[str, str] = MappingProxyType(
    {
        "intrinsic_melt": REACTION_PLANE_MELT_INTERFACE,
        "transport_headspace": REACTION_PLANE_TRANSPORT_HEADSPACE,
    }
)

GAS_STANDARD_STATE_O2 = "gas.ideal.O2.1bar.v1"
GAS_STANDARD_STATE_H2 = "gas.ideal.H2.1bar.v1"
GAS_STANDARD_STATE_F2 = "gas.ideal.F2.1bar.v1"
GAS_STANDARD_STATE_Cl2 = "gas.ideal.Cl2.1bar.v1"
GAS_STANDARD_STATE_Br2 = "gas.ideal.Br2.1bar.v1"
GAS_STANDARD_STATE_I2 = "gas.ideal.I2.1bar.v1"
GAS_STANDARD_STATE_S2 = "gas.ideal.S2.1bar.v1"
GAS_STANDARD_STATE_N2 = "gas.ideal.N2.1bar.v1"


@dataclass(frozen=True)
class ChannelRegistryEntry:
    """One admitted gas-species exchange potential identity."""

    channel_id: str
    gas_formula: str
    gas_standard_state_id: str
    required_planes: frozenset[str]
    runtime_owner: str | None
    """None when Phase 1 has no runtime potential owner."""

    missing_melt_owner_code: str | None
    """t-568 melt-side owner required before adoption can unlock carriers.

    Halogen and sulfur channels are deliberately coupled to melt-side owners
    (design §4 / §8.1 / Phase 4): implementing the gas potential alone does
    not admit any authority-bearing carrier while the melt reservoir owner is
    missing.  Measured pX2 without an admitted halide owner still refuses.
    """


CHANNEL_REGISTRY: Mapping[str, ChannelRegistryEntry] = MappingProxyType(
    {
        CHANNEL_O2: ChannelRegistryEntry(
            channel_id=CHANNEL_O2,
            gas_formula="O2",
            gas_standard_state_id=GAS_STANDARD_STATE_O2,
            required_planes=frozenset(REACTION_PLANES),
            runtime_owner="legacy_pO2_adapter",
            missing_melt_owner_code=None,
        ),
        CHANNEL_H2: ChannelRegistryEntry(
            channel_id=CHANNEL_H2,
            gas_formula="H2",
            gas_standard_state_id=GAS_STANDARD_STATE_H2,
            required_planes=frozenset({REACTION_PLANE_MELT_INTERFACE}),
            runtime_owner=None,
            # t-583 Ba pilot: a missing H2 runtime channel must also name the
            # missing melt-side hydrogen reservoir owner.  Otherwise BaH/BaOH
            # refusals lose half of the chemistry receipt required by the
            # composer admission boundary.
            missing_melt_owner_code="hydrogen_reservoir_owner_missing",
        ),
        CHANNEL_F2: ChannelRegistryEntry(
            channel_id=CHANNEL_F2,
            gas_formula="F2",
            gas_standard_state_id=GAS_STANDARD_STATE_F2,
            required_planes=frozenset({REACTION_PLANE_MELT_INTERFACE}),
            runtime_owner=None,
            missing_melt_owner_code="halide_reservoir_owner_missing",
        ),
        CHANNEL_Cl2: ChannelRegistryEntry(
            channel_id=CHANNEL_Cl2,
            gas_formula="Cl2",
            gas_standard_state_id=GAS_STANDARD_STATE_Cl2,
            required_planes=frozenset({REACTION_PLANE_MELT_INTERFACE}),
            runtime_owner=None,
            missing_melt_owner_code="halide_reservoir_owner_missing",
        ),
        CHANNEL_Br2: ChannelRegistryEntry(
            channel_id=CHANNEL_Br2,
            gas_formula="Br2",
            gas_standard_state_id=GAS_STANDARD_STATE_Br2,
            required_planes=frozenset({REACTION_PLANE_MELT_INTERFACE}),
            runtime_owner=None,
            missing_melt_owner_code="halide_reservoir_owner_missing",
        ),
        CHANNEL_I2: ChannelRegistryEntry(
            channel_id=CHANNEL_I2,
            gas_formula="I2",
            gas_standard_state_id=GAS_STANDARD_STATE_I2,
            required_planes=frozenset({REACTION_PLANE_MELT_INTERFACE}),
            runtime_owner=None,
            missing_melt_owner_code="halide_reservoir_owner_missing",
        ),
        CHANNEL_S2: ChannelRegistryEntry(
            channel_id=CHANNEL_S2,
            gas_formula="S2",
            gas_standard_state_id=GAS_STANDARD_STATE_S2,
            required_planes=frozenset({REACTION_PLANE_MELT_INTERFACE}),
            runtime_owner=None,
            missing_melt_owner_code="sulfur_reservoir_owner_missing",
        ),
        CHANNEL_N2: ChannelRegistryEntry(
            channel_id=CHANNEL_N2,
            gas_formula="N2",
            gas_standard_state_id=GAS_STANDARD_STATE_N2,
            required_planes=frozenset({REACTION_PLANE_MELT_INTERFACE}),
            runtime_owner=None,
            missing_melt_owner_code=None,  # plane transform / equipment owner
        ),
    }
)

# Formula → channel_id for non-target gas participants.
FORMULA_TO_CHANNEL_ID: Mapping[str, str] = MappingProxyType(
    {
        entry.gas_formula: entry.channel_id
        for entry in CHANNEL_REGISTRY.values()
    }
)


# ---------------------------------------------------------------------------
# Compiled reaction terms (design §5.2 / §6)
# ---------------------------------------------------------------------------


class ReactionTermRole(str, Enum):
    CONDENSED_ACTIVITY = "condensed_activity"
    EXCHANGE_CHANNEL = "exchange_channel"


@dataclass(frozen=True)
class CompiledReactionTerm:
    """One immutable stoichiometry-derived reaction term.

    Exponents are never persisted as editable authority.  The compiler emits:

        e_i = -nu_i / nu_g

    Derivation (design §6; project rule: algebra + units in comments)
    ----------------------------------------------------------------
    Premise: finite signed stoichiometric coefficients ``nu_i`` (negative
    reactants, positive products).  Non-finite ``nu_i`` or ``nu_g`` is not
    a reaction coefficient; ``derived_exponent`` and this type refuse them.
    Equilibrium at constant T gives

        0 = ΔG°_rxn/(R T) + Σ_i nu_i ln(a_i)

    Solve for the target vapor ``g`` with ``nu_g > 0``:

        ln(a_g) = -ΔG°_rxn/(nu_g R T)
                  + Σ_m (-nu_m/nu_g) ln(a_m)
                  + Σ_q (-nu_q/nu_g) [(μ_q-μ0_q)/(R T)]

    Therefore every compiled exponent is ``e_i = -nu_i / nu_g``.

    Units: ``nu_i`` and ``nu_g`` are mol per reaction extent, so ``e_i`` is
    dimensionless.  For an ideal gas channel,
    ``(μ_q-μ0_q)/(R T) = ln(f_q/f0_q)`` is dimensionless, so every term
    added to ``ln(a_g)`` is dimensionless.  Conversion to the evaluator's
    log10 surface happens once:

        Δ log10(P_g/P0_g) = e_q · (μ_q-μ0_q) / (R T ln 10)

    Sanity: multiplying the whole reaction by any positive common factor
    leaves every ``e_i`` unchanged.  Full reversal is inadmissible (would
    make the catalog target coefficient negative).  BaO + ½ Cl2 → BaCl + ½ O2
    yields ``e_Cl2 = +1/2``, ``e_O2 = -1/2``, ``e_BaO = +1``.
    """

    participant_formula: str
    role: ReactionTermRole
    input_id: str  # component_id | channel_id
    signed_nu: float
    target_nu: float
    derived_exponent: float
    standard_state_id: str | None = None
    required_plane: str | None = None  # channels only

    def __post_init__(self) -> None:
        if not math.isfinite(self.target_nu) or self.target_nu <= 0.0:
            raise ValueError(
                f"target_nu must be finite and positive; got {self.target_nu}"
            )
        if not math.isfinite(self.signed_nu):
            raise ValueError(
                f"signed_nu must be finite; got {self.signed_nu}"
            )
        expected = -self.signed_nu / self.target_nu
        if not math.isfinite(self.derived_exponent) or not math.isfinite(expected):
            raise ValueError(
                f"derived_exponent {self.derived_exponent} is not a finite "
                f"-signed_nu/target_nu (expected {expected})"
            )
        if not math.isclose(
            self.derived_exponent, expected, rel_tol=0.0, abs_tol=1.0e-12
        ):
            raise ValueError(
                f"derived_exponent {self.derived_exponent} disagrees with "
                f"-signed_nu/target_nu = {expected}"
            )
        if self.role is ReactionTermRole.EXCHANGE_CHANNEL:
            if self.input_id not in CHANNEL_REGISTRY:
                raise ValueError(
                    f"unknown channel_id {self.input_id!r} on reaction term"
                )
            if self.required_plane is None:
                raise ValueError(
                    "exchange_channel terms require required_plane"
                )


def derived_exponent(signed_nu: float, target_nu: float) -> float:
    """``e_i = -nu_i / nu_g`` (design §6) for finite coefficients.

    ``math.isclose(+inf, +inf)`` is true, so an infinite ``nu_i`` would
    otherwise compile to an infinite exponent and look like a reaction
    term.  Zero ``nu_i`` is admitted (the species does not participate).
    """

    if not math.isfinite(target_nu) or target_nu <= 0.0:
        raise ValueError(f"target_nu must be finite and positive; got {target_nu}")
    if not math.isfinite(signed_nu):
        raise ValueError(f"signed_nu must be finite; got {signed_nu}")
    return -signed_nu / target_nu


def compile_o2_channel_term(
    *,
    signed_nu_o2: float,
    target_nu: float,
    reaction_plane: str,
    pO2_reference_bar: float = 1.0,
) -> CompiledReactionTerm:
    """Compile the O2 exchange term that replaces scalar ``pO2_exponent``.

    The legacy scalar was ``pO2_exponent = -nu_O2 / nu_vapor``.  That is
    exactly ``derived_exponent(signed_nu_o2, target_nu)``.
    """

    del pO2_reference_bar  # retained on the evaluator for bit-identity rebase
    if not is_declared_real_scalar(
        signed_nu_o2,
        allow_numeric_str=True,
    ) or not is_declared_real_scalar(target_nu, allow_numeric_str=True):
        raise TypeError("channel stoichiometry must be numeric")
    if reaction_plane not in REACTION_PLANES:
        raise ValueError(f"unknown reaction plane {reaction_plane!r}")
    return CompiledReactionTerm(
        participant_formula="O2",
        role=ReactionTermRole.EXCHANGE_CHANNEL,
        input_id=CHANNEL_O2,
        signed_nu=float(signed_nu_o2),
        target_nu=float(target_nu),
        derived_exponent=derived_exponent(float(signed_nu_o2), float(target_nu)),
        standard_state_id=GAS_STANDARD_STATE_O2,
        required_plane=reaction_plane,
    )


def compile_channel_term_from_binding(
    *,
    participant_formula: str,
    channel_id: str,
    signed_nu: float,
    target_nu: float,
    required_plane: str,
) -> CompiledReactionTerm:
    """Compile one exchange term from a catalog ``exchange_channel_bindings`` row."""

    entry = CHANNEL_REGISTRY.get(channel_id)
    if entry is None:
        raise ValueError(f"unknown channel_id {channel_id!r}")
    formula = participant_formula.strip()
    if formula not in {entry.gas_formula, f"{entry.gas_formula}(g)"}:
        # Allow bare formula or phase-suffixed form matching the registry gas.
        bare = formula.split("(", 1)[0]
        if bare != entry.gas_formula:
            raise ValueError(
                f"binding formula {participant_formula!r} disagrees with "
                f"channel {channel_id} gas {entry.gas_formula!r}"
            )
    if required_plane not in entry.required_planes:
        raise ValueError(
            f"plane {required_plane!r} not admitted for channel {channel_id}"
        )
    if not is_declared_real_scalar(
        signed_nu,
        allow_numeric_str=True,
    ) or not is_declared_real_scalar(target_nu, allow_numeric_str=True):
        raise TypeError("channel stoichiometry must be numeric")
    return CompiledReactionTerm(
        participant_formula=entry.gas_formula,
        role=ReactionTermRole.EXCHANGE_CHANNEL,
        input_id=channel_id,
        signed_nu=float(signed_nu),
        target_nu=float(target_nu),
        derived_exponent=derived_exponent(float(signed_nu), float(target_nu)),
        standard_state_id=entry.gas_standard_state_id,
        required_plane=required_plane,
    )


# ---------------------------------------------------------------------------
# Typed runtime result (design §7.1)
# ---------------------------------------------------------------------------


class ChannelVerdictKind(str, Enum):
    POINT = "Point"
    STATUS_BEARING = "StatusBearingValue"
    EXTENDED_BOUND = "ExtendedBound"
    REFUSAL = "Refusal"
    PROVEN_ZERO = "ProvenZero"


SOURCE_KIND_LEGACY_SCALAR_ADAPTER = "legacy_scalar_adapter"
SOURCE_KIND_RUNTIME_OWNER = "runtime_owner"
SOURCE_KIND_REFUSED = "refused"

# Phase-1 resolver owner_id used by _grant_for_resolver_refusal.
RESOLVER_OWNER_PHASE1 = "phase1_resolver"


class ChannelConstructionError(ValueError):
    """``GasChannelPotential`` built without a runtime-owner grant.

    A gas potential is ``mu_q - mu0_q`` for a named species, standard state,
    and plane *backed by a real inventory and equipment/chemistry path*
    (design §1).  Constructing the numeric type directly — with no owner —
    is the free-floating-fugacity failure the design forbids, so the bare
    constructor fails closed.
    """


class ChannelEvaluationError(ValueError):
    """A channel contribution could not be composed into a pressure term."""


# Mint token for :class:`_OwnerGrant`.  ``_OwnerGrant.__init__`` accepts a
# call only when ``_mint_token is`` this object.  The name is absent from
# ``__all__`` and from the package ``__init__`` re-export surface, but it
# remains an ordinary module attribute: Python name privacy is conventional,
# so an importer of this module can still present this exact object.
_GRANT_MINT_TOKEN = object()

# Live-grant registry keyed to real runtime sources:
# ``(channel_id, owner_id, source_kind, refusal_only) -> grant``.
# ``GasChannelPotential.__post_init__`` accepts a grant only when it *is*
# the registered object for its key (identity, not field equality), so a
# look-alike — even one built with a stolen token — is rejected.  The
# registry is bounded: one entry per (registry channel × declared owner ×
# source kind × refusal flag) combination the mint helpers below can
# produce, not per call.
_MINTED_OWNER_GRANTS: dict[tuple[str, str, str, bool], "_OwnerGrant"] = {}


class _OwnerGrant:
    """Construction grant for :class:`GasChannelPotential`.

    Intended mint paths:

    - :func:`o2_potential_from_pO2_bar` via :func:`_grant_for_registered_owner`
      — the registry-declared Phase-1 runtime owner for
      ``gas.O2.ideal_1bar.v1`` (``legacy_pO2_adapter``);
    - :func:`resolve_channel_potential` via :func:`_grant_for_resolver_refusal`
      — refusal potentials only.

    What this type actually checks, in ``__init__``: ``_mint_token is
    _GRANT_MINT_TOKEN``.  :func:`_mint_grant` is the helper that presents
    that token and identity-registers the object under
    ``(channel_id, owner_id, source_kind, refusal_only)``.  ``_mint_grant``
    does not consult ``CHANNEL_REGISTRY`` or ``runtime_owner``.
    ``GasChannelPotential.__post_init__`` then requires that the presented
    grant *be* the registered object for its key and that ``channel_id``
    match.  A look-alike built with a stolen token therefore fails; a
    grant minted through ``_mint_grant`` for an unowned channel (H2, ...)
    with ``refusal_only=False`` is accepted.  A Point potential is proof
    of construction through a registered grant object for that key, not
    proof that the key's owner is the registry-declared runtime owner.
    """

    __slots__ = ("channel_id", "owner_id", "source_kind", "refusal_only")

    def __init__(
        self,
        *,
        channel_id: str,
        owner_id: str,
        source_kind: str,
        refusal_only: bool,
        _mint_token: object = None,
    ) -> None:
        if _mint_token is not _GRANT_MINT_TOKEN:
            raise ChannelConstructionError(
                "_OwnerGrant requires the module mint token "
                "(_GRANT_MINT_TOKEN); a call without that exact object "
                "is rejected"
            )
        self.channel_id = channel_id
        self.owner_id = owner_id
        self.source_kind = source_kind
        self.refusal_only = bool(refusal_only)


def _mint_grant(
    *,
    channel_id: str,
    owner_id: str,
    source_kind: str,
    refusal_only: bool,
) -> _OwnerGrant:
    """Return the registered grant for the key, minting it on first use.

    This helper does not consult ``CHANNEL_REGISTRY`` or ``runtime_owner``.
    The owner check lives in :func:`_grant_for_registered_owner`.
    """

    key = (channel_id, owner_id, source_kind, bool(refusal_only))
    grant = _MINTED_OWNER_GRANTS.get(key)
    if grant is None:
        grant = _OwnerGrant(
            channel_id=channel_id,
            owner_id=owner_id,
            source_kind=source_kind,
            refusal_only=refusal_only,
            _mint_token=_GRANT_MINT_TOKEN,
        )
        _MINTED_OWNER_GRANTS[key] = grant
    return grant


def _grant_for_registered_owner(
    entry: ChannelRegistryEntry,
    *,
    owner_id: str,
    source_kind: str,
) -> _OwnerGrant:
    """Mint a numeric-capable grant for a registry-declared runtime owner."""

    if entry.runtime_owner is None:
        raise ChannelConstructionError(
            f"channel {entry.channel_id} has no registered runtime owner; "
            "no numeric potential may be constructed"
        )
    if entry.runtime_owner != owner_id:
        raise ChannelConstructionError(
            f"owner {owner_id!r} is not the registered runtime owner "
            f"{entry.runtime_owner!r} for channel {entry.channel_id}"
        )
    return _mint_grant(
        channel_id=entry.channel_id,
        owner_id=owner_id,
        source_kind=source_kind,
        refusal_only=False,
    )


def _grant_for_resolver_refusal(entry: ChannelRegistryEntry) -> _OwnerGrant:
    """Mint a refusal-only grant for the Phase-1 resolver."""

    return _mint_grant(
        channel_id=entry.channel_id,
        owner_id=RESOLVER_OWNER_PHASE1,
        source_kind=SOURCE_KIND_REFUSED,
        refusal_only=True,
    )


@dataclass(frozen=True)
class GasChannelPotential:
    """Canonical gas-side exchange potential (design §7.1).

    The canonical numeric is the natural-log reduced potential
    ``(μ-μ0)/(R T) = ln(f/f0)``.  Finite-center verdicts (Point,
    StatusBearingValue) require both ``reduced_potential_ln`` and
    ``delta_mu_J_per_mol``, a finite positive ``temperature_K``, finite
    values in both numeric fields, and the RT product checked in
    ``__post_init__``.  ``dataclasses.replace`` re-runs ``__post_init__``,
    so an inconsistent pair is rejected; a consistent finite retune is
    not blocked here.
    """

    channel_id: str
    gas_formula: str
    gas_standard_state_id: str
    reaction_plane: str
    temperature_K: float | None
    verdict: ChannelVerdictKind
    reduced_potential_ln: float | None = None
    delta_mu_J_per_mol: float | None = None
    ln_band: float | None = None
    authority: bool = False
    refusal_code: str | None = None
    detail: str | None = None
    state_fingerprint: str | None = None
    inventory_receipt: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    equipment_receipt: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    chemistry_receipt: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    dependency_receipt: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    observation_or_setpoint_receipt: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    source_kind: str = SOURCE_KIND_REFUSED
    attempts: tuple[str, ...] = ()
    random_variable_key: str | None = None
    independent_sigma: float | None = None
    signed_correlation_loadings: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    correlation_basis_digest: str | None = None
    extended_ln_lower: float | None = None
    extended_ln_upper: float | None = None
    # Bit-identity aid for the legacy O2 adapter: the physical pO2 (bar)
    # supplied to the channel, when source_kind is
    # legacy_scalar_adapter.  Not part of the public channel contract.
    legacy_pO2_bar: float | None = None
    legacy_pO2_reference_bar: float | None = None
    # Owner-gate (design §1/§3): construction requires a module-minted
    # grant from a typed runtime owner.  The field is keyword-only and has
    # NO default — the unbound path is deleted: omitting the grant raises
    # TypeError at the signature, and any value that is not the registered
    # module-minted grant object for this channel raises
    # ChannelConstructionError in __post_init__.  Excluded from repr/eq so
    # receipts and numerics stay the observable contract; the grant itself
    # is proof of construction provenance, not payload.
    _owner_grant: Any = field(kw_only=True, repr=False, compare=False)

    def __post_init__(self) -> None:
        grant = self._owner_grant
        if not isinstance(grant, _OwnerGrant):
            raise ChannelConstructionError(
                "GasChannelPotential requires a runtime-owner grant; "
                "construct via resolve_channel_potential or "
                "o2_potential_from_pO2_bar (free-floating fugacity is "
                "forbidden by design §1/§3)"
            )
        if grant.channel_id != self.channel_id:
            raise ChannelConstructionError(
                f"owner grant is bound to channel {grant.channel_id!r} by "
                f"owner {grant.owner_id!r}; it cannot mint a potential for "
                f"channel {self.channel_id!r} (grant lifting is forbidden)"
            )
        registry_key = (
            grant.channel_id,
            grant.owner_id,
            grant.source_kind,
            grant.refusal_only,
        )
        if _MINTED_OWNER_GRANTS.get(registry_key) is not grant:
            raise ChannelConstructionError(
                "owner grant is not the identity-registered object for "
                f"{registry_key} in _MINTED_OWNER_GRANTS; a field-perfect "
                "look-alike fails this identity check"
            )
        if grant.source_kind != self.source_kind:
            raise ChannelConstructionError(
                f"owner grant source_kind {grant.source_kind!r} "
                f"disagrees with potential source_kind {self.source_kind!r}"
            )
        if (
            grant.refusal_only
            and self.verdict is not ChannelVerdictKind.REFUSAL
        ):
            raise ChannelConstructionError(
                f"owner {grant.owner_id!r} is refusal-only; "
                f"no numeric {self.verdict.value} potential may be minted "
                f"for channel {self.channel_id}"
            )
        object.__setattr__(
            self, "inventory_receipt", MappingProxyType(dict(self.inventory_receipt))
        )
        object.__setattr__(
            self, "equipment_receipt", MappingProxyType(dict(self.equipment_receipt))
        )
        object.__setattr__(
            self, "chemistry_receipt", MappingProxyType(dict(self.chemistry_receipt))
        )
        object.__setattr__(
            self,
            "dependency_receipt",
            MappingProxyType(dict(self.dependency_receipt)),
        )
        object.__setattr__(
            self,
            "observation_or_setpoint_receipt",
            MappingProxyType(dict(self.observation_or_setpoint_receipt)),
        )
        object.__setattr__(
            self,
            "signed_correlation_loadings",
            MappingProxyType(dict(self.signed_correlation_loadings)),
        )
        object.__setattr__(self, "attempts", tuple(self.attempts))

        if self.channel_id not in CHANNEL_REGISTRY:
            raise ValueError(f"unknown channel_id {self.channel_id!r}")
        entry = CHANNEL_REGISTRY[self.channel_id]
        if self.gas_formula != entry.gas_formula:
            raise ValueError(
                f"gas_formula {self.gas_formula!r} disagrees with registry "
                f"{entry.gas_formula!r}"
            )
        if self.gas_standard_state_id != entry.gas_standard_state_id:
            raise ValueError(
                f"standard_state {self.gas_standard_state_id!r} disagrees with "
                f"registry {entry.gas_standard_state_id!r}"
            )

        if self.verdict in {
            ChannelVerdictKind.REFUSAL,
            ChannelVerdictKind.PROVEN_ZERO,
            ChannelVerdictKind.EXTENDED_BOUND,
        }:
            if self.reduced_potential_ln is not None or self.delta_mu_J_per_mol is not None:
                raise ValueError(
                    f"{self.verdict.value} forbids finite center / delta_mu"
                )
            if self.verdict is ChannelVerdictKind.EXTENDED_BOUND:
                if self.extended_ln_lower is None and self.extended_ln_upper is None:
                    raise ValueError(
                        "ExtendedBound requires typed absolute log endpoints"
                    )
            return

        # Finite-center verdicts (Point, StatusBearingValue).
        #
        # Premise: ideal-gas exchange potential μ − μ0 = R T ln(f/f0) at
        # the recorded temperature.
        # Algebra: delta_mu_J_per_mol = GAS_CONSTANT * temperature_K
        #          * reduced_potential_ln
        # Units: (J mol^-1 K^-1) * K * 1 = J mol^-1
        # Sanity: f = f0 ⇒ reduced = 0 ⇒ delta = 0.  At T = 1800 K and
        # reduced = 1, delta = GAS_CONSTANT * 1800
        # = 8.31446261815324 * 1800 = 14966.032712675832 J mol^-1.
        # math.isclose(+inf, +inf) is True, so finiteness is checked
        # before the product; an infinite pair would otherwise pass as a
        # certifying Point.  NaN fails isclose (isclose(nan, nan) is
        # False) and is also refused by the isfinite gate.
        if self.reduced_potential_ln is None or self.delta_mu_J_per_mol is None:
            raise ValueError(
                f"{self.verdict.value} requires reduced_potential_ln and "
                "delta_mu_J_per_mol"
            )
        if (
            self.temperature_K is None
            or not math.isfinite(self.temperature_K)
            or self.temperature_K <= 0.0
        ):
            raise ValueError(
                "finite-center potentials require finite positive temperature_K"
            )
        reduced = float(self.reduced_potential_ln)
        delta = float(self.delta_mu_J_per_mol)
        if not math.isfinite(reduced) or not math.isfinite(delta):
            raise ValueError(
                "finite-center potentials require finite reduced_potential_ln "
                "and finite delta_mu_J_per_mol"
            )
        expected_delta = GAS_CONSTANT * float(self.temperature_K) * reduced
        if not math.isclose(
            delta,
            expected_delta,
            rel_tol=0.0,
            abs_tol=1.0e-9 * max(1.0, abs(expected_delta)),
        ):
            raise ValueError(
                f"delta_mu_J_per_mol {self.delta_mu_J_per_mol} disagrees with "
                f"R T reduced_potential_ln = {expected_delta}"
            )

    def may_certify(self) -> bool:
        if self.verdict is not ChannelVerdictKind.POINT:
            return False
        return bool(self.authority)

    def as_log10_fugacity_ratio(self) -> float | None:
        """``log10(f/f0)`` for a finite-center potential, else None."""

        if self.reduced_potential_ln is None:
            return None
        return float(self.reduced_potential_ln) / math.log(10.0)


@dataclass(frozen=True)
class ReactionThermoInputs:
    """Container for activities and channel potentials (design §7.2).

    ``__post_init__`` freezes ``activities`` and ``channels`` as
    ``MappingProxyType``.  It does not compare ``state_fingerprint`` to
    each potential's ``state_fingerprint``, and it does not compare
    ``reaction_id`` to anything on the potentials.  Those fields are
    carried, not validated, in this class.
    """

    reaction_id: str | None
    state_fingerprint: str | None
    activities: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    channels: Mapping[str, GasChannelPotential] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "activities", MappingProxyType(dict(self.activities))
        )
        object.__setattr__(
            self, "channels", MappingProxyType(dict(self.channels))
        )


def is_dioxygen_formula(formula: str) -> bool:
    """Whether the whitespace-trimmed base formula before the first '(' is O2."""

    bare = formula.split("(", 1)[0].strip()
    return bare == "O2"
