"""Planner and kernel orchestrator.

:class:`Planner` walks the :class:`ProviderRegistry` for a single
:class:`IntentRequest`: it runs the authoritative provider and every
shadow provider for that intent.  Shadow results are captured into the
trace but their proposals are NEVER applied.

:class:`ChemistryKernel` is the top-level entry point.  It:

* builds a :class:`ProviderAccountView` from the live :class:`AtomLedger`
  (using :func:`build_provider_account_view`),
* constructs an :class:`IntentRequest`,
* dispatches it through the :class:`Planner`,
* runs the validation suite (intent authority, account filter, atom
  balance, control audit) against the authoritative result, and
* exposes the SOLE writable path into the ledger via
  :meth:`commit_batch`.

Providers see only frozen DTOs.  They never receive an ``AtomLedger``
reference.  This is the invariant covered by
``tests/chemistry/test_kernel_commit_batch.py``.
"""

from __future__ import annotations

import math
import weakref
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Optional

from simulator.accounting.exceptions import AccountingError
from simulator.accounting.ledger import (
    _C7_TERMINAL_SLAG_REWORK_CAPABILITY,
    AtomLedger,
    LedgerTransition,
)
from simulator.fe_redox import RedoxState, normalize_redox_state
from simulator.chemistry.kernel.account_filters import build_provider_account_view
from simulator.chemistry.kernel.capabilities import ChemistryIntent
from simulator.chemistry.kernel.config import (
    DEFAULT_OXYGEN_SINK_CHANNEL_MODE,
    OxygenSinkChannelMode,
    normalize_oxygen_sink_channel_mode,
)
from simulator.chemistry.kernel.dto import (
    IntentRequest,
    IntentResult,
    LedgerTransitionProposal,
    ProviderAccountView,
)
from simulator.chemistry.kernel.errors import (
    KernelError,
    ProposalRejected,
    ProviderUnavailableError,
    UnauthorizedIntentError,
)
from simulator.chemistry.kernel.provider import ChemistryProvider
from simulator.chemistry.kernel.registry import ProviderRegistry
from simulator.chemistry.kernel.validation import (
    _proposal_to_ledger_transition,
    validate_atom_balance,
    validate_control_audit,
    validate_intent_authority,
    validate_proposal_accounts,
)


def _normalized_intent_request(request: IntentRequest) -> IntentRequest:
    fO2_log, redox_state = normalize_redox_state(
        request.fO2_log,
        request.redox_state,
    )
    if fO2_log == request.fO2_log and redox_state is request.redox_state:
        return request
    return replace(request, fO2_log=fO2_log, redox_state=redox_state)


def _exact_overhead_o2_remainder_proposal(
    proposal: LedgerTransitionProposal,
    flags: tuple[Any, ...],
    available_mol: float,
) -> LedgerTransitionProposal:
    """Use the exact live remainder for a supply-limited final O2 consumer."""

    if not math.isfinite(available_mol) or available_mol < 0.0:
        return proposal
    reason = str(proposal.reason or "")
    if reason.startswith("evaporate_"):
        species = reason.removeprefix("evaporate_")
        consumer_is_evaporation = True
    elif reason.startswith("condense_"):
        species = reason.removeprefix("condense_")
        consumer_is_evaporation = False
    else:
        return proposal

    supply_flag = next(
        (
            flag
            for flag in reversed(flags)
            if (
                isinstance(flag, Mapping)
                and flag.get("code") == "overhead_o2_supply_limited"
                and float(flag.get("f", 1.0)) < 1.0
            )
        ),
        None,
    )
    if not isinstance(supply_flag, Mapping):
        return proposal
    try:
        draw_available_mol = float(supply_flag["available_mol"])
        rows = tuple(supply_flag.get("consumers") or ())
        matching_reserved_mol = math.fsum(
            float(row["reserved_mol"])
            for row in rows
            if (
                isinstance(row, Mapping)
                and str(row.get("species") or "") == species
                and (
                    (row.get("consumer") == "oxidative_evaporation")
                    == consumer_is_evaporation
                )
            )
        )
        o2_debit_mol = float(
            proposal.debits.get("process.overhead_gas", {}).get("O2", 0.0)
        )
        o2_credit_mol = float(
            proposal.credits.get("process.overhead_gas", {}).get("O2", 0.0)
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return proposal

    net_o2_debit_mol = o2_debit_mol - o2_credit_mol
    if (
        not math.isfinite(draw_available_mol)
        or draw_available_mol <= 0.0
        or not math.isfinite(matching_reserved_mol)
        or matching_reserved_mol <= 0.0
        or not math.isfinite(net_o2_debit_mol)
        or net_o2_debit_mol <= 0.0
    ):
        return proposal

    # Premise: the fsum reservation assigns the final consumer the live
    # remainder, while earlier ledger commits subtract sequentially. The
    # captured two-consumer cases differed by 0.3 ulp(A); four ulps of A
    # covers that arithmetic residue. A 1e-12*A overdraw is thousands of
    # ulps larger, and the adjustment is allowed only when this proposal also
    # matches its named consumer's reserved debit.
    remainder_bound_mol = 4.0 * math.ulp(draw_available_mol)
    if (
        abs(net_o2_debit_mol - matching_reserved_mol) > remainder_bound_mol
        or abs(available_mol - matching_reserved_mol) > remainder_bound_mol
        or net_o2_debit_mol == available_mol
    ):
        return proposal

    def scaled_side(side: Mapping[str, Mapping[str, float]]):
        return {
            account: {
                species_name: (
                    float(amount) / net_o2_debit_mol
                ) * available_mol
                for species_name, amount in amounts.items()
            }
            for account, amounts in side.items()
        }

    # Divide each leg by the net O2 debit before multiplying by the live
    # remainder. With no overhead O2 credit, the O2 leg is (net/net)*remainder
    # and lands on that balance exactly; exact dyadic product/debit ratios also
    # preserve atom closure. Multiplying by (remainder/net) can miss by 1 ulp.
    return LedgerTransitionProposal(
        debits=scaled_side(proposal.debits),
        credits=scaled_side(proposal.credits),
        reason=proposal.reason,
        atom_balance_proof={
            element: (float(amount) / net_o2_debit_mol) * available_mol
            for element, amount in proposal.atom_balance_proof.items()
        },
    )


class Planner:
    """Routes a single :class:`IntentRequest` to authoritative + shadows."""

    #: Cap on retained shadow-trace entries; the buffer drops the oldest
    #: record once this is exceeded.  The kernel is instantiated once per
    #: simulator and reused across an entire campaign / loop, so an
    #: unbounded list would leak memory.  Tune via
    #: :meth:`set_shadow_trace_cap`.
    DEFAULT_SHADOW_TRACE_CAP: int = 10_000

    def __init__(self, registry: ProviderRegistry) -> None:
        self._registry = registry
        self._shadow_trace: list[dict[str, Any]] = []
        self._shadow_trace_cap: int = Planner.DEFAULT_SHADOW_TRACE_CAP

    @property
    def registry(self) -> ProviderRegistry:
        return self._registry

    @property
    def shadow_trace(self) -> tuple[dict[str, Any], ...]:
        """Tuple of ``{provider_id, intent, result}`` records.

        Populated by every call to :meth:`dispatch`; only shadow
        provider results are recorded here -- the authoritative result
        is the return value.  Capped at
        :attr:`DEFAULT_SHADOW_TRACE_CAP` entries; older records are
        dropped FIFO when the cap is exceeded.  Call
        :meth:`clear_shadow_trace` to reset, e.g. between batches.
        """

        return tuple(self._shadow_trace)

    @property
    def shadow_trace_cap(self) -> int:
        return self._shadow_trace_cap

    def set_shadow_trace_cap(self, cap: int) -> None:
        """Configure the ring-buffer cap; ``0`` disables retention."""

        if int(cap) < 0:
            raise ValueError("shadow_trace_cap must be non-negative")
        self._shadow_trace_cap = int(cap)
        if len(self._shadow_trace) > self._shadow_trace_cap:
            # Trim from the front so the most recent records survive.
            overflow = len(self._shadow_trace) - self._shadow_trace_cap
            del self._shadow_trace[:overflow]

    def clear_shadow_trace(self) -> None:
        """Drop every retained shadow-trace entry.

        Called from :meth:`PyrolysisSimulator.load_batch` so per-batch
        diagnostics start clean and the kernel does not accumulate
        unbounded state across long-running web sessions or
        ``\\goal``-driven loops.
        """

        self._shadow_trace.clear()

    @staticmethod
    def _safe_exception_repr(exc: BaseException) -> str:
        try:
            return repr(exc)
        except BaseException:  # noqa: BLE001 -- diagnostics cannot replace failure
            return "<exception repr unavailable>"

    def dispatch(self, request: IntentRequest) -> IntentResult:
        """Run the authoritative + shadow providers for ``request``.

        Returns the authoritative provider's :class:`IntentResult`.
        Shadow results are appended to :attr:`shadow_trace` for the
        caller (typically :class:`ChemistryKernel`) to surface.

        After the authoritative dispatch completes, each shadow that
        exposes a :meth:`parity_compare` method is given a chance to
        compare its result against the authoritative one.  When a
        parity comparator reports disagreement, a ``parity_warning``
        record is appended to :attr:`shadow_trace` (in addition to the
        per-shadow result record).  Disagreement is NEVER a
        :class:`KernelError` -- the shadow's only job is to flag
        suspicion, not to block dispatch.  Goal #9
        ``MAGEMIN-SHADOW-PARITY`` binds this contract.

        Raises:
            ProviderUnavailableError: No authoritative provider is
                registered for ``request.intent``.
        """

        request = _normalized_intent_request(request)
        authoritative = self._registry.authoritative_for(request.intent)
        if authoritative is None:
            raise ProviderUnavailableError(
                f"no authoritative provider registered for intent {request.intent.value!r}"
            )
        authoritative_request = request
        if not authoritative.capability_profile().consumes_fO2:
            authoritative_request = replace(
                request,
                fO2_log=None,
                redox_state=None,
            )

        shadows = self._registry.shadows_for(request.intent)
        shadow_results: list[tuple[ChemistryProvider, str, IntentResult]] = []
        for shadow in shadows:
            provider_id = f"<{type(shadow).__name__}>"
            try:
                profile = shadow.capability_profile()
                provider_id = profile.provider_id
                shadow_request = IntentRequest(
                    intent=request.intent,
                    account_view=ProviderAccountView(
                        accounts={
                            account: species_mol
                            for account, species_mol in request.account_view.accounts.items()
                            if account in profile.declared_accounts
                        },
                        species_formula_registry=(
                            request.account_view.species_formula_registry
                        ),
                    ),
                    temperature_C=request.temperature_C,
                    pressure_bar=request.pressure_bar,
                    fO2_log=(
                        request.fO2_log if profile.consumes_fO2 else None
                    ),
                    redox_state=(
                        request.redox_state if profile.consumes_fO2 else None
                    ),
                    fe_redox_policy=request.fe_redox_policy,
                    control_inputs=request.control_inputs,
                )
                shadow_result = shadow.dispatch(shadow_request)
            except Exception as exc:  # noqa: BLE001 -- never block dispatch
                error_record: dict[str, Any] = {
                    "event": "shadow_error",
                    "provider_id": provider_id,
                    "intent": request.intent.value,
                    "error": self._safe_exception_repr(exc),
                }
                diagnostic = getattr(exc, "diagnostic", None)
                if isinstance(diagnostic, Mapping):
                    error_record["result"] = {
                        "status": getattr(exc, "status", None),
                        "diagnostic": dict(diagnostic),
                    }
                self._append_shadow_trace(error_record)
                continue
            shadow_results.append((shadow, provider_id, shadow_result))
            self._append_shadow_trace(
                {
                    "event": "shadow_dispatch",
                    "provider_id": provider_id,
                    "intent": request.intent.value,
                    "result": shadow_result,
                }
            )
            # Shadow proposals NEVER apply.  We don't even pass them
            # along.  If the shadow accidentally tried to set a
            # transition, that data is captured here for parity
            # logging but the kernel will reject it on its own commit
            # path because the shadow isn't registered as
            # authoritative.

        authoritative_result = authoritative.dispatch(authoritative_request)

        # Parity pass: each shadow that exposes ``parity_compare`` gets
        # to weigh its result against the authoritative one.  The
        # comparator returns a per-provider report; only disagreement
        # produces a ``parity_warning`` event in the trace.  Goal #9
        # forbids silent averaging -- both numbers stay visible on the
        # warning record.
        for shadow, provider_id, shadow_result in shadow_results:
            try:
                comparator = getattr(shadow, "parity_compare", None)
                if not callable(comparator):
                    continue
                report = comparator(authoritative_result, shadow_result)
                if report is None:
                    continue
                if getattr(report, "agreement", True):
                    continue
                warning_record = self._build_parity_warning_record(
                    provider_id=provider_id,
                    intent=request.intent,
                    report=report,
                    authoritative_result=authoritative_result,
                    shadow_result=shadow_result,
                )
            except Exception as exc:  # noqa: BLE001 -- never block dispatch
                self._append_shadow_trace(
                    {
                        "event": "parity_error",
                        "provider_id": provider_id,
                        "intent": request.intent.value,
                        "error": self._safe_exception_repr(exc),
                    }
                )
                continue
            self._append_shadow_trace(warning_record)

        return authoritative_result

    def _dispatch_authoritative_only(self, request: IntentRequest) -> IntentResult:
        """Dispatch and validate the authoritative provider without shadows.

        High-frequency read-only evaluations may consume only the
        authoritative result. Their caller opts into this internal path when
        diagnostic shadows would repeat expensive work without affecting the
        consumed value.
        """

        request = _normalized_intent_request(request)
        authoritative = self._registry.authoritative_for(request.intent)
        if authoritative is None:
            raise ProviderUnavailableError(
                f"no authoritative provider registered for intent {request.intent.value!r}"
            )
        if not authoritative.capability_profile().consumes_fO2:
            request = replace(request, fO2_log=None, redox_state=None)
        return authoritative.dispatch(request)

    def _append_shadow_trace(self, record: dict[str, Any]) -> None:
        if self._shadow_trace_cap == 0:
            return
        self._shadow_trace.append(record)
        if len(self._shadow_trace) > self._shadow_trace_cap:
            # FIFO drop of the oldest record.
            del self._shadow_trace[0]

    @staticmethod
    def _build_parity_warning_record(
        *,
        provider_id: str,
        intent: ChemistryIntent,
        report: Any,
        authoritative_result: IntentResult,
        shadow_result: IntentResult,
    ) -> dict[str, Any]:
        """Project a parity report into a trace event.

        The record schema is stable: trace consumers (debug UI, parity
        tests) pin on these keys.  Goal #9 binds the wording (``event ==
        'parity_warning'``).  The authoritative and shadow numbers are
        both retained verbatim so silent averaging is impossible: any
        disagreement is auditable from the trace alone.
        """

        auth_diag = dict(getattr(authoritative_result, "diagnostic", {}) or {})
        shadow_diag = dict(getattr(shadow_result, "diagnostic", {}) or {})

        warnings_tuple = tuple(getattr(report, "warnings", ()) or ())

        return {
            "event": "parity_warning",
            "provider_id": provider_id,
            "intent": intent.value,
            "agreement": False,
            "liquidus_T_delta_K": getattr(report, "liquidus_T_delta_K", None),
            "mode_pct_max_delta": getattr(report, "mode_pct_max_delta", None),
            "phases_only_in_authoritative": tuple(
                getattr(report, "phases_only_in_authoritative", ()) or ()
            ),
            "phases_only_in_shadow": tuple(
                getattr(report, "phases_only_in_shadow", ()) or ()
            ),
            "warnings": warnings_tuple,
            "authoritative_liquidus_T_K": auth_diag.get("liquidus_T_K"),
            "shadow_liquidus_T_K": shadow_diag.get("liquidus_T_K"),
            "authoritative_status": getattr(authoritative_result, "status", None),
            "shadow_status": getattr(shadow_result, "status", None),
        }


class ChemistryKernel:
    """Top-level kernel: filters, dispatches, validates, commits.

    The kernel owns the only writable paths into the
    :class:`AtomLedger` -- :meth:`commit_batch` (provider proposals) and
    :meth:`commit_validated_transition` (pre-built backend transitions,
    run through the same authority/account/atom-balance gates).  Providers receive
    only :class:`IntentRequest` instances (whose
    :class:`ProviderAccountView` is already filtered), and may return
    :class:`IntentResult` instances; they have no way to reach the
    ledger directly.
    """

    def __init__(
        self,
        ledger: AtomLedger,
        registry: ProviderRegistry,
        species_formula_registry: Mapping[str, Any],
        *,
        allow_fallback_intents: Optional[frozenset[ChemistryIntent]] = None,
        oxygen_sink_channel_mode: OxygenSinkChannelMode | str = (
            DEFAULT_OXYGEN_SINK_CHANNEL_MODE
        ),
    ) -> None:
        self._ledger = ledger
        self._registry = registry
        self._species_formula_registry = dict(species_formula_registry or {})
        self._planner = Planner(registry)
        # Set of intents the kernel is allowed to retry against the
        # registered fallback provider when the authoritative provider
        # raises :class:`ProviderUnavailableError`.  Goal #10
        # ``VAPOROCK-AUTHORITY-PROMOTION`` is a historical name only: silent
        # fallback is forbidden, so the kernel only consults the
        # fallback when the caller has explicitly opted in for the
        # intent (typically via a per-intent simulator config flag like
        # ``allow_fallback_vapor``).
        self._allow_fallback_intents: frozenset[ChemistryIntent] = frozenset(
            allow_fallback_intents or ()
        )
        self._proposal_origins: dict[
            int,
            tuple[
                weakref.ReferenceType[LedgerTransitionProposal],
                ChemistryProvider,
                ChemistryIntent,
            ],
        ] = {}
        self._oxygen_sink_channel_mode = normalize_oxygen_sink_channel_mode(
            oxygen_sink_channel_mode
        )

    @property
    def planner(self) -> Planner:
        return self._planner

    @property
    def registry(self) -> ProviderRegistry:
        return self._registry

    @property
    def species_formula_registry(self) -> Mapping[str, Any]:
        return dict(self._species_formula_registry)

    @property
    def allow_fallback_intents(self) -> frozenset[ChemistryIntent]:
        """Intents the kernel may retry against the registered fallback."""

        return self._allow_fallback_intents

    @property
    def oxygen_sink_channel_mode(self) -> OxygenSinkChannelMode:
        return self._oxygen_sink_channel_mode

    def clear_shadow_trace(self) -> None:
        """Pass-through to :meth:`Planner.clear_shadow_trace`."""

        self._planner.clear_shadow_trace()

    def _remember_proposal_origin(
        self,
        proposal: LedgerTransitionProposal,
        provider: ChemistryProvider,
        intent: ChemistryIntent,
    ) -> None:
        dead = [
            key
            for key, (proposal_ref, _, _) in self._proposal_origins.items()
            if proposal_ref() is None
        ]
        for key in dead:
            self._proposal_origins.pop(key, None)
        proposal_id = id(proposal)
        kernel_ref = weakref.ref(self)

        def forget_origin(_: weakref.ReferenceType[LedgerTransitionProposal]) -> None:
            kernel = kernel_ref()
            if kernel is not None:
                kernel._proposal_origins.pop(proposal_id, None)

        self._proposal_origins[proposal_id] = (
            weakref.ref(proposal, forget_origin),
            provider,
            intent,
        )

    def _stamp_proposal_origin(
        self,
        proposal: LedgerTransitionProposal,
        provider: ChemistryProvider,
        intent: ChemistryIntent,
    ) -> LedgerTransitionProposal:
        profile = provider.capability_profile()
        stamped = LedgerTransitionProposal(
            debits=proposal.debits,
            credits=proposal.credits,
            reason=proposal.reason,
            atom_balance_proof=proposal.atom_balance_proof,
        )
        object.__setattr__(stamped, "producer_provider_id", profile.provider_id)
        object.__setattr__(stamped, "producer_intent", intent.value)
        return stamped

    def _bound_provider_for_commit(
        self,
        intent: ChemistryIntent,
        proposal: LedgerTransitionProposal,
    ) -> ChemistryProvider:
        entry = self._proposal_origins.get(id(proposal))
        if entry is None:
            raise UnauthorizedIntentError(
                "proposal was not produced by this kernel dispatch path; "
                "commit_batch accepts only live dispatch-bound proposals"
            )
        proposal_ref, provider, dispatched_intent = entry
        if proposal_ref() is not proposal:
            self._proposal_origins.pop(id(proposal), None)
            raise UnauthorizedIntentError(
                "proposal dispatch origin expired before commit"
            )
        if dispatched_intent != intent:
            raise UnauthorizedIntentError(
                f"proposal was dispatched for intent {dispatched_intent.value!r}, "
                f"not {intent.value!r}"
            )
        if proposal.producer_intent != intent.value:
            raise UnauthorizedIntentError(
                f"proposal provenance names intent {proposal.producer_intent!r}, "
                f"not {intent.value!r}"
            )
        provider_id = str(proposal.producer_provider_id or "")
        if not provider_id:
            raise UnauthorizedIntentError(
                "dispatch-bound proposal is missing producer_provider_id"
            )
        bound_provider_id = provider.capability_profile().provider_id
        if provider_id != bound_provider_id:
            raise UnauthorizedIntentError(
                f"proposal provenance names provider {provider_id!r}, "
                f"but dispatch origin was {bound_provider_id!r}"
            )

        authoritative = self._registry.authoritative_for(intent)
        if authoritative is provider:
            return provider
        fallback = self._registry.fallback_for(intent)
        if (
            intent in self._allow_fallback_intents
            and fallback is provider
        ):
            return provider
        raise ProviderUnavailableError(
            f"proposal origin provider {provider_id!r} "
            f"is no longer registered for intent {intent.value!r}"
        )

    def dispatch(
        self,
        intent: ChemistryIntent,
        *,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float] = None,
        redox_state: RedoxState | None = None,
        fe_redox_policy: str = "intrinsic",
        control_inputs: Optional[Mapping[str, Any]] = None,
        declared_accounts: Optional[frozenset[str]] = None,
        account_mol_overrides: Optional[Mapping[str, Mapping[str, float]]] = None,
    ) -> IntentResult:
        """Orchestrate one chemistry intent end-to-end.

        Args:
            intent: The :class:`ChemistryIntent` to dispatch.
            temperature_C, pressure_bar, fO2_log: Engine controls.
            control_inputs: Extra control payload routed through to the
                provider unchanged.
            declared_accounts: Override the authoritative provider's
                declared-accounts set; defaults to whatever the
                authoritative provider declares in its
                :class:`CapabilityProfile`.

        Returns the authoritative provider's :class:`IntentResult`
        AFTER it has passed every kernel validator.  If the
        authoritative provider raises
        :class:`ProviderUnavailableError`, returns ``status='unavailable'``,
        or is absent AND ``intent`` is in :attr:`allow_fallback_intents`
        AND a fallback is registered, the dispatch is retried against the
        fallback provider; the fallback result records the selected provider,
        requested provider, and fallback reason in its diagnostic.

        Raises:
            ProviderUnavailableError: No authoritative provider for
                ``intent``, or the authoritative provider raised
                ``ProviderUnavailableError`` and either no fallback is
                registered or the caller did not opt into fallback for
                this intent.
            UnauthorizedIntentError, AccountFilterViolation,
            AtomBalanceError, ControlAuditMismatch: One of the
            validators rejected the authoritative result.
        """

        fO2_log, redox_state = normalize_redox_state(fO2_log, redox_state)
        provider = self._registry.authoritative_for(intent)
        if provider is None:
            fallback = self._registry.fallback_for(intent)
            if fallback is None or intent not in self._allow_fallback_intents:
                raise ProviderUnavailableError(
                    f"no authoritative provider registered for intent {intent.value!r}"
                )
            if (intent == ChemistryIntent.GATE_LIQUID_FRACTION
                    and self._registry.gate_provider_order):
                return self._dispatch_gate_provider_order(
                    temperature_C=temperature_C, pressure_bar=pressure_bar,
                    fO2_log=fO2_log, redox_state=redox_state,
                    fe_redox_policy=fe_redox_policy, control_inputs=control_inputs,
                    declared_accounts=declared_accounts,
                    account_mol_overrides=account_mol_overrides,
                )
            return self._dispatch_through_provider(
                intent,
                fallback,
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                redox_state=redox_state,
                fe_redox_policy=fe_redox_policy,
                control_inputs=control_inputs,
                declared_accounts=declared_accounts,
                account_mol_overrides=account_mol_overrides,
                role="fallback",
                fallback_requested_provider_id=None,
                fallback_reason="no_authoritative_provider",
            )

        try:
            result = self._dispatch_through_provider(
                intent,
                provider,
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                redox_state=redox_state,
                fe_redox_policy=fe_redox_policy,
                control_inputs=control_inputs,
                declared_accounts=declared_accounts,
                account_mol_overrides=account_mol_overrides,
                role="authoritative",
            )
            if str(result.status) != "unavailable":
                return result
            fallback = self._registry.fallback_for(intent)
            if fallback is None or intent not in self._allow_fallback_intents:
                return result
            return self._dispatch_through_provider(
                intent,
                fallback,
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                redox_state=redox_state,
                fe_redox_policy=fe_redox_policy,
                control_inputs=control_inputs,
                declared_accounts=declared_accounts,
                account_mol_overrides=account_mol_overrides,
                role="fallback",
                fallback_requested_provider_id=(
                    provider.capability_profile().provider_id
                ),
                fallback_reason="authoritative_status_unavailable",
            )
        except ProviderUnavailableError:
            # Goal #10 ``VAPOROCK-AUTHORITY-PROMOTION`` historical name:
            # fallback without silent downgrade. The kernel only consults the
            # registered fallback when the caller opted in for THIS
            # intent.  Otherwise re-raise -- the contract is loud
            # failure, not a quiet downgrade.
            fallback = self._registry.fallback_for(intent)
            if fallback is None or intent not in self._allow_fallback_intents:
                raise
            return self._dispatch_through_provider(
                intent,
                fallback,
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                redox_state=redox_state,
                fe_redox_policy=fe_redox_policy,
                control_inputs=control_inputs,
                declared_accounts=declared_accounts,
                account_mol_overrides=account_mol_overrides,
                role="fallback",
                fallback_requested_provider_id=(
                    provider.capability_profile().provider_id
                ),
                fallback_reason="authoritative_provider_unavailable_error",
            )

    def _dispatch_gate_provider_order(self, **controls) -> IntentResult:
        from simulator.melt_backend.liquidus import LiquidusSampleError
        from simulator.engine_pool import EngineWorkerTimeout
        from simulator.reduced_real_determinism import (
            failed_provider_attempt_is_environment,
            gate_curve_provider_diagnostic_reasons,
            gate_curve_provider_has_terminal_input,
        )

        attempts = []
        order = self._registry.gate_provider_order
        primary_result = None
        for provider in order:
            try:
                result = self._dispatch_through_provider(
                    ChemistryIntent.GATE_LIQUID_FRACTION, provider,
                    role='fallback', fallback_reason='no_authoritative_provider',
                    **controls,
                )
            except (ProviderUnavailableError, LiquidusSampleError, EngineWorkerTimeout) as exc:
                diagnostic = dict(getattr(exc, 'diagnostics', {}) or {})
                diagnostic.update(exception_class=type(exc).__name__, exception_message=str(exc))
                if isinstance(exc, EngineWorkerTimeout):
                    diagnostic['reason'] = 'engine_worker_timeout'
                result = IntentResult(
                    intent=ChemistryIntent.GATE_LIQUID_FRACTION,
                    status=str(getattr(exc, 'status', 'unavailable')),
                    diagnostic=diagnostic, warnings=tuple(getattr(exc, 'warnings', ()) or ()),
                )
            if primary_result is None:
                primary_result = result
            diagnostic = dict(result.diagnostic or {})
            if result.status == 'ok':
                break
            reasons = gate_curve_provider_diagnostic_reasons(diagnostic)
            attempt_record = {
                'provider': provider.capability_profile().provider_id,
                'status': result.status,
                'reason': '; '.join(reasons) or '; '.join(result.warnings) or result.status,
                'diagnostic': diagnostic,
            }
            # The payload keeps the timeout. Digests drop attempts with this flag.
            if failed_provider_attempt_is_environment(attempt_record):
                attempt_record['disposition'] = 'environment'
            attempts.append(attempt_record)
            # Missing/invalid controls remain typed terminal failures.
            if gate_curve_provider_has_terminal_input(reasons):
                break
        if attempts:
            # Exhausting the alternate must preserve d-298/d-299's original
            # primary failure classification, including timeout retries.
            if result.status != 'ok':
                result = primary_result
                diagnostic = dict(result.diagnostic or {})
            diagnostic['gate_provider_step_down'] = {
                'requested_provider_order': [p.capability_profile().provider_id for p in order],
                'failed_providers': attempts,
                'realized_provider': (provider.capability_profile().provider_id
                                      if result.status == 'ok' else None),
            }
            result = replace(result, diagnostic=diagnostic)
        return result

    def _dispatch_authoritative_without_shadows(
        self,
        intent: ChemistryIntent,
        *,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float] = None,
        redox_state: RedoxState | None = None,
        fe_redox_policy: str = "intrinsic",
        control_inputs: Optional[Mapping[str, Any]] = None,
        declared_accounts: Optional[frozenset[str]] = None,
        account_mol_overrides: Optional[Mapping[str, Mapping[str, float]]] = None,
    ) -> IntentResult:
        """Run an authoritative read-only dispatch without diagnostic shadows."""

        fO2_log, redox_state = normalize_redox_state(fO2_log, redox_state)
        provider = self._registry.authoritative_for(intent)
        if provider is None:
            raise ProviderUnavailableError(
                f"no authoritative provider registered for intent {intent.value!r}"
            )
        return self._dispatch_through_provider(
            intent,
            provider,
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            redox_state=redox_state,
            fe_redox_policy=fe_redox_policy,
            control_inputs=control_inputs,
            declared_accounts=declared_accounts,
            account_mol_overrides=account_mol_overrides,
            role="authoritative_without_shadows",
        )

    def _dispatch_through_provider(
        self,
        intent: ChemistryIntent,
        provider: ChemistryProvider,
        *,
        temperature_C: float,
        pressure_bar: float,
        fO2_log: Optional[float],
        redox_state: RedoxState | None = None,
        fe_redox_policy: str,
        control_inputs: Optional[Mapping[str, Any]],
        declared_accounts: Optional[frozenset[str]],
        account_mol_overrides: Optional[Mapping[str, Mapping[str, float]]],
        role: str,
        fallback_requested_provider_id: str | None = None,
        fallback_reason: str | None = None,
    ) -> IntentResult:
        """Build the IntentRequest, dispatch, and validate.

        Shared implementation between the authoritative path and the
        fallback retry path.  ``role`` is ``"authoritative"`` or
        ``"fallback"``; it controls which planner call is made
        (authoritative path runs the full shadow + parity sweep;
        fallback runs a bare ``provider.dispatch`` because the planner's
        shadow trace was already populated by the authoritative attempt
        that raised) and is surfaced as a diagnostic key so trace
        consumers can tell which slot answered.
        """

        fO2_log, redox_state = normalize_redox_state(fO2_log, redox_state)
        profile = provider.capability_profile()
        if not profile.can_dispatch(intent):
            raise UnauthorizedIntentError(
                f"provider {profile.provider_id!r} no longer declares dispatch "
                f"capability for intent {intent.value!r}"
            )
        if not profile.consumes_fO2:
            fO2_log = None
            redox_state = None
        if declared_accounts is None:
            declared_accounts = profile.declared_accounts
        else:
            declared_accounts = frozenset(declared_accounts).intersection(
                profile.declared_accounts
            )
        declared_accounts = frozenset(declared_accounts or ())

        account_view = build_provider_account_view(
            self._ledger,
            declared_accounts,
            self._species_formula_registry,
            account_mol_overrides=account_mol_overrides,
        )
        request = IntentRequest(
            intent=intent,
            account_view=account_view,
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log if profile.consumes_fO2 else None,
            redox_state=redox_state if profile.consumes_fO2 else None,
            fe_redox_policy=fe_redox_policy,
            control_inputs=control_inputs or {},
        )
        if role == "authoritative":
            result = self._planner.dispatch(request)
        elif role == "authoritative_without_shadows":
            result = self._planner._dispatch_authoritative_only(request)
        else:
            # Fallback path -- bypass the planner's authoritative dispatch
            # (which would re-raise ``ProviderUnavailableError``) and call
            # the fallback provider directly.  Shadows are not re-run on
            # the fallback retry: the authoritative attempt already
            # appended their per-provider records to the trace before it
            # raised, and re-running them against the fallback would
            # pollute the trace with parity records the planner never
            # had a chance to produce in the first place.
            result = provider.dispatch(request)

        if result.intent != intent:
            raise KernelError(
                f"provider {profile.provider_id!r} returned intent "
                f"{result.intent.value!r} for request {intent.value!r}"
            )

        if result.transition is not None:
            if str(result.status) != "ok":
                raise KernelError(
                    f"provider {profile.provider_id!r} returned a transition "
                    f"with non-committable status {result.status!r}"
                )
            validate_intent_authority(intent, profile)
            validate_proposal_accounts(result.transition, declared_accounts)
            validate_atom_balance(result.transition, self._species_formula_registry)
        if result.control_audit is not None:
            validate_control_audit(result.control_audit, request)
        if result.transition is not None:
            stamped_transition = self._stamp_proposal_origin(
                result.transition, provider, intent
            )
            result = IntentResult(
                intent=result.intent,
                status=result.status,
                transition=stamped_transition,
                control_audit=result.control_audit,
                diagnostic=result.diagnostic,
                warnings=result.warnings,
            )
            self._remember_proposal_origin(stamped_transition, provider, intent)

        # Tag the result so a trace consumer can tell whether the
        # authoritative or the fallback provider answered.  The kernel
        # adds the marker only on the fallback path -- a successful
        # authoritative dispatch returns the provider's result
        # unchanged so the existing test suite's diagnostic-equality
        # assertions do not need a per-intent waiver.
        if role == "fallback":
            tagged_diagnostic = dict(result.diagnostic or {})
            tagged_diagnostic["kernel_fallback_used"] = (
                profile.provider_id
            )
            tagged_diagnostic["kernel_fallback_requested_provider"] = (
                fallback_requested_provider_id or "none"
            )
            tagged_diagnostic["kernel_fallback_reason"] = fallback_reason
            result = IntentResult(
                intent=result.intent,
                status=result.status,
                transition=result.transition,
                control_audit=result.control_audit,
                diagnostic=tagged_diagnostic,
                warnings=result.warnings,
            )
        return result

    def commit_batch(
        self,
        intent: ChemistryIntent,
        proposal: LedgerTransitionProposal,
        *,
        transition_source: str = "",
        transition_meta: Mapping[str, Any] | None = None,
    ) -> LedgerTransition:
        """Apply ``proposal`` to the ledger -- the ONLY writable path.

        Re-runs the full pre-commit validator stack against the current
        registry (defence in depth: the proposal DTO is in the public
        surface, but a replay harness, shadow tool, or caller-forged DTO
        may not borrow a registry slot -- atom balance alone is not
        enough gate).  In order:

        1. :func:`validate_intent_authority` -- a proposal returned by
           :meth:`dispatch` is re-bound to the registered provider that
           produced it (including an explicitly enabled fallback).  Any
           proposal not returned by this kernel's live dispatch path is
           refused before account, atom, or ledger mutation checks.  The
           selected provider must still declare the intent in its
           ``ledger_transition_authority_for`` set.
        2. :func:`validate_proposal_accounts` -- every account touched
           must be in the selected provider's
           :attr:`CapabilityProfile.declared_accounts`.
        3. :func:`validate_atom_balance` -- conservation gate.

        Translates the validated proposal into a canonical
        :class:`LedgerTransition` and applies it via
        :meth:`AtomLedger.apply`.

        Args:
            intent: The :class:`ChemistryIntent` this proposal was produced
                for. Re-validation checks the bound dispatch provider;
                off-path, mismatched, or unauthoritative proposals raise
                :class:`ProviderUnavailableError` /
                :class:`UnauthorizedIntentError`.
            proposal: The :class:`LedgerTransitionProposal` to commit.
            transition_source: Optional source label copied onto every
                committed material lot.
            transition_meta: Optional audit metadata copied onto every
                committed material lot.

        Returns the applied :class:`LedgerTransition` so callers can
        record it in their trace.  Raises :class:`ProposalRejected` on
        any pre-commit failure other than the kernel's own invariant
        violations (which surface as their original
        :class:`KernelError` subclasses).
        """

        provider = self._bound_provider_for_commit(intent, proposal)
        proposal_was_dispatched = True
        profile = provider.capability_profile()
        # Re-check intent authority + account-filter at commit time so an
        # shadow/off-path proposal cannot borrow a registry slot and a bound
        # proposal cannot outlive its provider's current capability.
        validate_intent_authority(intent, profile)
        validate_proposal_accounts(proposal, profile.declared_accounts)

        validate_atom_balance(proposal, self._species_formula_registry)

        committed_meta = dict(transition_meta or {})
        flags = committed_meta.get("flags", ())
        if isinstance(flags, Mapping):
            flags = (flags,)
        else:
            flags = tuple(flags or ())
        available_mol = float(
            self._ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)
        )
        adjusted_proposal = _exact_overhead_o2_remainder_proposal(
            proposal,
            flags,
            available_mol,
        )
        if adjusted_proposal is not proposal:
            validate_atom_balance(
                adjusted_proposal,
                self._species_formula_registry,
            )
        transition = _proposal_to_ledger_transition(
            adjusted_proposal,
            self._species_formula_registry,
            lot_source=transition_source,
            lot_meta=committed_meta,
        )
        try:
            terminal_debit_capability = (
                _C7_TERMINAL_SLAG_REWORK_CAPABILITY
                if proposal_was_dispatched
                and intent == ChemistryIntent.CA_ALUMINOTHERMIC_STEP
                else None
            )
            applied = self._ledger.apply(
                transition,
                _terminal_debit_capability=terminal_debit_capability,
            )
        except AccountingError as exc:
            raise ProposalRejected(str(exc)) from exc
        return applied

    def _transition_lots_to_proposal_accounts(
        self,
        lots: tuple[Any, ...],
    ) -> dict[str, dict[str, float]]:
        by_account: dict[str, dict[str, float]] = {}
        for lot in lots:
            account_totals = by_account.setdefault(lot.account, {})
            for species, moles in lot.species_moles_for(
                self._species_formula_registry
            ).items():
                account_totals[species] = (
                    account_totals.get(species, 0.0) + moles
                )
        return by_account

    def commit_validated_transition(
        self,
        intent: ChemistryIntent,
        transition: LedgerTransition,
    ) -> LedgerTransition:
        """Validate and apply an already-materialized ledger transition.

        This is the narrow legacy-backend chokepoint: it runs the same
        authority, declared-account, and atom-balance gates as
        :meth:`commit_batch`, then applies the original transition inside
        the kernel so lot source/meta/reason stay byte-identical to the
        backend output.
        """

        proposal = LedgerTransitionProposal(
            debits=self._transition_lots_to_proposal_accounts(transition.debits),
            credits=self._transition_lots_to_proposal_accounts(transition.credits),
            reason=transition.name,
        )
        provider = self._registry.authoritative_for(intent)
        if provider is None:
            raise ProviderUnavailableError(
                f"no authoritative provider registered for intent "
                f"{intent.value!r}; cannot commit transition"
            )
        profile = provider.capability_profile()
        validate_intent_authority(intent, profile)
        validate_proposal_accounts(proposal, profile.declared_accounts)
        validate_atom_balance(proposal, self._species_formula_registry)
        try:
            return self._ledger.apply(transition)
        except AccountingError as exc:
            raise ProposalRejected(str(exc)) from exc
