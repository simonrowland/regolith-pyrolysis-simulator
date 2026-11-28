"""Frozen data-transfer objects exchanged between planner and providers.

These mirror the on-the-wire shape declared in
``docs-private/chemistry-engine-refactor-plan-2026-05-10.md`` §"Chemistry
Kernel API".  All values are immutable -- a provider must not mutate a
:class:`ProviderAccountView` it receives, and the kernel returns frozen
:class:`IntentResult` instances to its caller.

Account / species amounts are MOL.  The simulator is mol-native (see
``AGENTS.md`` invariant #1); kg conversions happen only at the legacy
projection boundary, never inside the kernel.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Optional, Protocol, get_args

from simulator.chemistry.kernel.capabilities import ChemistryIntent
from simulator.fidelity_vocabulary import (
    NON_CERTIFYING_RUNTIME_STATUSES,
    translate_legacy_token,
)
from simulator.scalar_boundary import is_declared_real_scalar


INVALID_EVAPORATION_STOICHIOMETRY_REASON = (
    "invalid_evaporation_stoichiometry"
)
INVALID_STOICHIOMETRY_BY_SPECIES_DIAGNOSTIC = "invalid_stoich_by_species"


_LEGITIMATE_BOOLEAN_CONTROL_INPUTS = frozenset(
    {
        "accumulator_enabled",
        "active_ca_condensation_route",
        "allow_partial_extent",
        "allow_unmeasured_alpha_fallback",
        "back_reduction",
        "commit_empty_transition",
        "dedicated_ca_condenser",
        "diagnostic_only",
        "force_drain_all",
        "gas_resistance_enabled",
        "kinetic_driven_above_crossover",
        "melt_resistance_enabled",
        "product_routing",
        "route_uncaptured_to_wall",
        "thermo_margin_favorable",
        "vapour_batch_flux_shadow_equal",
    }
)

_DECLARED_REAL_SCALAR_CONTROL_INPUTS = frozenset(
    {
        "T_K",
        "ambient_pressure_bar",
        "available_kg",
        "ca_condenser_temperature_C",
        "ca_shuttle_rate_fraction",
        "ca_shuttle_reserve_ca_product_fraction",
        "bleed_conductance_kg_s",
        "bleed_conductance_kg_s_per_bar",
        "carrier_stoichiometry",
        "cavern_capacity_kg",
        "char_c_mol",
        "condensed_kg",
        "current_A",
        "capture_fraction",
        "capture_mol",
        "captured_ca_mol",
        "dn_to_headspace_mol",
        "dt_hr",
        "escaped_source_kg_override",
        "extent_fraction",
        "external_o2_in_overhead_mol",
        "feed_kg",
        "feo_mol",
        "gas_temperature_K",
        "headspace_volume_m3",
        "headspace_temperature_K",
        "hold_temp_C",
        "internal_o2_capacity_mol",
        "intrinsic_fO2_log",
        "k_mix_per_hr",
        "k_relief_kg_hr_Pa",
        "liquid_fraction",
        "log_fO2",
        "melt_sio2_kg",
        "melt_density_kg_m3",
        "melt_fO2_log",
        "melt_surface_area_m2",
        "melt_surface_renewal_base_kg_s_m2_pa",
        "mol_Al_produced",
        "mol_Al_product",
        "native_fe_mol",
        "native_fe_vapor_mol",
        "o2_mol",
        "o2_per_c_mol",
        "o2_bubbler_eta_absorb_default",
        "o2_bubbler_kg_per_hr",
        "o2_bubbler_target_fO2_log",
        "objective_extent_mol",
        "oxidant_kg",
        "overhead_pressure_pa",
        "p_downstream_bar",
        "p_open_Pa",
        "p_ref_Pa",
        "p_total_bar",
        "p_total_mbar",
        "pO2_bar",
        "pO2_mbar",
        "pipe_diameter_m",
        "pressure_bar",
        "rate_kg_hr",
        "reagent_available_kg",
        "remaining_kg_hr",
        "solid_char_c_kg",
        "source_stoichiometry",
        "T_C",
        "temperature_C",
        "temperature_K",
        "thermo_margin_kj_per_mol_o2",
        "transport_extent_mol",
        "vacuum_floor_bar",
        "vessel_rating_Pa",
        "voltage_V",
        "wall_deposit_fraction",
        "wall_temperature_K",
    }
)


class RedoxStateLike(Protocol):
    """Structural redox-state contract for the layer-zero request DTO."""

    kind: str

    def log_fO2_at(self, T_K: float) -> float: ...


def _validate_control_input_real_scalars(
    data: Mapping[str, Any],
    *,
    provider_validated_fields: frozenset[str] = frozenset(),
) -> None:
    """Reject any non-real-scalar for controls the schema declares numeric.

    Named for what it does. It was `_validate_control_input_booleans`, and its
    docstring said "Reject booleans", but the predicate is
    `not is_declared_real_scalar(..., allow_numeric_str=True)` -- which rejects
    strings, sequences and every other non-numeric type, not only bools. The
    name and docstring described a narrower function than the algebra.

    "is missing" in the message is DELIBERATE and load-bearing, not loose
    wording: a value of the wrong type where a number is declared is treated as
    MISSING INPUT, this project's fail-closed category (1), which refuses rather
    than computing. tests/test_scalar_boundary_bool_poison.py pins that
    classification (`match="is missing"`).

    Scope boundary, for callers wondering why -1.0/nan/inf do NOT raise here:
    this validates TYPE. Value validity -- negative, non-finite, out-of-domain --
    belongs to the provider, which refuses those with a typed result. None is
    allowed through deliberately; absence is not a type error.
    """

    for field_name, value in (data or {}).items():
        if field_name not in _DECLARED_REAL_SCALAR_CONTROL_INPUTS:
            continue
        if field_name in provider_validated_fields:
            continue
        if value is not None and not is_declared_real_scalar(
            value,
            allow_numeric_str=True,
        ):
            # Report the type actually supplied. The old message hardcoded
            # "got boolean" for every rejection, so a string like "invalid" was
            # reported as a boolean -- a false statement about the caller's own
            # input, in the one message whose job is to tell them what they got.
            raise TypeError(
                f"control_inputs.{field_name} is missing: "
                f"expected a declared real scalar, got {type(value).__name__}"
            )


def _freeze_nested_mol(
    data: Mapping[str, Mapping[str, float]],
) -> Mapping[str, Mapping[str, float]]:
    """Return a read-only copy of an account -> species_mol mapping."""

    frozen: dict[str, Mapping[str, float]] = {}
    for account, species_mol in dict(data or {}).items():
        cleaned: dict[str, float] = {}
        for species, value in dict(species_mol or {}).items():
            if not is_declared_real_scalar(value, allow_numeric_str=True):
                raise TypeError(
                    f"amount for account {str(account)!r} species "
                    f"{str(species)!r} must be numeric"
                )
            cleaned[str(species)] = float(value)
        frozen[str(account)] = MappingProxyType(cleaned)
    return MappingProxyType(frozen)


def _validate_finite_nested_mol(
    field_name: str,
    data: Mapping[str, Mapping[str, float]],
) -> None:
    for account, species_mol in dict(data or {}).items():
        for species, value in dict(species_mol or {}).items():
            if not is_declared_real_scalar(value, allow_numeric_str=True):
                raise TypeError(
                    f"{field_name} amount for account {str(account)!r} "
                    f"species {str(species)!r} must be numeric"
                )
            amount = float(value)
            if not math.isfinite(amount):
                raise ValueError(
                    f"{field_name} amount for account {str(account)!r} "
                    f"species {str(species)!r} must be finite"
                )


def _freeze_atom_balance(data: Mapping[str, float]) -> Mapping[str, float]:
    cleaned: dict[str, float] = {}
    for element, value in dict(data or {}).items():
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise TypeError(
                f"atom_balance_proof value for element {str(element)!r} "
                "must be numeric"
            )
        cleaned[str(element)] = float(value)
    return MappingProxyType(cleaned)


def _validate_finite_atom_balance(data: Mapping[str, float]) -> None:
    for element, value in dict(data or {}).items():
        if not is_declared_real_scalar(value, allow_numeric_str=True):
            raise TypeError(
                f"atom_balance_proof value for element {str(element)!r} "
                "must be numeric"
            )
        amount = float(value)
        if not math.isfinite(amount):
            raise ValueError(
                f"atom_balance_proof value for element {str(element)!r} must be finite"
            )


def _freeze_str_any(data: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(data or {}))


@dataclass(frozen=True)
class ProviderAccountView:
    """Filtered view of the ledger a provider is allowed to see.

    Constructed by :func:`simulator.chemistry.kernel.account_filters.
    build_provider_account_view` from an :class:`AtomLedger` snapshot and
    the provider's :class:`CapabilityProfile`.  Accounts outside the
    provider's ``declared_accounts`` set NEVER appear here -- that is the
    hard invariant the account-filter test enforces.
    """

    accounts: Mapping[str, Mapping[str, float]]
    species_formula_registry: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(self, "accounts", _freeze_nested_mol(self.accounts))
        object.__setattr__(
            self,
            "species_formula_registry",
            _freeze_str_any(self.species_formula_registry),
        )


@dataclass(frozen=True)
class LedgerTransitionProposal:
    """A balanced debit / credit pair proposed -- not yet committed.

    Mirrors the on-wire shape of
    :class:`simulator.accounting.ledger.LedgerTransition` but is
    explicitly *proposed*: only :class:`ChemistryKernel.commit_batch`
    may translate it into a real :class:`LedgerTransition` and apply it
    to the ledger.  ``debits`` and ``credits`` are
    ``account -> species_mol -> amount`` dicts.  ``atom_balance_proof``
    records the net element-by-element atom count the provider asserts
    is zero; the kernel re-checks this on commit.

    ``producer_provider_id`` and ``producer_intent`` are stamped by the
    kernel after a provider returns through the dispatch path.  They are
    provenance, not credentials: :meth:`ChemistryKernel.commit_batch`
    accepts only the live proposal object the kernel stamped and bound
    to a dispatch origin.
    """

    debits: Mapping[str, Mapping[str, float]]
    credits: Mapping[str, Mapping[str, float]]
    reason: str = ""
    producer_provider_id: str = field(default="", init=False)
    producer_intent: str = field(default="", init=False)
    # Optional provider self-check: element -> claimed net credit-debit
    # mol.  :func:`validate_atom_balance` no-ops if empty; populated
    # entries are cross-checked against the kernel's computed atom
    # totals within :data:`PROOF_CROSSCHECK_TOLERANCE_MOL`.
    atom_balance_proof: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_finite_nested_mol("debits", self.debits)
        _validate_finite_nested_mol("credits", self.credits)
        _validate_finite_atom_balance(self.atom_balance_proof)
        object.__setattr__(self, "debits", _freeze_nested_mol(self.debits))
        object.__setattr__(self, "credits", _freeze_nested_mol(self.credits))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self,
            "producer_provider_id",
            str(self.producer_provider_id or ""),
        )
        object.__setattr__(
            self,
            "producer_intent",
            str(self.producer_intent or ""),
        )
        object.__setattr__(
            self,
            "atom_balance_proof",
            _freeze_atom_balance(self.atom_balance_proof),
        )

    def accounts_touched(self) -> frozenset[str]:
        """All accounts referenced on either side of the proposal."""

        return frozenset(self.debits) | frozenset(self.credits)


@dataclass(frozen=True)
class ControlAudit:
    """Requested vs applied T / P / fO2 (and any other controls).

    ``requested`` is what the request asked for; ``applied`` is what the
    engine actually used.  ``notes`` carries free-form explanations for
    intentional deviations (e.g. "P clamped to engine minimum 1e-6 bar").
    The kernel validator demands ``requested == applied`` within
    tolerance OR a non-empty ``notes`` entry.
    """

    requested: Mapping[str, Any]
    applied: Mapping[str, Any]
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "requested", _freeze_str_any(self.requested))
        object.__setattr__(self, "applied", _freeze_str_any(self.applied))
        object.__setattr__(self, "notes", tuple(str(n) for n in self.notes))


@dataclass(frozen=True)
class IntentRequest:
    """Frozen request a provider receives via :meth:`ChemistryProvider.dispatch`.

    Built by :class:`ChemistryKernel` from a ledger snapshot plus the
    caller's T / P / fO2 / control inputs.  ``account_view`` has already
    been filtered against the provider's
    :class:`CapabilityProfile.declared_accounts`.
    """

    intent: ChemistryIntent
    account_view: ProviderAccountView
    temperature_C: float
    pressure_bar: float
    fO2_log: Optional[float] = None
    fe_redox_policy: str = "intrinsic"
    control_inputs: Mapping[str, Any] = field(default_factory=dict)
    redox_state: Optional[RedoxStateLike] = None

    def __post_init__(self) -> None:
        if not isinstance(self.intent, ChemistryIntent):
            raise TypeError("IntentRequest.intent must be a ChemistryIntent")
        if not isinstance(self.account_view, ProviderAccountView):
            raise TypeError("IntentRequest.account_view must be a ProviderAccountView")
        for field_name in ("temperature_C", "pressure_bar"):
            value = getattr(self, field_name)
            if not is_declared_real_scalar(value, allow_numeric_str=True):
                raise TypeError(f"{field_name} must be numeric")
            object.__setattr__(self, field_name, float(value))
        if self.fO2_log is not None:
            if not is_declared_real_scalar(
                self.fO2_log,
                allow_numeric_str=True,
            ):
                raise TypeError("fO2_log must be numeric")
            object.__setattr__(self, "fO2_log", float(self.fO2_log))
        object.__setattr__(self, "fe_redox_policy", str(self.fe_redox_policy))
        # Electrolysis owns one typed invalid-control doctrine for these four
        # physical controls. Defer their scalar check to that provider so a
        # bool joins nan/inf/negative in the same MRE_INVALID_CONTROL_REFUSAL
        # *before* energy or transition work. The provider re-applies this
        # same `is_declared_real_scalar` predicate before any coercion; a
        # weaker `isinstance(bool)` + float() check admitted np.bool_ and
        # size-1 arrays into Faraday work.
        #
        # 028791da (RC-05) introduced this deferral. 817f5386 reverted the
        # whole refusal-doctrine pair for a condensation/overhead blast
        # radius, which restored a bare TypeError here
        # ("control_inputs.voltage_V is missing: ... got bool") that hid the
        # provider's typed refusal. TypeError is fail-closed but untyped;
        # the mandate preference (SC-170, t-451 bool-coercion) is fail-closed
        # *and* typed. Keep the TypeError for every other declared-real
        # control; do not weaken either refusal.
        provider_validated_fields = (
            frozenset({"voltage_V", "current_A", "dt_hr", "pO2_bar"})
            if self.intent is ChemistryIntent.ELECTROLYSIS_STEP
            else frozenset()
        )
        _validate_control_input_real_scalars(
            self.control_inputs,
            provider_validated_fields=provider_validated_fields,
        )
        object.__setattr__(self, "control_inputs", _freeze_str_any(self.control_inputs))


INTENT_RESULT_STATUSES = frozenset(
    {
        "ok",
        "refused",
        "not_converged",
        "out_of_domain",
        "unavailable",
        "unsupported",
        "not_attempted",
        "non_authoritative",
    }
)


class IntentResultStatusError(ValueError):
    """An :class:`IntentResult` carried an unrecognised status token."""

    def __init__(self, status: str) -> None:
        self.status = status
        self.allowed_statuses = INTENT_RESULT_STATUSES
        super().__init__(
            f"unrecognised IntentResult.status {status!r}; expected one of "
            f"{tuple(sorted(self.allowed_statuses))}"
        )


# ---------------------------------------------------------------------------
# Whole-run status precedence — ONE owner, and the order is not arbitrary.
# ---------------------------------------------------------------------------

#: Most-severe-first precedence for reducing several per-probe statuses to one
#: whole-run status.
#:
#: DERIVATION — the order follows from WHAT WAS LEARNED, not from a severity
#: ranking picked by feel, and the tie between the first two is decided by the
#: asymmetry of being wrong:
#:
#:   unavailable    the engine was not there. We learned NOTHING about the
#:                  physics of this run.
#:   out_of_domain  the engine WAS there and said this composition/temperature
#:                  lies outside its calibration. That is a physics claim.
#:   not_converged  the engine was there, attempted the solve, and failed to
#:                  converge. Also a claim, but a weaker one.
#:
#: `unavailable` must outrank `out_of_domain` because of what each causes
#: downstream. Reporting `out_of_domain` makes the optimizer prune the candidate
#: as PHYSICALLY INFEASIBLE — a permanent verdict about the recipe. Reporting
#: `unavailable` routes to retry — a verdict about the tooling. Being wrong the
#: first way permanently discards a possibly-good recipe on evidence that was
#: never gathered; being wrong the second way costs a retry. So a run that lost
#: its engine partway MUST NOT be allowed to make a physics claim about itself.
#:
#: ★ DO NOT REORDER THIS TUPLE without re-deriving the above. It previously
#: existed as three separate implementations — two in the optimizer sharing the
#: transposed order `(out_of_domain, unavailable, not_converged)`, and one in the
#: runner with the correct order. Two agreed with each other and disagreed with
#: the third, which is what happens when a rule is COPIED rather than IMPORTED.
BACKEND_STATUS_PRECEDENCE: tuple[str, ...] = (
    "unavailable",
    "out_of_domain",
    "not_converged",
)

#: The TYPE counterpart of the tuple above. The owner of a vocabulary has to own
#: BOTH representations, or a caller that needs the type has nowhere to get it
#: and restates the tokens -- which is exactly what test_backend_status_owner
#: exists to stop, and exactly what happened in simulator/core.py before this
#: alias existed. Callers that need "one of the ranked tokens" as a TYPE import
#: this; callers that need the ORDERING import the tuple.
#:
#: ★ This is deliberately NOT a lengthening of BACKEND_STATUS_PRECEDENCE. Adding
#: members there would weaken the ownership guard (it trips only on a literal
#: containing EVERY ranked token, so a longer tuple makes that subset test
#: strictly harder to satisfy) and would corrupt a derived ordering. A parallel
#: alias adds a representation without touching the ranking.
BackendStatusRanked = Literal["unavailable", "out_of_domain", "not_converged"]

#: The two representations are pinned to each other at import time. Without this
#: they are a copied rule in the sense the comment above warns about -- one could
#: be edited and the other silently left behind, which is the same drift that
#: produced the transposed-order bug. Fail at import, not at the call site.
assert get_args(BackendStatusRanked) == BACKEND_STATUS_PRECEDENCE, (
    "BackendStatusRanked and BACKEND_STATUS_PRECEDENCE have drifted: "
    f"{get_args(BackendStatusRanked)} != {BACKEND_STATUS_PRECEDENCE}"
)

#: ★ THE PARTITION THAT STOPS AN UNRANKED TOKEN LOSING TO RECENCY.
#: BACKEND_STATUS_PRECEDENCE deliberately ranks only three tokens, and that is
#: NOT a bug to be fixed by lengthening it -- the tuple above carries a derived
#: ordering, and extending it would also silently weaken
#: test_backend_status_owner's ownership guard, which flags a production literal
#: only when it contains EVERY ranked token (a longer tuple makes that subset
#: test strictly harder to trip).
#:
#: The actual defect was that anything unranked fell through to `values[-1]`,
#: so a degrading token lost to a LATER `ok` purely on position: `refused`,
#: `not_attempted`, `unsupported` and `non_authoritative` all reduced to `ok`.
#: A refused run reported success.
#:
#: Fixing that needs a PARTITION, not an ordering. Exactly one member of
#: INTENT_RESULT_STATUSES manufactures confidence; every other member
#: under-claims, and a reader who sees one knows less confidence is warranted.
#: So the rule is simply that a degrading token never loses to a flattering one,
#: which requires no judgement about the relative severity of `refused` versus
#: `unsupported` -- a judgement this module's own header rightly demands a
#: written derivation for, and which is not needed here.
#:
#: DEGRADING is derived by subtraction rather than listed, so a token added to
#: INTENT_RESULT_STATUSES is degrading by DEFAULT and cannot silently become
#: unranked. The only way to make a new token flattering is to say so here.
FLATTERING_INTENT_RESULT_STATUSES: frozenset[str] = frozenset({"ok"})

DEGRADING_INTENT_RESULT_STATUSES: frozenset[str] = (
    INTENT_RESULT_STATUSES - FLATTERING_INTENT_RESULT_STATUSES
)


def select_backend_status(statuses) -> str | None:
    """Reduce many per-probe statuses to one whole-run status.

    Returns the most severe member of :data:`BACKEND_STATUS_PRECEDENCE` present,
    else the last degrading status, else the last status seen, else ``None``
    for an empty input. Runtime-only caveats come from the fidelity vocabulary;
    unknown tokens are rejected by that vocabulary so they cannot certify.
    Callers that need "the latest" rather than "the most severe" want a
    different function — this one deliberately does not preserve ordering
    information beyond the fallback.
    """
    values = tuple(str(status) for status in statuses if status is not None)
    runtime_degrading = {
        status
        for status in values
        if translate_legacy_token("backend/status alias", status).runtime_status
        in NON_CERTIFYING_RUNTIME_STATUSES
    }
    for status in BACKEND_STATUS_PRECEDENCE:
        if status in values:
            return status
    # A recognized non-certifying token must not lose to a later flattering one.
    # Falling straight through to values[-1] made position decide, so a
    # per-probe `ok` recorded after a terminal `refused` won. See
    # DEGRADING_INTENT_RESULT_STATUSES. Runtime-only tokens use the fidelity
    # vocabulary's same certifying/non-certifying partition.
    degrading = [
        value
        for value in values
        if value in DEGRADING_INTENT_RESULT_STATUSES
        or value in runtime_degrading
    ]
    if degrading:
        return degrading[-1]
    return values[-1] if values else None


@dataclass(frozen=True)
class IntentResult:
    """Provider response to an :class:`IntentRequest`.

    ``transition`` is ``None`` for diagnostic / shadow results; only
    authoritative providers populate it.  ``diagnostic`` is free-form
    metadata for trace and UI (phases present, liquidus margin, parity
    deltas, ...).  ``status`` follows the planner-level vocabulary:
    ``ok`` / ``refused`` / ``not_converged`` / ``out_of_domain`` /
    ``unavailable`` / ``unsupported`` / ``not_attempted`` /
    ``non_authoritative``.  ``refused`` is a policy refusal: dispatch met the
    provider, but the request violates a physics/regime gate (for example,
    reductant margin <= 0).
    """

    intent: ChemistryIntent
    status: str
    transition: Optional[LedgerTransitionProposal] = None
    control_audit: Optional[ControlAudit] = None
    diagnostic: Mapping[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.intent, ChemistryIntent):
            raise TypeError("IntentResult.intent must be a ChemistryIntent")
        status = str(self.status)
        if status not in INTENT_RESULT_STATUSES:
            raise IntentResultStatusError(status)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "diagnostic", _freeze_str_any(self.diagnostic))
        object.__setattr__(self, "warnings", tuple(str(w) for w in self.warnings))
