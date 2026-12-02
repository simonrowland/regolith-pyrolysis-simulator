"""Structured in-process runner execution surface."""

from __future__ import annotations

import copy
import dataclasses
import math
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from engines.builtin.melt_effect_adjustment import CertifiedPointRefusedError
from engines.builtin.vapor_pressure import VaporPressureRangeError
from simulator.accounting.ledger import snapshot_atom_ledger
from simulator.backends import requires_stage0_subprocess
from simulator.campaigns import (
    CAMPAIGN_STOP_REASONS,
    CampaignHoldTargetRefusal,
    CampaignPressureSetpointRefusal,
    CampaignSetpointMissingRefusal,
)
from simulator.condensation import KnudsenRegimeRefusal, Stage3SilicaExposureRefusal
from simulator.cost_ledger import build_cost_rollup_diagnostic
from simulator.core import (
    BACKEND_FALLBACK_EXCEPTIONS,
    PoisonedHourError,
    PyrolysisSimulator,
)
from simulator.electrolysis import MREElectrolysisInvalidInput
from simulator.evaporation import EvaporationFluxRefusal
from simulator.melt_backend.melt_envelope import (
    MELT_EXTRAPOLATION_ENVELOPE_FIELDS,
    consume_melt_extrapolation_envelope,
)
from simulator.pumping_cost import pumping_context_from_sim
from simulator.session import (
    DecisionPolicy,
    DRIVER_STOP_HOUR_LIMIT,
    DRIVER_STOP_PENDING_DECISION,
    DRIVER_STOP_REASONS,
    DRIVER_STOP_STAGE0_EXIT,
    SimSession,
    SimSessionConfig,
    _at_stage0_exit as _session_at_stage0_exit,
    drive_session,
)
from simulator.scalar_boundary import is_declared_real_scalar
from simulator.run_diagnostics import (
    UNRESOLVED_RUN_DIAGNOSTIC_CODE,
    guard_run_diagnostic,
    serialize_diagnostic_flags,
)
from simulator.state import CampaignPhase, HourSnapshot
from simulator.trace import PhysicsTrace
from simulator.transport_regime import TransportRegimeRefusal


from simulator.chemistry.kernel import select_backend_status
_TYPED_PHYSICS_REFUSALS = (
    VaporPressureRangeError,
    CertifiedPointRefusedError,
    TransportRegimeRefusal,
)
_ALL_TYPED_PHYSICS_REFUSALS = (
    KnudsenRegimeRefusal,
    CampaignHoldTargetRefusal,
    CampaignPressureSetpointRefusal,
    CampaignSetpointMissingRefusal,
    EvaporationFluxRefusal,
    MREElectrolysisInvalidInput,
    *_TYPED_PHYSICS_REFUSALS,
)


class BackendStatusAggregationFailure(RuntimeError):
    """Backend status could not be read or ranked for a failed run."""

    def __init__(
        self,
        *,
        stage: str,
        run_exception: BaseException,
        aggregation_exception: Exception,
    ) -> None:
        self.stage = stage
        self.run_exception = run_exception
        self.aggregation_exception = aggregation_exception
        super().__init__(f"backend status aggregation failed during {stage}")


def _typed_refusal_reason(exc: BaseException) -> str:
    for attr in ("reason", "category"):
        value = getattr(exc, attr, None)
        if value:
            return str(value)
    if isinstance(exc, CertifiedPointRefusedError):
        if "liquidus" in str(exc).lower():
            return "liquidus_authority_refused"
        return "certified_point_refused"
    prefix = str(exc).partition(":")[0].strip().lower().replace(" ", "_")
    return prefix or "typed_physics_refusal"


def _snapshot_atom_ledger(ledger: Any) -> Any:
    """Copy all mutable ledger state through its authoritative owner."""
    return snapshot_atom_ledger(ledger)


@dataclass(frozen=True)
class RunExecution:
    """Structured result of one simulator run before JSON projection."""

    session: SimSession
    simulator: PyrolysisSimulator
    snapshots: tuple[HourSnapshot, ...]
    trace: PhysicsTrace
    per_hour: tuple[dict[str, Any], ...] = ()
    operator_decisions: tuple[dict[str, Any], ...] = ()
    shadow_trace: tuple[dict[str, Any], ...] = ()
    status: str = "ok"
    error_message: str = ""
    reason: str = ""
    refusal_diagnostic: Mapping[str, Any] = field(default_factory=dict)
    reduced_real_cache: Mapping[str, Any] = field(default_factory=dict)
    backend_status: str = "ok"
    backend_authoritative: bool = True
    envelope_detail_unavailable: str = ""
    campaigns_elapsed: float = 1.0
    campaigns_elapsed_start: float = 0.0
    # Terminal exception that stopped the run, when status is "failed"
    # or "refused". evaluate() recovers honest engine answers from this
    # object; dropping it flattens a timeout/OOD into EngineBugAbort.
    failure_exception: BaseException | None = field(
        default=None, compare=False, repr=False
    )
    # One record per completed campaign: campaign, stop_reason, duration_h,
    # and the cap or refusal name when the endpoint recorded one.
    campaign_stops: tuple[Mapping[str, Any], ...] = ()
    run_flags: tuple[Mapping[str, Any], ...] = ()


def campaign_stop_record(
    summary: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Compact ranking record for one completed campaign.

    Accepts a campaign summary (``stop_detail``) or an already compact
    record (``detail``). A summary with no stop token returns None. It is
    not stored as ``endpoint_met``.
    """

    if not isinstance(summary, Mapping):
        return None
    reason = str(summary.get("stop_reason") or "")
    if reason not in CAMPAIGN_STOP_REASONS:
        return None
    record: dict[str, Any] = {
        "campaign": str(summary.get("campaign") or ""),
        "stop_reason": reason,
        "duration_h": summary.get("duration_h"),
    }
    detail = summary.get("stop_detail", summary.get("detail"))
    if detail:
        record["detail"] = str(detail)
    raw_flags = summary.get("flags", [])
    flags = serialize_diagnostic_flags(raw_flags)
    if flags or not isinstance(raw_flags, list):
        record["flags"] = flags
    return record


_HOUR_BUDGET_FLAG_CODE = "run_hour_budget_exhausted_mid_campaign"
_NO_RECORDED_DOCUMENT = object()


def _is_hour_budget_flag(value: Any) -> bool:
    return (
        isinstance(value, Mapping)
        and value.get("code") == _HOUR_BUDGET_FLAG_CODE
    )


def _merge_projected_run_flags(stored: Any, live: Any) -> Any:
    """Attach the current budget flag while retaining stored notices."""

    if not isinstance(stored, list):
        if _is_hour_budget_flag(stored):
            return live
        if live is None or stored == live:
            return stored
        return [stored, live]

    projected: list[Any] = []
    saw_budget_flag = False
    for entry in stored:
        if _is_hour_budget_flag(entry):
            if not saw_budget_flag:
                if live is not None:
                    projected.append(live)
                saw_budget_flag = True
        else:
            projected.append(entry)
    if not saw_budget_flag and live is not None:
        projected.append(live)
    return stored if projected == stored else projected


def _projected_run_flags(stored: Any, session: SimSession) -> Any:
    """Keep a stored truncation only while the live campaign chain is active."""

    if isinstance(stored, list):
        stored_budget_flag = next(
            (entry for entry in stored if _is_hour_budget_flag(entry)),
            None,
        )
    else:
        stored_budget_flag = stored if _is_hour_budget_flag(stored) else None
    if stored_budget_flag is None:
        return stored

    try:
        live_flag = None if session.is_complete() else stored_budget_flag
    except Exception as exc:  # noqa: BLE001 -- projection diagnostic only
        projected = _merge_projected_run_flags(stored, None)
        entries = (
            list(projected)
            if isinstance(projected, (list, tuple))
            else ([] if projected is None else [projected])
        )
        entries.append({
            "kind": "run_diagnostic",
            "code": UNRESOLVED_RUN_DIAGNOSTIC_CODE,
            "error_type": type(exc).__name__,
        })
        return entries
    return _merge_projected_run_flags(stored, live_flag)


def _campaigns_elapsed_from_session_history(
    session: SimSession,
    *,
    fallback: float,
) -> float:
    step_results = tuple(getattr(session, "_step_results", ()))
    completed_campaigns = sum(
        1
        for result in step_results
        if getattr(result, "campaign_summary", None) is not None
    )
    last_completed_index = max(
        (
            index
            for index, result in enumerate(step_results)
            if getattr(result, "campaign_summary", None) is not None
        ),
        default=-1,
    )
    active_campaign_hours = len(step_results) - last_completed_index - 1
    if active_campaign_hours:
        sim = getattr(session, "simulator", None)
        campaign_mgr = getattr(sim, "campaign_mgr", None)
        campaign = getattr(getattr(sim, "melt", None), "campaign", None)
        campaign_duration_h: float | None = None
        if campaign_mgr is not None and campaign is not None:
            campaign_name = str(getattr(campaign, "name", ""))
            if campaign_name == "C2A_STAGED":
                duration = getattr(
                    campaign_mgr, "_configured_staged_max_hold_hr", None
                )
                if callable(duration):
                    campaign_duration_h = float(duration(campaign))
            elif campaign_name in {"C3_K", "C3_NA"}:
                record_path = str(getattr(getattr(sim, "record", None), "path", ""))
                duration_path = (
                    "A_staged"
                    if record_path == "A_staged"
                    else "A" if record_path == "A" else "default"
                )
                configured_duration = getattr(
                    campaign_mgr, "_configured_max_hold_hr", None
                )
                if callable(configured_duration):
                    campaign_duration_h = float(
                        configured_duration(campaign, campaign_name, duration_path)
                    )
                if record_path == "A_staged":
                    overrides = getattr(campaign_mgr, "_campaign_overrides", None)
                    if callable(overrides):
                        staged_duration = overrides(campaign).get(
                            "staged_duration_h"
                        )
                        if staged_duration is not None:
                            campaign_duration_h = float(staged_duration)
            elif campaign_name == "C5":
                # C5 max_hold_hr is per-branch (setpoints.yaml):
                #   {branch_two: H2, branch_one: H1}
                # Match campaigns.py C5 endpoint selection exactly:
                #   record.branch == 'two' -> branch_two; else -> branch_one.
                # Unset/empty branch therefore uses branch_one so the progress
                # denominator equals the hold ceiling that would actually fire.
                # Do not float() the mapping; _max_hold_hr(campaign) alone aborts.
                record_branch = str(
                    getattr(getattr(sim, "record", None), "branch", "") or ""
                )
                hold_key = (
                    "branch_two" if record_branch == "two" else "branch_one"
                )
                configured_duration = getattr(
                    campaign_mgr, "_configured_max_hold_hr", None
                )
                if callable(configured_duration):
                    campaign_duration_h = float(
                        configured_duration(campaign, hold_key)
                    )
            else:
                duration = getattr(campaign_mgr, "_max_hold_hr", None)
                if callable(duration):
                    campaign_duration_h = float(duration(campaign))
        if campaign_duration_h is not None:
            if math.isfinite(campaign_duration_h) and campaign_duration_h > 0.0:
                # The cumulative wall load includes every executed hour, so
                # include the active campaign on the same time-complete basis.
                return float(completed_campaigns) + (
                    float(active_campaign_hours) / campaign_duration_h
                )
    if completed_campaigns:
        return float(completed_campaigns)
    return float(fallback)


class RunExecutor:
    """Drive a configured session and return structured execution data."""

    @staticmethod
    def _has_started_session(session: Any) -> bool:
        """Return whether this object owns a started live session."""

        return (
            getattr(session, "_config", None) is not None
            and getattr(session, "_sim", None) is not None
        )

    def _project_session(
        self,
        session: SimSession,
        *,
        recorded_document: Any = _NO_RECORDED_DOCUMENT,
        status: str = "ok",
        reason: str = "",
        error_message: str = "",
        refusal_diagnostic: Mapping[str, Any] | None = None,
    ) -> RunExecution:
        """Build an execution view from a started session without driving it."""

        if not self._has_started_session(session):
            raise RuntimeError("session has not been started")

        sim = session.simulator
        config = session._config
        (
            run_flags,
            campaign_stops,
            _,
            _,
        ) = self._project_session_diagnostics(
            session,
            recorded_document=recorded_document,
        )
        per_hour = tuple(session.per_hour_summaries())
        operator_decisions = tuple(session.operator_decisions())
        if isinstance(run_flags, list):
            run_flags = tuple(run_flags)
        elif isinstance(run_flags, tuple):
            pass
        elif run_flags is None:
            run_flags = ()
        else:
            run_flags = (run_flags,)

        latest_backend_status = str(
            getattr(
                sim,
                "_backend_selection_status",
                getattr(sim, "_last_backend_status", "ok"),
            )
        )
        backend_status = _aggregate_backend_status(
            getattr(sim, "_backend_status_history", ()),
            latest_backend_status,
        )
        campaigns_elapsed_fallback = float(
            getattr(config, "campaigns_elapsed", 1.0)
        )
        return RunExecution(
            session=session,
            simulator=sim,
            snapshots=tuple(getattr(sim.record, "snapshots", ()) or ()),
            trace=PhysicsTrace.from_simulator(sim),
            per_hour=per_hour,
            operator_decisions=operator_decisions,
            shadow_trace=tuple(
                _collect_shadow_trace(sim, list(operator_decisions))
            ),
            status=status,
            error_message=error_message,
            reason=reason,
            refusal_diagnostic=(
                dict(refusal_diagnostic)
                if refusal_diagnostic is not None
                else dict(getattr(sim, "_last_c6_refusal_diagnostic", {}) or {})
            ),
            reduced_real_cache=_collect_reduced_real_cache_diagnostic(sim),
            run_flags=run_flags,
            backend_status=backend_status,
            backend_authoritative=bool(
                getattr(sim, "_backend_authoritative", False)
            ),
            campaigns_elapsed=_campaigns_elapsed_from_session_history(
                session,
                fallback=campaigns_elapsed_fallback,
            ),
            campaigns_elapsed_start=_campaigns_elapsed_from_session_history(
                session,
                fallback=0.0,
            ),
            campaign_stops=campaign_stops,
        )

    def _project_session_diagnostics(
        self,
        session: SimSession,
        *,
        recorded_document: Any = _NO_RECORDED_DOCUMENT,
    ) -> tuple[Any, tuple[Mapping[str, Any], ...], bool, bool]:
        """Project stored run flags and live campaign stops from a session."""

        if not self._has_started_session(session):
            raise RuntimeError("session has not been started")
        step_results = tuple(getattr(session, "_step_results", ()))
        campaign_stops = tuple(
            recorded_stop
            for step_result in step_results
            if (
                recorded_stop := campaign_stop_record(
                    getattr(step_result, "campaign_summary", None)
                )
            ) is not None
        )
        stored_flags: Any = ()
        has_stored_flags = False
        recorded = (
            getattr(session, "_result_document", None)
            if recorded_document is _NO_RECORDED_DOCUMENT
            else recorded_document
        )
        if (
            recorded_document is _NO_RECORDED_DOCUMENT
            and not isinstance(recorded, Mapping)
        ):
            result_document = getattr(session, "result_document", None)
            try:
                recorded = (
                    result_document()
                    if callable(result_document)
                    else None
                )
            except RuntimeError:
                recorded = None
        if isinstance(recorded, Mapping):
            run_metadata = recorded.get("run_metadata")
            if isinstance(run_metadata, Mapping):
                has_stored_flags = "run_flags" in run_metadata
                stored_flags = run_metadata.get("run_flags", ())
        projected_flags = _projected_run_flags(stored_flags, session)
        remove_budget_value = (
            has_stored_flags
            and _is_hour_budget_flag(stored_flags)
            and projected_flags is None
        )
        return (
            projected_flags,
            campaign_stops,
            has_stored_flags,
            remove_budget_value,
        )

    def _project_web_payload(
        self,
        session: SimSession,
        *,
        projector: Any,
        status: str,
        reason: str = "",
        error_message: str = "",
        refusal_diagnostic: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the canonical runner payload from current session state."""

        recorded = getattr(session, "_result_document", None)
        if (
            self._has_started_session(session)
            and not isinstance(recorded, Mapping)
        ):
            result_document = getattr(session, "result_document", None)
            try:
                recorded = (
                    result_document()
                    if callable(result_document)
                    else None
                )
            except RuntimeError:
                recorded = None
        if self._has_started_session(session) and isinstance(recorded, Mapping):
            payload = copy.deepcopy(dict(recorded))
            run_metadata = payload.get("run_metadata")
            if isinstance(run_metadata, Mapping):
                metadata = dict(run_metadata)
                (
                    projected_flags,
                    campaign_stops,
                    has_stored_flags,
                    remove_budget_value,
                ) = self._project_session_diagnostics(
                    session,
                    recorded_document=recorded,
                )
                if has_stored_flags:
                    if remove_budget_value:
                        metadata.pop("run_flags", None)
                    else:
                        metadata["run_flags"] = copy.deepcopy(projected_flags)
                if campaign_stops:
                    metadata["campaign_stops"] = copy.deepcopy(
                        list(campaign_stops)
                    )
                else:
                    metadata.pop("campaign_stops", None)
                payload["run_metadata"] = metadata
            payload["status"] = status
            payload["reason"] = reason
            payload["error_message"] = error_message
            if refusal_diagnostic is not None:
                payload["refusal_diagnostic"] = copy.deepcopy(
                    dict(refusal_diagnostic)
                )
            else:
                payload.pop("refusal_diagnostic", None)
            return payload

        if projector is None:
            raise RuntimeError("web session has no canonical runner projector")

        execution = self._project_session(
            session,
            status=status,
            reason=reason,
            error_message=error_message,
            refusal_diagnostic=refusal_diagnostic,
            recorded_document=recorded,
        )
        # The canonical builder records its cost diagnostic on sim.record.
        # Give it a shallow simulator/record view so a web projection leaves
        # the live run record untouched.
        projected_simulator = copy.copy(execution.simulator)
        projected_simulator.record = copy.copy(execution.simulator.record)
        execution = dataclasses.replace(
            execution,
            simulator=projected_simulator,
        )

        active_projector = copy.copy(projector)
        active_projector.hours = max(
            int(session._config.hours),
            int(getattr(session.simulator.melt, "hour", 0)),
        )
        return active_projector._build_output(execution)

    def execute(
        self,
        config: SimSessionConfig,
        *,
        worker_runtime: Any | None = None,
    ) -> RunExecution:
        hours = _coerce_nonnegative_hours(config.hours)
        session = SimSession()
        try:
            session.start(
                config,
                backend=_backend_from_worker_runtime(config, worker_runtime),
            )
        except (
            CampaignPressureSetpointRefusal,
            CampaignSetpointMissingRefusal,
            EvaporationFluxRefusal,
        ) as exc:
            return self.execute_session(
                session,
                hours=hours,
                initial_refusal=exc,
            )
        kwargs: dict[str, Any] = {"hours": hours}
        if bool(config.stop_at_stage0_exit):
            kwargs["stop_at_stage0_exit"] = True
        return self.execute_session(session, **kwargs)

    def execute_session(
        self,
        session: SimSession,
        *,
        hours: int,
        stop_at_stage0_exit: bool | None = None,
        initial_refusal: (
            CampaignPressureSetpointRefusal
            | CampaignSetpointMissingRefusal
            | EvaporationFluxRefusal
            | None
        ) = None,
    ) -> RunExecution:
        sim = session.simulator
        condensation_model = getattr(sim, "_condensation_model", None)
        if condensation_model is not None:
            condensation_model.reset_run_sticking_authority()
        per_hour: list[dict[str, Any]] = []
        operator_decisions: list[dict[str, Any]] = []
        status = "ok"
        error_message = ""
        reason = ""
        # A live/web session may be projected after it has already advanced
        # beyond a refused C6 campaign.  Seed from simulator state so the
        # durable terminal artifact retains that campaign diagnostic even
        # when this projection advances zero additional hours.
        refusal_diagnostic = dict(
            getattr(sim, "_last_c6_refusal_diagnostic", {}) or {}
        )
        failure_exc: Exception | None = None
        hours = _coerce_nonnegative_hours(hours)
        snapshot_start = len(
            tuple(getattr(getattr(sim, "record", None), "snapshots", ()))
        )
        campaigns_elapsed_start = _campaigns_elapsed_from_session_history(
            session,
            fallback=0.0,
        )
        config = getattr(session, "_config", None)
        if stop_at_stage0_exit is None:
            stop_at_stage0_exit = bool(
                getattr(config, "stop_at_stage0_exit", False)
            )
        until_campaign_complete = bool(
            getattr(config, "until_campaign_complete", False)
        )
        campaign_stops: list[dict[str, Any]] = []
        run_flags: list[dict[str, Any]] = []
        driver_return_reason: Any = None
        driver_finished = False
        steps_run = 0
        try:
            diagnostic_start_hour = int(sim.melt.hour)
            diagnostic_start_error: Exception | None = None
        except Exception as exc:  # noqa: BLE001 -- diagnostic-only state
            diagnostic_start_hour = 0
            diagnostic_start_error = exc

        try:
            if initial_refusal is not None:
                raise initial_refusal
            driver = iter(drive_session(
                session,
                hours,
                DecisionPolicy.AUTO_APPLY,
                operator_decisions=operator_decisions,
                stop_at_stage0_exit=bool(stop_at_stage0_exit),
                until_campaign_complete=until_campaign_complete,
            ))
            while True:
                # A typed refusal is an infeasible point, not a partially
                # executed hour. Snapshot both authoritative state surfaces
                # immediately before advancing the generator so refusal can
                # roll the current hour back while retaining prior hours.
                ledger_before_hour = _snapshot_atom_ledger(sim.atom_ledger)
                melt_before_hour = deepcopy(sim.melt)
                try:
                    result = next(driver)
                except StopIteration as stop:
                    driver_return_reason = stop.value
                    driver_finished = True
                    break
                except _ALL_TYPED_PHYSICS_REFUSALS:
                    sim.atom_ledger = ledger_before_hour
                    sim.melt = melt_before_hour
                    sim._chem_kernel = sim._build_chemistry_kernel()
                    raise
                per_hour_summary = dict(result.per_hour_summary)
                cache_state = getattr(sim, "_last_reduced_real_cache_state", None)
                if cache_state is not None:
                    per_hour_summary["reduced_real_cache_state"] = str(cache_state)
                per_hour.append(per_hour_summary)
                steps_run += 1
                o2_bubbler_refusal = getattr(
                    result.snapshot,
                    "o2_bubbler_diagnostic",
                    None,
                )
                if (
                    isinstance(o2_bubbler_refusal, Mapping)
                    and o2_bubbler_refusal.get("status") == "refused"
                ):
                    refusal_diagnostic = dict(o2_bubbler_refusal)
                    reason = str(
                        o2_bubbler_refusal.get("reason")
                        or "o2_bubbler_refused"
                    )
                    error_message = reason
                    status = "refused"
                    failure_exc = RuntimeError(reason)
                    break
                campaign_summary = result.campaign_summary
                recorded_stop = campaign_stop_record(
                    campaign_summary,
                )
                if recorded_stop is not None:
                    campaign_stops.append(recorded_stop)
                c4_refusal = (
                    campaign_summary.get("c4_refusal_diagnostic")
                    if isinstance(campaign_summary, Mapping)
                    else None
                )
                c6_refusal = (
                    campaign_summary.get("c6_refusal_diagnostic")
                    if isinstance(campaign_summary, Mapping)
                    else None
                )
                campaign_refusal = None
                refusal_kind = None  # "C4" | "C6"
                if (
                    isinstance(c4_refusal, Mapping)
                    and c4_refusal.get("status") == "refused"
                ):
                    campaign_refusal = c4_refusal
                    refusal_kind = "C4"
                elif (
                    isinstance(c6_refusal, Mapping)
                    and c6_refusal.get("status") == "refused"
                ):
                    campaign_refusal = c6_refusal
                    refusal_kind = "C6"
                if campaign_refusal is not None:
                    is_c4 = refusal_kind == "C4"
                    is_c6 = refusal_kind == "C6"
                    if is_c4:
                        # C4 endpoint refusal is NON-RESUMABLE terminal.
                        refusal_diagnostic = dict(campaign_refusal)
                        diagnostic = campaign_refusal.get("diagnostic")
                        refusal_reason = (
                            diagnostic.get("reason_refused")
                            if isinstance(diagnostic, Mapping)
                            else campaign_refusal.get("reason")
                        )
                        reason = str(
                            refusal_reason or "c4_endpoint_refused"
                        )
                        error_message = reason
                        status = "refused"
                        failure_exc = RuntimeError(reason)
                        break
                    if is_c6:
                        # C6 is one campaign in the batch sequence (boilrump).
                        # Preserve diagnostic; do not halt the whole run.
                        refusal_diagnostic = dict(campaign_refusal)
                    else:
                        # Unknown campaign-scoped refusal: fail closed.
                        refusal_diagnostic = dict(campaign_refusal)
                        diagnostic = campaign_refusal.get("diagnostic")
                        refusal_reason = (
                            diagnostic.get("reason_refused")
                            if isinstance(diagnostic, Mapping)
                            else campaign_refusal.get("reason")
                        )
                        cname = str(
                            campaign_refusal.get("campaign") or "campaign"
                        ).lower()
                        reason = str(
                            refusal_reason or f"{cname}_endpoint_refused"
                        )
                        error_message = reason
                        status = "refused"
                        failure_exc = RuntimeError(reason)
                        break
            # Status semantics:
            #   * "ok"      -- the run consumed its full hour budget and
            #                  the simulator is either mid-batch or
            #                  exactly at the campaign endpoint.
            #   * "partial" -- the simulator finished mid-batch (either
            #                  the campaign closed early or operator
            #                  decisions consumed iteration slots
            #                  without advancing the hour counter).
            #   * "refused" -- a binding campaign diagnostic or typed
            #                  operating-envelope refusal stopped the run.
            #   * "failed"  -- set in the except blocks below.
            if status == "ok":
                pending_decision = _safe_pending_decision(session)
                if bool(stop_at_stage0_exit) and _session_at_stage0_exit(session):
                    reason = DRIVER_STOP_STAGE0_EXIT
                elif pending_decision is not None:
                    status = "partial"
                    reason = DRIVER_STOP_PENDING_DECISION
                elif until_campaign_complete:
                    # Authored hours are not the stop. A finished campaign
                    # is ok even when melt.hour is under that budget. Still
                    # in a phase means the controller did not end it.
                    if not sim.is_complete():
                        status = "partial"
                        phase = getattr(sim.melt, "campaign", None)
                        phase_name = getattr(phase, "name", None) or str(phase)
                        reason = f"campaign_did_not_end:{phase_name}"
                elif sim.melt.hour < hours:
                    status = "partial"
        except (
            KnudsenRegimeRefusal,
            CampaignHoldTargetRefusal,
            CampaignPressureSetpointRefusal,
            CampaignSetpointMissingRefusal,
            EvaporationFluxRefusal,
            MREElectrolysisInvalidInput,
        ) as exc:
            failure_exc = exc
            status = "refused"
            reason = exc.reason
            error_message = exc.reason
            refusal_diagnostic = dict(exc.diagnostic)
        except Stage3SilicaExposureRefusal as exc:
            # Admission can follow committed source vapor. Keep this out of
            # the rollback tuple above; the existing poisoned-hour guard still
            # prevents replay when any earlier transition committed.
            failure_exc = exc
            status = "refused"
            reason = exc.reason
            error_message = str(exc)
            refusal_diagnostic = dict(exc.stage3_route_diagnostic)
        except _TYPED_PHYSICS_REFUSALS as exc:
            failure_exc = exc
            status = "refused"
            reason = _typed_refusal_reason(exc)
            error_message = str(exc)
        except PoisonedHourError as exc:
            failure_exc = exc
            status = "failed"
            reason = "poisoned_hour"
            error_message = _safe_exception_text(exc)
        except BACKEND_FALLBACK_EXCEPTIONS as exc:
            failure_exc = exc
            status = "failed"
            error_message = f"backend failure: {_safe_exception_text(exc)}"
        except Exception as exc:  # noqa: BLE001 -- envelope the error
            failure_exc = exc
            status = "failed"
            error_message = _safe_exception_text(exc)

        driver_return_is_hour_limit = guard_run_diagnostic(
            lambda: (
                type(driver_return_reason) is str
                and driver_return_reason == DRIVER_STOP_HOUR_LIMIT
            )
        )
        if driver_finished:
            # A zero-step hour_limit (as in web projections with hours=0)
            # consumed no part of this execution's budget.
            if (
                driver_return_is_hour_limit is True
                and not until_campaign_complete
                and reason != DRIVER_STOP_STAGE0_EXIT
                and steps_run > 0
            ):
                def _budget_flag() -> dict[str, Any] | None:
                    if diagnostic_start_error is not None:
                        raise diagnostic_start_error
                    campaign = sim.melt.campaign
                    if campaign is CampaignPhase.COMPLETE or sim.is_complete():
                        return None
                    detail: dict[str, Any] = {
                        "campaign": campaign.name,
                        # Decision application shares a yielded loop, so this
                        # is the driver's step count, not a clock measurement.
                        "steps": steps_run,
                        "limit": hours,
                        "simulated_hours": (
                            int(sim.melt.hour) - diagnostic_start_hour
                        ),
                        # The campaign clock resets on every entry, including
                        # a Path A return to C2A after C3 and C4.
                        "hours_run_in_campaign": int(sim.melt.campaign_hour),
                    }
                    return {
                        "kind": "run_diagnostic",
                        "code": "run_hour_budget_exhausted_mid_campaign",
                        "detail": detail,
                    }

                partial = guard_run_diagnostic(_budget_flag)
                if partial is None:
                    diagnostic = None
                elif (
                    partial.get("code")
                    == UNRESOLVED_RUN_DIAGNOSTIC_CODE
                ):
                    diagnostic = partial
                else:
                    def _budget_boundary() -> dict[str, Any]:
                        step_results = tuple(
                            getattr(session, "_step_results", ())
                        )
                        final_summary = (
                            getattr(
                                step_results[-1],
                                "campaign_summary",
                                None,
                            )
                            if steps_run and step_results
                            else None
                        )
                        final_campaign = (
                            str(final_summary.get("campaign") or "")
                            if isinstance(final_summary, Mapping)
                            else ""
                        )
                        at_campaign_boundary = bool(
                            final_campaign
                            and final_campaign != sim.melt.campaign.name
                            and int(sim.melt.campaign_hour) == 0
                        )
                        return {
                            "at_campaign_boundary": at_campaign_boundary,
                            "just_completed_campaign": (
                                final_campaign if at_campaign_boundary else None
                            ),
                        }

                    def _budget_context() -> dict[str, Any]:
                        def _decision_detail(
                            decision: Any,
                            *,
                            pending: bool,
                        ) -> tuple[dict[str, Any], dict[str, Any]]:
                            detail = guard_run_diagnostic(lambda: {
                                "decision_type": decision.decision_type.name,
                                "options": list(decision.options),
                                **(
                                    {"recommendation": decision.recommendation}
                                    if pending
                                    else {}
                                ),
                            })
                            decision_dependent = guard_run_diagnostic(
                                lambda: {
                                    "decision_id": decision.decision_type.name,
                                    **(
                                        {"recommendation": decision.recommendation}
                                        if pending
                                        else {}
                                    ),
                                }
                            )
                            detail["context"] = guard_run_diagnostic(
                                lambda: decision.context
                            )
                            return detail, decision_dependent

                        pending = session.pending_decision()
                        if pending is not None:
                            pending_detail, decision_dependent = (
                                _decision_detail(pending, pending=True)
                            )
                            return {
                                "successors_not_reached": [],
                                "pending_decision": pending_detail,
                                "decision_dependent": decision_dependent,
                            }
                        route_manager = copy.copy(sim.campaign_mgr)
                        route_record = copy.copy(sim.record)
                        route_record.decisions = list(sim.record.decisions)
                        successors: list[str] = []
                        current = sim.melt.campaign
                        upcoming_detail = None
                        for _ in CampaignPhase:
                            successor = route_manager.get_next_campaign(
                                current,
                                route_record,
                            )
                            if successor is None:
                                upcoming = route_manager.get_decision(
                                    current,
                                    route_record,
                                )
                                upcoming_detail, decision_dependent = (
                                    _decision_detail(upcoming, pending=False)
                                )
                                break
                            if successor is CampaignPhase.COMPLETE:
                                break
                            successors.append(successor.name)
                            current = successor
                        else:
                            raise ValueError("campaign route did not terminate")
                        detail: dict[str, Any] = {
                            "successors_not_reached": successors,
                        }
                        if upcoming_detail is not None:
                            detail["upcoming_decision"] = upcoming_detail
                            detail["decision_dependent"] = decision_dependent
                        return detail

                    budget_flag = dict(partial)
                    budget_detail = dict(partial["detail"])
                    enrichment_diagnostics: list[dict[str, Any]] = []
                    for build in (_budget_boundary, _budget_context):
                        enrichment = guard_run_diagnostic(build)
                        if (
                            isinstance(enrichment, Mapping)
                            and enrichment.get("code")
                            == UNRESOLVED_RUN_DIAGNOSTIC_CODE
                        ):
                            enrichment_diagnostics.append(enrichment)
                        else:
                            budget_detail.update(enrichment)
                    budget_flag["detail"] = budget_detail

                    def _complete_budget_flag() -> dict[str, Any]:
                        detail = dict(budget_flag["detail"])
                        manager = sim.campaign_mgr
                        campaign = sim.melt.campaign
                        campaign_config = manager._campaign_config(campaign)
                        campaign_overrides = manager._campaign_overrides(
                            campaign
                        )
                        detail["configured_limits"] = {
                            "max_hold_hr": campaign_config.get("max_hold_hr"),
                            "max_target_acquisition_hr": campaign_config.get(
                                "max_target_acquisition_hr"
                            ),
                            "max_hours_override": campaign_overrides.get(
                                "max_hours"
                            ),
                        }
                        completed_flag = dict(budget_flag)
                        completed_flag["detail"] = detail
                        return completed_flag

                    diagnostic = guard_run_diagnostic(
                        _complete_budget_flag,
                        partial_diagnostic=budget_flag,
                    )
                    if isinstance(diagnostic, list):
                        diagnostic.extend(enrichment_diagnostics)
                    else:
                        diagnostic = [diagnostic, *enrichment_diagnostics]
                if isinstance(diagnostic, list):
                    run_flags.extend(diagnostic)
                elif diagnostic is not None:
                    run_flags.append(diagnostic)
            elif driver_return_is_hour_limit is False:
                def _unknown_end_flag() -> dict[str, Any] | None:
                    if (
                        type(driver_return_reason) is str
                        and driver_return_reason in DRIVER_STOP_REASONS
                    ):
                        return None
                    campaign = sim.melt.campaign
                    if campaign is CampaignPhase.COMPLETE or sim.is_complete():
                        return None
                    return {
                        "kind": "run_diagnostic",
                        "code": "run_end_cause_unknown",
                        "detail": {"campaign": campaign.name},
                    }

                diagnostic = guard_run_diagnostic(_unknown_end_flag)
                if diagnostic is not None:
                    run_flags.append(diagnostic)

        try:
            unenriched_failure = (status, reason, error_message)
            poisoned = None
            try:
                poisoned = getattr(sim, "_poisoned_hour", None)
                if poisoned is not None:
                    status = "failed"
                    reason = "poisoned_hour"
                    poisoned_exc = PoisonedHourError(poisoned)
                    failure_exc = failure_exc or poisoned_exc
                    poisoned_detail = _safe_exception_text(poisoned_exc)
                    if error_message != poisoned_detail:
                        error_message = (
                            f"{error_message}; {poisoned_detail}"
                            if error_message
                            else poisoned_detail
                        )
            except Exception:  # noqa: BLE001 -- enrichment must not mask the failure
                status, reason, error_message = unenriched_failure
                poisoned = None

            shadow_trace = _collect_shadow_trace(sim, operator_decisions)
            all_snapshots = tuple(getattr(sim.record, "snapshots", ()))
            snapshots = all_snapshots[snapshot_start:]
            sim.record.cost_rollup = build_cost_rollup_diagnostic(
                sim=sim,
                cost_ledger=sim.cost_ledger,
                per_hour=tuple(per_hour),
                products_kg=sim.product_ledger(),
                pumping_context=pumping_context_from_sim(sim, snapshots),
                snapshots=all_snapshots,
            )
            trace = _slice_trace(PhysicsTrace.from_simulator(sim), snapshot_start)
            reduced_real_cache = _collect_reduced_real_cache_diagnostic(sim)
            latest_backend_status = str(
                getattr(
                    sim,
                    "_backend_selection_status",
                    getattr(sim, "_last_backend_status", "ok"),
                )
            )
            backend_status = _aggregate_backend_status(
                getattr(sim, "_backend_status_history", ()),
                latest_backend_status,
                exception_status=_backend_status_from_honest_exception(failure_exc),
            )
            # Default CLOSED, matching the sibling site below. The attribute is
            # always set -- build_simulator assigns it at backends.py:226
            # immediately before returning, and `sim` is dereferenced several
            # times just above here, so it is neither None nor unbuilt. The
            # default is therefore dead today.
            #
            # It is unified anyway because the two sites disagreed: this one
            # defaulted True while its sibling defaulted False, for the same
            # attribute, in the same file. A dead default that says AUTHORITATIVE
            # on the honest-exception path is the wrong thing to leave lying
            # around -- if the lifecycle ever changes, the failure it waits for
            # is a failed run being trusted.
            backend_authoritative = bool(
                getattr(sim, "_backend_authoritative", False)
            )
            return RunExecution(
                session=session,
                simulator=sim,
                snapshots=snapshots,
                trace=trace,
                per_hour=tuple(per_hour),
                operator_decisions=tuple(operator_decisions),
                shadow_trace=tuple(shadow_trace),
                status=status,
                error_message=error_message,
                reason=reason,
                refusal_diagnostic=refusal_diagnostic,
                reduced_real_cache=reduced_real_cache,
                run_flags=tuple(run_flags),
                backend_status=backend_status,
                backend_authoritative=backend_authoritative,
                failure_exception=failure_exc,
                campaigns_elapsed=_campaigns_elapsed_from_session_history(
                    session,
                    fallback=float(
                        getattr(
                            getattr(session, "_config", None),
                            "campaigns_elapsed",
                            1.0,
                        )
                    ),
                ),
                campaigns_elapsed_start=campaigns_elapsed_start,
                campaign_stops=tuple(campaign_stops),
            )
        except Exception as envelope_exc:  # noqa: BLE001 -- reporting must survive
            if failure_exc is None:
                raise
            snapshots = _safe_tuple(lambda: getattr(sim.record, "snapshots", ()))
            shadow_trace = _safe_tuple(
                lambda: _collect_shadow_trace(sim, operator_decisions)
            )
            reduced_real_cache = _safe_mapping(
                lambda: _collect_reduced_real_cache_diagnostic(sim)
            )
            try:
                latest_backend_status = str(
                    getattr(
                        sim,
                        "_backend_selection_status",
                        getattr(sim, "_last_backend_status", "ok"),
                    )
                )
            except Exception as status_exc:
                raise BackendStatusAggregationFailure(
                    stage="latest-status",
                    run_exception=failure_exc,
                    aggregation_exception=status_exc,
                ) from status_exc
            # ★ Classify separately from status extraction/aggregation.
            #
            # An exception whose __str__ itself raises cannot be classified.
            # It contributes no status candidate; it must not become
            # `unavailable`, which tells the optimizer to cancel the batch and
            # retry the candidate as if tooling were missing.
            #
            # The aggregate stands on the independent status evidence that does
            # exist rather than on a token invented by the error path.
            try:
                honest_exception_status = _backend_status_from_honest_exception(
                    failure_exc
                )
            except Exception:
                honest_exception_status = None
            try:
                backend_status = _aggregate_backend_status(
                    getattr(sim, "_backend_status_history", ()),
                    latest_backend_status,
                    exception_status=honest_exception_status,
                )
            except Exception as status_exc:
                raise BackendStatusAggregationFailure(
                    stage="aggregation",
                    run_exception=failure_exc,
                    aggregation_exception=status_exc,
                ) from status_exc
            backend_authoritative = _safe_bool(
                lambda: getattr(sim, "_backend_authoritative", False),
                False,
            )
            return RunExecution(
                session=session,
                simulator=sim,
                snapshots=snapshots,
                trace=PhysicsTrace(),
                per_hour=tuple(per_hour),
                operator_decisions=tuple(operator_decisions),
                shadow_trace=shadow_trace,
                status=status,
                error_message=error_message or _safe_exception_text(failure_exc),
                reason=reason,
                refusal_diagnostic=refusal_diagnostic,
                reduced_real_cache=reduced_real_cache,
                backend_status=backend_status,
                backend_authoritative=backend_authoritative,
                failure_exception=failure_exc,
                run_flags=tuple(run_flags),
                envelope_detail_unavailable=(
                    "envelope detail unavailable: "
                    f"{_safe_exception_text(envelope_exc)}"
                ),
                campaigns_elapsed=_campaigns_elapsed_from_session_history(
                    session,
                    fallback=float(
                        getattr(
                            getattr(session, "_config", None),
                            "campaigns_elapsed",
                            1.0,
                        )
                    ),
                ),
                campaigns_elapsed_start=campaigns_elapsed_start,
                campaign_stops=tuple(campaign_stops),
            )


def _backend_from_worker_runtime(
    config: SimSessionConfig,
    worker_runtime: Any | None,
) -> Any | None:
    if worker_runtime is None:
        return None
    if getattr(worker_runtime, "backend_name", None) != config.backend_name:
        return None
    context_feedstock = getattr(worker_runtime, "feedstock_id", None)
    if (
        context_feedstock is not None
        and context_feedstock != str(config.feedstock_id)
    ):
        return None
    subprocess_required = requires_stage0_subprocess(
        config.feedstock_id,
        config.feedstocks,
    )
    if (
        bool(getattr(worker_runtime, "stage0_subprocess_required", False))
        != subprocess_required
    ):
        return None
    if config.reduced_real_cache is not None:
        return None
    return getattr(worker_runtime, "backend", None)


def _coerce_nonnegative_hours(value: Any) -> int:
    if not is_declared_real_scalar(value, allow_numeric_str=True):
        raise TypeError(
            f"hours must be int, float, or str, not {type(value).__name__}"
        )
    hours = int(value)
    if hours < 0:
        raise ValueError("hours must be non-negative")
    return hours


def _slice_trace(trace: PhysicsTrace, snapshot_start: int) -> PhysicsTrace:
    if snapshot_start <= 0:
        return trace
    return dataclasses.replace(
        trace,
        snapshots=trace.snapshots[snapshot_start:],
        condensed_by_stage_species_delta=(
            trace.condensed_by_stage_species_delta[snapshot_start:]
        ),
        wall_deposit_by_segment_species_delta=(
            trace.wall_deposit_by_segment_species_delta[snapshot_start:]
        ),
        impurity_delta=trace.impurity_delta[snapshot_start:],
    )


def _safe_pending_decision(session: SimSession) -> Any | None:
    pending_decision = getattr(session, "pending_decision", None)
    if not callable(pending_decision):
        return None
    try:
        return pending_decision()
    except Exception:  # noqa: BLE001 -- status enrichment must not self-fail
        return None


def _safe_exception_text(exc: BaseException) -> str:
    try:
        message = str(exc)
    except Exception as message_exc:  # noqa: BLE001 -- reporting must survive
        message = f"<message unavailable: {type(message_exc).__name__}>"
    return f"{type(exc).__name__}: {message}"


def _safe_tuple(builder: Any) -> tuple[Any, ...]:
    try:
        return tuple(builder() or ())
    except Exception:  # noqa: BLE001 -- degraded envelope fallback
        return ()


def _safe_mapping(builder: Any) -> Mapping[str, Any]:
    try:
        value = builder()
    except Exception:  # noqa: BLE001 -- degraded envelope fallback
        return {}
    return value if isinstance(value, Mapping) else {}


def _safe_bool(builder: Any, default: bool) -> bool:
    try:
        return bool(builder())
    except Exception:  # noqa: BLE001 -- degraded envelope fallback
        return default


def _aggregate_backend_status(
    history: Any,
    latest: str,
    *,
    exception_status: str | None = None,
) -> str:
    """Rank a run's history, its latest token, and any typed failure down to one.

    The precedence rule itself lives with the vocabulary it ranks
    (`simulator.chemistry.kernel.dto.select_backend_status`); this function only
    assembles the candidate list. It used to restate the ordering inline, which
    is how the two optimizer copies drifted to a transposed order without
    anything noticing.

    ★ `exception_status` is a CANDIDATE, not an override. Both call sites used
    to do this:

        backend_status = _aggregate_backend_status(history, latest)
        if honest is not None:
            backend_status = honest        # <- selection discarded

    which computed the owner's answer and then threw it away, so a run whose
    history said `unavailable` reported `out_of_domain` after a domain-typed
    exception and `not_converged` after a timeout. That is the exact
    transposition the owner's derivation says must not happen: engine absence
    became a permanent physics claim about the recipe. Feeding the typed failure
    IN as one more candidate keeps one decision point, so precedence applies to
    it like anything else.

    It is appended LAST deliberately. The owner falls back to the final value
    when no ranked token is present, so a typed failure carrying an unranked
    token (`refused`) still wins over an unremarkable history of `ok`, while a
    ranked history token still outranks it.
    """
    try:
        statuses = [str(status) for status in history]
    except TypeError:
        statuses = []
    statuses.append(str(latest))
    if exception_status is not None:
        statuses.append(str(exception_status))
    selected = select_backend_status(statuses)
    # `statuses` always carries at least str(latest), and str() never yields
    # None, so the owner always ranks something; this narrows `str | None` to
    # `str` for the declared return type rather than guarding a reachable case.
    return selected if selected is not None else str(latest)


def _backend_status_from_honest_exception(
    exc: BaseException | None,
) -> str | None:
    """Map a typed engine answer to backend_status. None means UNCLASSIFIABLE.

    Type-driven, and it distinguishes three things that are not the same:

      TYPED ABSENCE (ImportError / EngineWorkerUnavailable /
        BackendUnavailableError) -> "unavailable". The engine was not there,
        and that IS the honest answer, so it is stated.
      A TYPED ENGINE ANSWER (timeout, refusal, out-of-domain) -> its own token.
      ANYTHING ELSE -> None, meaning we could not classify it. None is not a
        status and must never become one.

    ★ ABSENCE USED TO RETURN None, on the reasoning that absence "is not an
    honest non-ok token and must not be rewritten here". The first half was
    right and the conclusion was not: declining to state absence does not leave
    the field empty, it leaves whatever the run already had -- and for a bare
    session that is the default `ok`. So a genuine missing library was
    serialized by the runner as `backend_status="ok"` while the optimizer,
    inspecting the exception separately, correctly aborted as unavailable. Two
    surfaces, one run, opposite claims.

    Refusing to relabel absence as `not_converged` or `out_of_domain` is
    correct. Refusing to name it at all is how the flattering default wins.
    """
    if exc is None:
        return None
    from engines.alphamelts.thermoengine import (
        STATUS_BY_REFUSAL_CAUSE,
        STATUS_BY_TIMEOUT_CAUSE,
        ThermoEngineOutOfDomainError,
        ThermoEngineTimeoutError,
        thermoengine_refusal_cause_from_exception,
        thermoengine_timeout_cause_from_exception,
    )
    from simulator.backends import BackendUnavailableError
    from simulator.engine_pool import EngineWorkerTimeout, EngineWorkerUnavailable

    if isinstance(
        exc, (ImportError, EngineWorkerUnavailable, BackendUnavailableError)
    ):
        return "unavailable"
    timeout = thermoengine_timeout_cause_from_exception(exc)
    if timeout is not None:
        return STATUS_BY_TIMEOUT_CAUSE[timeout]
    if isinstance(exc, (EngineWorkerTimeout, ThermoEngineTimeoutError)):
        return "not_converged"
    refusal = thermoengine_refusal_cause_from_exception(exc)
    if refusal is not None:
        return STATUS_BY_REFUSAL_CAUSE[refusal]
    if isinstance(exc, ThermoEngineOutOfDomainError):
        return STATUS_BY_REFUSAL_CAUSE[exc.cause]
    return None


def _collect_shadow_trace(
    sim: PyrolysisSimulator,
    operator_decisions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = list(operator_decisions)
    model = getattr(sim, '_condensation_model', None)
    events.extend(
        _json_safe(dict(record))
        for record in getattr(model, 'cold_spot_history', ())
        if record.get('event') == 'stage3_opening_refused'
    )
    kernel = getattr(sim, "_chem_kernel", None)
    if kernel is None:
        return events
    # ``ChemistryKernel.planner`` is the public property; fall back
    # to the private slot as a forward-compatible safety net in
    # case a future refactor renames the property without breaking
    # the underlying attribute (e.g. dataclass conversion).  The
    # runner is not allowed to assume kernel internals, so neither
    # attribute is a hard requirement.
    planner = getattr(kernel, "planner", None) or getattr(
        kernel, "_planner", None
    )
    if planner is None:
        return events
    shadow_trace = getattr(planner, "shadow_trace", None)
    if shadow_trace is None:
        return events
    try:
        kernel_events = list(shadow_trace)
    except TypeError:
        kernel_events = []
    # Only surface parity entries plus the compact H2 envelope from VapoRock;
    # the bulk shadow pressure/speciation records remain operator-facing noise.
    for record in kernel_events:
        if not isinstance(record, Mapping):
            continue
        event_type = record.get("event")
        if event_type in ("parity_warning", "parity_error"):
            events.append(_json_safe(dict(record)))
            continue
        compact_envelope = _compact_vaporock_envelope_record(record)
        if compact_envelope is not None:
            events.append(compact_envelope)
    return events


def _compact_vaporock_envelope_record(
    record: Mapping[str, Any],
) -> dict[str, Any] | None:
    event_type = record.get("event")
    if event_type not in ("shadow_dispatch", "shadow_error"):
        return None
    if str(record.get("provider_id") or "") != "vaporock":
        return None
    result = record.get("result")
    diagnostic = (
        result.get("diagnostic")
        if isinstance(result, Mapping)
        else getattr(result, "diagnostic", None)
    )
    if not isinstance(diagnostic, Mapping):
        return None
    consume_melt_extrapolation_envelope(diagnostic)
    result_status = (
        result.get("status")
        if isinstance(result, Mapping)
        else getattr(result, "status", None)
    )
    compact = {
        "event": event_type,
        "provider_id": "vaporock",
        "intent": record.get("intent"),
        "result": {
            "status": result_status,
            "diagnostic": {
                **{
                    field: diagnostic[field]
                    for field in MELT_EXTRAPOLATION_ENVELOPE_FIELDS
                },
                "instrument_status": diagnostic["instrument_status"],
            },
        },
    }
    if event_type == "shadow_error":
        compact["error"] = record.get("error")
    return _json_safe(compact)


def _collect_reduced_real_cache_diagnostic(
    sim: PyrolysisSimulator,
) -> dict[str, Any]:
    store_getter = getattr(sim, "_pt0_store", None)
    store = store_getter() if callable(store_getter) else None
    if store is None:
        return {}
    summary_getter = getattr(store, "summary", None)
    summary = summary_getter() if callable(summary_getter) else {}
    diagnostic = dict(summary or {})
    diagnostic["last_cache_state"] = getattr(
        sim,
        "_last_reduced_real_cache_state",
        None,
    )
    diagnostic["miss_policy"] = getattr(
        store,
        "cached_real_miss_policy",
        None,
    )
    return _json_safe(diagnostic)


def _json_safe(value: Any) -> Any:
    """Recursively convert ``value`` into a JSON-serialisable form.

    Non-finite numeric telemetry exports as ``None`` so strict JSON consumers
    see schema-compatible nulls instead of Python-only NaN/Infinity tokens or
    stringified pseudo-numbers.
    """

    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_json_safe(item) for item in value), key=repr)
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, bool)) or value is None:
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return value
    if dataclasses.is_dataclass(value):
        return _json_safe(dataclasses.asdict(value))
    # Enums, IntentResult-like wrappers -- fall back to repr so the
    # shadow_trace stays informative without leaking object identity.
    return repr(value)
