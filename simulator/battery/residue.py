"""Mol-native Langmuir and Knudsen inventory integration for residues."""

from __future__ import annotations

import atexit
import json
import math
import multiprocessing
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from multiprocessing.util import Finalize
from pathlib import Path
from typing import Any

from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
from simulator.accounting.formulas import parse_formula
from simulator.alpha_kinetics import _evaluate_extracted_arrhenius_alpha
from simulator.battery.oxygen_balance import (
    OxygenBalanceBracketBoundary,
    _VacuumOxygenChannel,
    _net_evaporation_pressure_Pa,
    _solve_vacuum_oxygen_balance,
)
from simulator.battery.records import (
    Experiment, Located, Locator, Observation, State, ThermalSchedule, ThermalSetpoint,
    Value, nominal_pressure_pa,
)
from simulator.battery.enums import ValueKind
from simulator.source_ids import (
    HASHIMOTO_SOURCE_ID,
    RICHTER_CAI_SOURCE_ID,
    SOSSI_SOURCE_ID as _SOSSI_SOURCE_ID,
)
from simulator.chemistry.kernel.capabilities import ChemistryIntent
from simulator.physical_constants import (
    ATM_PA_DECIMAL,
    CELSIUS_TO_KELVIN_OFFSET,
    GAS_CONSTANT,
    PA_PER_BAR,
    _SECONDS_PER_MINUTE,
)
from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView


_SECONDS_PER_HOUR = 3_600.0
_OZAWA_FORSTERITE = "ozawa-2012-forsterite-vacuum-evaporation"
_OXYGEN_CHANNELS = frozenset({"O", "O2"})
_OXYGEN_TRAJECTORY_TRUNCATION_REASON = (
    "residue_trajectory_truncated_oxygen_channels_missing"
)
_HASHIMOTO_PRIMARY_ALPHA_ARM = "alpha_common_unity_sensitivity"
_HASHIMOTO_PRIMARY_GEOMETRY = "sphere_shrinking"
_HASHIMOTO_GEOMETRIES = (
    "sphere_constant",
    "sphere_shrinking",
    "disk_4mm_constant",
)
_HASHIMOTO_DENSITY_KG_M3 = 2_700.0
_HASHIMOTO_N_CAP = 256
_HASHIMOTO_REFINEMENT_TOLERANCE_WT_PCT = 0.05
_HASHIMOTO_DENSITY_SOURCE = (
    "labelled 2700 kg/m3 fallback from the r2 geometry sensitivity probe; "
    "not printed by Hashimoto"
)
_HASHIMOTO_SCHEDULE_SOURCE = {
    "kind": "isothermal_hold",
    "assumption": (
        "sample introduction after the crucible reaches the prescribed setpoint; "
        "hold at the Table 2 temperature for its printed duration; the unprinted "
        "throw transient is omitted"
    ),
    "locator": {
        "page": 4,
        "pdf_page_index": 3,
        "published_page": 114,
        "table": "2",
        "section": "Experimental conditions and procedures",
    },
}
_HASHIMOTO_COMMON_UNITY_SOURCE = (
    "Hashimoto assumed alpha_i/alpha_j = 1 only; absolute alpha=1 is a "
    "declared sensitivity choice, not an author-established kinetic model"
)


class ResidueInventoryRefusal(ValueError):
    """Typed absence or invalid input at the residue integration boundary."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


def _has_oxygen_channel(species: Iterable[str]) -> bool:
    return bool(_OXYGEN_CHANNELS.intersection(species))


def _classify_residue_step(
    returned_keys: Iterable[str],
    active_parent_channels: Iterable[str],
    has_flux: bool,
    *,
    buffered: bool,
) -> str:
    """Classify an accepted response against active parent channels and buffer."""
    returned = {str(species) for species in returned_keys}
    active_parents = {str(species) for species in active_parent_channels}
    parent_returned = bool(returned & active_parents)
    # Configured O/O2 can still carry loss after the last metal disappears.
    if _has_oxygen_channel(returned) or (parent_returned and buffered):
        return "CONTINUE"
    if parent_returned:
        return "OXYGEN_TRUNCATION" if has_flux else "OXYGEN_MISSING_REFUSE"
    return "OMITTED_AFTER_FLUX" if has_flux else "OMITTED_NO_FLUX_REFUSE"


class _ResidueChannelOmittedDuringRun(RuntimeError):
    """An active OpenIMCC channel disappeared during integration."""

    def __init__(self, species: str) -> None:
        super().__init__(species)
        self.species = species


class ResidueEngineNonconvergence(RuntimeError):
    """An engine failed to converge at a valid residue composition."""

    reason = "engine_nonconvergence"

    def __init__(
        self,
        engine: str,
        detail: str,
        *,
        composition_mol: Mapping[str, float] | None = None,
        step: int | None = None,
        time_reached_s: float | None = None,
        retry: str | None = None,
        reason: str = "engine_nonconvergence",
    ) -> None:
        super().__init__(detail)
        self.reason = reason
        self.engine = engine
        self.detail = detail
        self.composition_mol = (
            dict(composition_mol) if composition_mol is not None else None
        )
        self.step = step
        self.time_reached_s = time_reached_s
        self.retry = retry

    def as_record(self) -> dict[str, object]:
        return {
            "reason": self.reason,
            "engine": self.engine,
            "composition_mol": self.composition_mol,
            "step": self.step,
            "time_reached_s": self.time_reached_s,
            "message": self.detail,
            "retry": self.retry,
        }


class IsolatedOpenImccWorkerError(RuntimeError):
    """OpenIMCC exception reported across the residue worker pipe.

    The child sends the class name and the message, not the package
    ``code``. ``error_name`` is that class name. Deterministic input
    names are stored by ``_cached_isolated_openimcc_state``; callers
    still see this exception after a hit.
    """

    def __init__(self, error_name: str, detail: str) -> None:
        self.error_name = str(error_name)
        self.detail = str(detail)
        super().__init__(f"isolated OpenIMCC {self.error_name}: {self.detail}")


class ResidueEngineTransportError(ResidueEngineNonconvergence):
    """Infrastructure failure moving an engine result across its worker pipe."""

    def __init__(self, detail: str) -> None:
        super().__init__("openimcc", detail, reason="engine_transport_error:openimcc")


_OPENIMCC_EVALUATION_WORKER_STARTUP_TIMEOUT_S = 120.0
# Each step of worker teardown waits this long. The ladder is sentinel,
# SIGTERM, then SIGKILL. An unbounded join here deadlocks interpreter
# exit when the child ignores SIGTERM and stays in recv.
_OPENIMCC_WORKER_SHUTDOWN_JOIN_S = 1.0


def _openimcc_evaluation_worker(connection, evaluate) -> None:
    try:
        from simulator.melt_backend.openimcc_bridge import OpenImccBridgeResult

        connection.send(("ready",))
    except BaseException as exc:  # noqa: BLE001 - report startup failures to parent
        try:
            connection.send(("startup_error", type(exc).__name__, str(exc)))
        except (BrokenPipeError, EOFError, OSError):
            pass
        connection.close()
        return
    while True:
        kwargs = connection.recv()
        if kwargs is None:
            break
        try:
            result = evaluate(**kwargs)
            if isinstance(result, OpenImccBridgeResult):
                connection.send((True, "openimcc_bridge_result", result.to_transport()))
            else:
                connection.send((True, "value", result))
        except BaseException as exc:  # noqa: BLE001 - report worker failures to parent
            connection.send((False, type(exc).__name__, str(exc)))
    connection.close()


_OPENIMCC_EVALUATION_WORKER = None


def _openimcc_process_pid(process: Any) -> int | None:
    try:
        pid = process.pid
    except (AssertionError, AttributeError, ValueError):
        return None
    if pid is None:
        return None
    return int(pid)


def _openimcc_process_alive(process: Any) -> bool:
    if _openimcc_process_pid(process) is None:
        return False
    try:
        return bool(process.is_alive())
    except (AssertionError, ValueError, OSError):
        return False


def _join_openimcc_process(process: Any, timeout_s: float) -> None:
    if _openimcc_process_pid(process) is None:
        return
    try:
        process.join(timeout=timeout_s)
    except (AssertionError, ValueError, OSError):
        return


def _shutdown_openimcc_worker(
    process: Any,
    connection: Any = None,
    *,
    join_timeout_s: float = _OPENIMCC_WORKER_SHUTDOWN_JOIN_S,
) -> None:
    """Reap one OpenIMCC worker. Every wait is bounded.

    SIGTERM is not enough to finish the child: it can mask or ignore the
    signal and remain blocked in ``connection.recv``. The following
    ``join()`` with no timeout then never returns, including from atexit.
    multiprocessing's own exit handler also ``join()``s whatever is still
    alive, so this must return only after the child is dead or the last
    bounded wait has elapsed.
    """
    if _openimcc_process_alive(process) and connection is not None:
        try:
            connection.send(None)
        except (BrokenPipeError, EOFError, OSError):
            pass
    _join_openimcc_process(process, join_timeout_s)
    if _openimcc_process_alive(process):
        try:
            process.terminate()
        except (AttributeError, OSError, ValueError):
            pass
        _join_openimcc_process(process, join_timeout_s)
    if _openimcc_process_alive(process):
        try:
            process.kill()
        except (AttributeError, OSError, ValueError):
            pass
        _join_openimcc_process(process, join_timeout_s)


def _close_openimcc_evaluation_worker() -> None:
    global _OPENIMCC_EVALUATION_WORKER
    worker = _OPENIMCC_EVALUATION_WORKER
    _OPENIMCC_EVALUATION_WORKER = None
    if worker is None:
        return
    process, connection, _evaluate = worker
    try:
        _shutdown_openimcc_worker(process, connection)
    finally:
        connection.close()


atexit.register(_close_openimcc_evaluation_worker)
# Runs inside multiprocessing's exit handler, before that handler's
# unbounded join, even when get_logger() has moved that handler ahead of
# the atexit registration above.
Finalize(None, _close_openimcc_evaluation_worker, exitpriority=10)


def _evaluate_openimcc_isolated(
    evaluate: Callable[..., Any], *, timeout_s: float, **kwargs: Any
) -> Any:
    """Run one residue-engine call in a killable process with a hard deadline."""
    global _OPENIMCC_EVALUATION_WORKER
    worker = _OPENIMCC_EVALUATION_WORKER
    if worker is not None and (
        not worker[0].is_alive() or worker[2] is not evaluate
    ):
        _close_openimcc_evaluation_worker()
        worker = None
    if worker is None:
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=True)
        process = context.Process(
            target=_openimcc_evaluation_worker,
            args=(child, evaluate),
            daemon=True,
        )
        try:
            # Spawn re-imports __main__; score_store scripts need an __main__ guard.
            process.start()
        except Exception as exc:
            try:
                _shutdown_openimcc_worker(process, parent)
            except (AssertionError, OSError, ValueError):
                pass
            try:
                process.close()
            except (AssertionError, OSError, ValueError):
                pass
            finally:
                parent.close()
                child.close()
                _OPENIMCC_EVALUATION_WORKER = None
            raise ResidueEngineTransportError(
                f"OpenIMCC worker failed to start: {exc}"
            ) from exc
        child.close()
        worker = (process, parent, evaluate)
        _OPENIMCC_EVALUATION_WORKER = worker
        if not parent.poll(_OPENIMCC_EVALUATION_WORKER_STARTUP_TIMEOUT_S):
            _close_openimcc_evaluation_worker()
            raise ResidueEngineTransportError(
                "OpenIMCC worker readiness timed out after "
                f"{_OPENIMCC_EVALUATION_WORKER_STARTUP_TIMEOUT_S:g}s"
            )
        try:
            startup = parent.recv()
        except (EOFError, OSError) as exc:
            _close_openimcc_evaluation_worker()
            raise ResidueEngineTransportError(
                f"OpenIMCC worker exited before readiness: {exc}"
            ) from exc
        if startup != ("ready",):
            _close_openimcc_evaluation_worker()
            if (
                isinstance(startup, tuple)
                and len(startup) == 3
                and startup[0] == "startup_error"
            ):
                raise ResidueEngineTransportError(
                    f"OpenIMCC worker startup failed: {startup[1]}: {startup[2]}"
                )
            raise ResidueEngineTransportError(
                f"unexpected OpenIMCC worker startup response: {startup!r}"
            )
    process, parent, _evaluate = worker
    try:
        try:
            parent.send(kwargs)
        except (OSError, TypeError, ValueError) as exc:
            raise ResidueEngineTransportError(str(exc)) from exc
        if not parent.poll(timeout_s):
            _close_openimcc_evaluation_worker()
            raise TimeoutError(f"OpenIMCC call timed out after {timeout_s:g}s")
        try:
            response = parent.recv()
        except (EOFError, OSError) as exc:
            raise ResidueEngineTransportError(str(exc)) from exc
        if response[0]:
            result_kind, payload = response[1:]
            if result_kind == "openimcc_bridge_result":
                from simulator.melt_backend.openimcc_bridge import OpenImccBridgeResult

                try:
                    return OpenImccBridgeResult.from_transport(payload)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ResidueEngineTransportError(str(exc)) from exc
            return payload
        error_name, detail = response[1:]
        if error_name in {"PicklingError", "TypeError", "AttributeError"} and (
            "pickl" in str(detail).lower() or "serializ" in str(detail).lower()
        ):
            raise ResidueEngineTransportError(str(detail))
        if error_name == "ImccNonconvergenceError":
            raise ResidueEngineNonconvergence("openimcc", str(detail))
        raise IsolatedOpenImccWorkerError(error_name, str(detail))
    finally:
        if not process.is_alive():
            _close_openimcc_evaluation_worker()


def _cached_isolated_openimcc_state(
    composition_mol: Mapping[str, float],
    temperature_K: float,
    *,
    timeout_s: float,
    allow_extrapolation: bool,
    allow_out_of_envelope: bool,
) -> Any:
    """Cache one isolated OpenIMCC evaluation and re-raise a stored refusal.

    Both residue pressure models call this. A deterministic input refusal
    is stored, then raised again so the caller still sees the worker error.
    Nonconvergence, transport errors, and timeouts propagate unstored.
    """

    from simulator.engine_cache import CACHEABLE_REFUSAL_CODES, cached_engine_call
    from simulator.melt_backend import openimcc_bridge
    from simulator.melt_backend.openimcc_bridge import (
        ISOLATED_OPENIMCC_CACHEABLE_ERRORS,
        OpenImccBridgeResult,
        _evaluate_request_vector,
    )

    def solve() -> Any:
        try:
            return _evaluate_openimcc_isolated(
                openimcc_bridge._evaluate_uncached,
                timeout_s=timeout_s,
                composition_mol=composition_mol,
                temperature_K=temperature_K,
                allow_extrapolation=allow_extrapolation,
                allow_out_of_envelope=allow_out_of_envelope,
            ).to_hot()
        except IsolatedOpenImccWorkerError as exc:
            code = ISOLATED_OPENIMCC_CACHEABLE_ERRORS.get(exc.error_name)
            if code is None or code not in CACHEABLE_REFUSAL_CODES:
                raise
            return {
                "status": "refusal",
                "refusal_reason": code,
                "engine_status": "out_of_domain",
                "detail": exc.detail,
            }

    payload = cached_engine_call(
        "openimcc",
        _evaluate_request_vector(
            composition_mol=composition_mol,
            temperature_K=temperature_K,
            allow_extrapolation=allow_extrapolation,
            allow_out_of_envelope=allow_out_of_envelope,
        ),
        solve,
    )
    if (
        isinstance(payload, Mapping)
        and payload.get("status") == "refusal"
        and payload.get("refusal_reason")
    ):
        code = str(payload["refusal_reason"])
        error_name = next(
            (
                name
                for name, mapped in ISOLATED_OPENIMCC_CACHEABLE_ERRORS.items()
                if mapped == code
            ),
            code,
        )
        raise IsolatedOpenImccWorkerError(
            error_name, str(payload.get("detail") or ""),
        )
    return OpenImccBridgeResult.from_hot(payload)


def _component_exhaustion_floor_mol(sample_total_mol: float) -> float:
    """Set the oxide cutoff to sqrt(binary64 epsilon), with a 16-ULP floor."""
    total = float(sample_total_mol)
    if not math.isfinite(total) or total <= 0.0:
        raise ResidueInventoryRefusal("residue_inventory_invalid")
    return max(math.sqrt(math.ulp(1.0)) * total, 16.0 * math.ulp(total))


@dataclass(frozen=True)
class ResidueChannel:
    """Runtime evaporation channel data needed by oxygen and flux kernels."""

    species: str
    formula: str
    parent_oxide: str | None
    alpha: float
    alpha_source: str

    def __post_init__(self) -> None:
        # OpenIMCC represents parentless gas channels (notably O2) with an
        # empty parent token. Keep the record's optional-parent contract
        # canonical so downstream mass accounting never parses "" as a formula.
        if self.parent_oxide == "":
            object.__setattr__(self, "parent_oxide", None)


def _assumed_unity_alpha_channel(
    species: str,
    parent_oxide: str | None,
    alpha_source: str,
    *,
    disclosure: Mapping[str, Any] | None = None,
) -> tuple[ResidueChannel, dict[str, Any]]:
    """Own the alpha=1 assumption and its per-channel disclosure."""
    if not isinstance(alpha_source, str) or not alpha_source.strip():
        raise ResidueInventoryRefusal(
            "residue_alpha_source_missing", f"alpha source missing for {species!r}"
        )
    channel = ResidueChannel(species, species, parent_oxide, 1.0, alpha_source)
    record: dict[str, Any] = {
        "channel": species,
        "alpha_value": 1.0,
        "alpha_assumed": True,
        "alpha_source": alpha_source,
    }
    record.update(disclosure or {})
    return channel, record


@dataclass(frozen=True)
class ResidueInventoryResult:
    residue_mol: Mapping[str, float]
    evaporated_mol: Mapping[str, float]
    pO2_bar_by_step: tuple[float | None, ...]
    pO2_balance_bracket_boundary_by_step: tuple[
        OxygenBalanceBracketBoundary | None, ...
    ]
    pO2_balance_floor_steps: int
    pO2_balance_floor_first_step: int | None
    pO2_balance_floor_time_fraction: float
    pO2_balance_floor_time_s: float
    pO2_balance_floor_pO2_bar: float | None
    atom_closure_mol: Mapping[str, float]
    buffer_oxygen_exchange_mol: float = 0.0
    trajectory: tuple[ResidueTrajectoryPoint, ...] = ()


@dataclass(frozen=True)
class ResidueTrajectoryPoint:
    elapsed_s: float
    temperature_K: float
    residue_mol: Mapping[str, float]
    evaporated_mol: Mapping[str, float]
    buffer_oxygen_exchange_mol: float


@dataclass(frozen=True)
class ResidueMassLossPrediction:
    mass_loss_fraction: float
    engine_flags: tuple[str, ...]
    engine_metadata: Mapping[str, str]
    # Present only when the caller asked for the residue assay. Mass-loss
    # callers leave both empty so their numeric result is unchanged.
    composition_wt_pct: Mapping[str, float] | None = None
    final_inventory_mol: Mapping[str, float] | None = None


@dataclass(frozen=True)
class _MassLossMethodDecision:
    method: str
    regime: str
    assumption: str | None = None
    total_pressure_Pa: float | None = None
    pressure_is_bound: bool = False
    species_backpressure_Pa: float | None = None
    carrier_pressure_Pa: float | None = None
    carrier_gas: str | None = None
    buffered_fO2_log: float | None = None
    pressure_assumption: str | None = None
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class _HashimotoGeometryIntegration:
    composition_wt_pct: dict[str, float]
    trajectory: tuple[ResidueTrajectoryPoint, ...]
    pO2_steps: tuple[float, ...]
    exhaustion_notices: tuple[dict[str, float | int | str], ...]
    refusal: ResidueEngineNonconvergence | None
    atom_closure: dict[str, float]
    inventory_mol: dict[str, float]
    evaporated_mol: Mapping[str, float]
    pO2_balance_floor: dict[str, float | int | None]

    def __iter__(self):
        # Cohort callers unpack six results, with the balance floor last.
        # len() stays 5 so index 3 is still the refusal for the sequence test.
        yield self.composition_wt_pct
        yield self.pO2_steps
        yield self.exhaustion_notices
        yield self.refusal
        yield self.atom_closure
        yield self.pO2_balance_floor

    def __getitem__(self, index: int | slice) -> object:
        return tuple(self)[index]

    def __len__(self) -> int:
        return 5


@dataclass(frozen=True)
class _HashimotoRunSetup:
    experiment_id: str
    temperature_K: float
    duration_s: float
    sample_mass_kg: float
    total_pressure_Pa: float
    starting_composition_wt_pct: Mapping[str, Any]
    initial_inventory_mol: dict[str, float]
    steps: int
    geometry_areas: dict[str, float]
    gas_channels: tuple[Any, ...]
    liquid_rows: tuple[dict[str, Any], ...]
    common_channels: tuple[ResidueChannel, ...]
    common_alpha_records: tuple[dict[str, Any], ...]
    common_liquid_rows: tuple[dict[str, Any], ...]
    catalog_matches: Mapping[str, tuple[str, Mapping[str, Any]]]
    alpha_specs: Mapping[str, Any]
    pressure_model_factory: Callable[
        [_ResidueOmissionTrajectory], Callable[..., Mapping[str, float]]
    ]
    engine_floor_inversion_diagnostics: dict[str, dict[str, object]]


@dataclass
class _ResidueOmissionTrajectory:
    """Mutable omission record owned by one physical residue trajectory."""

    omitted_channels: set[str] = field(default_factory=set)
    omitted_channels_by_parent: defaultdict[str | None, set[str]] = field(
        default_factory=lambda: defaultdict(set)
    )
    engine_notice_texts: set[str] = field(default_factory=set)
    omission_notices: list[Any] = field(default_factory=list)
    noticed_pressure_omissions: set[str] = field(default_factory=set)
    below_threshold_flux_omission_notices: list[Any] = field(default_factory=list)
    below_threshold_flux_records: defaultdict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    first_by_channel: dict[str, dict[str, object]] = field(default_factory=dict)
    has_flux: bool = False
    truncated: bool = False
    truncation_reason: str | None = None
    truncation_step: int | None = None
    knudsen_result: Any | None = None

    def record_omissions(
        self, missing: Iterable[str], parents: Mapping[str, str | None],
    ) -> None:
        for species in missing:
            self.omitted_channels.add(species)
            self.omitted_channels_by_parent[parents.get(species)].add(species)


def _residue_any_trajectory_omitted(
    trajectories: Mapping[str, _ResidueOmissionTrajectory],
) -> bool:
    """Whether any accepted sensitivity arm needs omission provenance."""
    return any(trajectory.omitted_channels for trajectory in trajectories.values())


_SOSSI_PRESSURE_ORIGIN = "Sossi residue pressure adapter"
_BELOW_THRESHOLD_FLUX_ORIGIN = "provider:builtin_hkl:below_threshold_flux_excluded"


def _below_threshold_flux_notice_records_by_geometry(
    trajectories: Mapping[str, _ResidueOmissionTrajectory],
    *,
    exclude: Sequence[str] = (),
) -> dict[str, list[dict[str, str]]]:
    excluded = set(exclude)
    result = {}
    for geometry, trajectory in trajectories.items():
        if geometry in excluded:
            continue
        records = [
            {
                "kind": str(notice.kind.value),
                "reason": str(notice.reason),
                "origin": str(notice.origin),
            }
            for notice in trajectory.below_threshold_flux_omission_notices
            if notice.origin in {_BELOW_THRESHOLD_FLUX_ORIGIN, _SOSSI_PRESSURE_ORIGIN}
        ]
        if records:
            result[geometry] = records
    return result


@dataclass(frozen=True)
class _HashimotoResiduePrediction:
    """One run and alpha arm, with the declared geometry sensitivity surface."""

    experiment_id: str
    alpha_arm: str
    primary_geometry_policy_id: str
    primary_oxide_wt_pct: Mapping[str, float]
    geometry_oxide_wt_pct: Mapping[str, Mapping[str, float]]
    sensitivity_band_wt_pct: Mapping[str, tuple[float, float]]
    initial_inventory_mol: Mapping[str, float]
    primary_inventory_mol: Mapping[str, float] | None
    trajectory: tuple[ResidueTrajectoryPoint, ...]
    provenance: Mapping[str, object]


@dataclass(frozen=True)
class _SossiResiduePrediction:
    experiment_id: str
    primary_element_ppm: Mapping[str, float]
    geometry_element_ppm: Mapping[str, Mapping[str, float]]
    sensitivity_band_ppm: Mapping[str, tuple[float, float]]
    channel_missing_elements: tuple[str, ...]
    provenance: Mapping[str, object]


@dataclass(frozen=True)
class _ChannelTerms:
    source: ResidueChannel
    molar_mass_kg_mol: float
    atom_counts: Mapping[str, float]
    parent_moles_per_product: float
    parent_oxygen_demand: float
    oxide_per_product_kg: float
    o2_per_product_kg: float

    def is_active(self, inventory: Mapping[str, float]) -> bool:
        """Parentless oxygen stays active, including the gas pack's '' token."""
        return (
            self.parent_moles_per_product == 0.0
            or inventory.get(self.source.parent_oxide or "", 0.0) > 0.0
        )


def _require_active_residue_pressures(
    pressure_model: Callable[..., Mapping[str, float]],
    terms: Sequence[_ChannelTerms],
    inventory: Mapping[str, float],
    pressures: Mapping[str, float],
) -> None:
    missing = tuple(
        term.source.species
        for term in terms
        if term.is_active(inventory) and term.source.species not in pressures
    )
    if not missing:
        return
    if getattr(pressure_model, "engine", None) == "openimcc":
        raise _ResidueChannelOmittedDuringRun(missing[0])
    raise ResidueInventoryRefusal("channel_missing", ",".join(missing))


def _formula_terms(formula_text: str) -> tuple[dict[str, float], float]:
    try:
        formula = parse_formula(formula_text)
        atoms = {str(element): float(count) for element, count in formula.elements.items()}
        molar_mass = float(formula.molar_mass_kg_per_mol())
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise ResidueInventoryRefusal(
            "residue_formula_invalid", f"invalid formula {formula_text!r}: {exc}"
        ) from exc
    if (
        not atoms
        or not math.isfinite(molar_mass)
        or molar_mass <= 0.0
        or any(not math.isfinite(value) or value <= 0.0 for value in atoms.values())
    ):
        raise ResidueInventoryRefusal(
            "residue_formula_invalid", f"formula {formula_text!r} is not finite and positive"
        )
    return atoms, molar_mass


def _channel_terms(
    channels: Sequence[ResidueChannel], *, require_oxygen_channels: bool = True
) -> tuple[_ChannelTerms, ...]:
    terms: list[_ChannelTerms] = []
    seen: set[str] = set()
    for channel in channels:
        if not channel.species or channel.species in seen:
            raise ResidueInventoryRefusal(
                "residue_channel_invalid", f"missing or duplicate channel {channel.species!r}"
            )
        seen.add(channel.species)
        if (
            not math.isfinite(float(channel.alpha))
            or float(channel.alpha) < 0.0
            or float(channel.alpha) > 1.0
        ):
            raise ResidueInventoryRefusal(
                "residue_alpha_invalid", f"alpha for {channel.species!r} must be in [0, 1]"
            )
        if not isinstance(channel.alpha_source, str) or not channel.alpha_source.strip():
            raise ResidueInventoryRefusal(
                "residue_alpha_source_missing", f"alpha source missing for {channel.species!r}"
            )
        atom_counts, molar_mass = _formula_terms(channel.formula)
        parent_moles_per_product = 0.0
        parent_oxygen_demand = 0.0
        oxide_per_product_kg = 0.0
        o2_per_product_kg = 0.0
        if channel.parent_oxide:
            parent_atoms, parent_molar_mass = _formula_terms(channel.parent_oxide)
            gas_metals = {
                element: count
                for element, count in atom_counts.items()
                if element != "O"
            }
            parent_metals = {
                element: count
                for element, count in parent_atoms.items()
                if element != "O"
            }
            if not gas_metals or set(gas_metals) != set(parent_metals):
                raise ResidueInventoryRefusal(
                    "residue_stoichiometry_invalid",
                    f"{channel.species!r} and parent {channel.parent_oxide!r} do not share the same non-oxygen elements",
                )
            ratios = [gas_metals[element] / parent_metals[element] for element in gas_metals]
            parent_moles_per_product = ratios[0]
            if any(
                not math.isclose(ratio, parent_moles_per_product, rel_tol=1.0e-12, abs_tol=1.0e-14)
                for ratio in ratios[1:]
            ):
                raise ResidueInventoryRefusal(
                    "residue_stoichiometry_invalid",
                    f"{channel.species!r} does not preserve parent non-oxygen atom ratios",
                )
            parent_oxygen_demand = parent_moles_per_product * parent_atoms.get("O", 0.0)
            oxide_per_product_kg = parent_moles_per_product * parent_molar_mass / molar_mass
            oxygen_difference = parent_oxygen_demand - atom_counts.get("O", 0.0)
            _oxygen_atoms, oxygen_molar_mass = _formula_terms("O2")
            o2_per_product_kg = (
                oxygen_difference * 0.5 * oxygen_molar_mass / molar_mass
            )
            if not math.isclose(
                oxide_per_product_kg,
                1.0 + o2_per_product_kg,
                rel_tol=1.0e-6,
                abs_tol=1.0e-9,
            ):
                raise ResidueInventoryRefusal(
                    "residue_stoichiometry_invalid",
                    f"{channel.species!r} mass and atom stoichiometry disagree",
                )
        elif channel.species not in _OXYGEN_CHANNELS:
            raise ResidueInventoryRefusal(
                "residue_parent_missing",
                f"evaporation channel {channel.species!r} has no parent oxide",
            )
        terms.append(
            _ChannelTerms(
                source=channel,
                molar_mass_kg_mol=molar_mass,
                atom_counts=atom_counts,
                parent_moles_per_product=parent_moles_per_product,
                parent_oxygen_demand=parent_oxygen_demand,
                oxide_per_product_kg=oxide_per_product_kg,
                o2_per_product_kg=o2_per_product_kg,
            )
        )
    if not terms:
        raise ResidueInventoryRefusal("residue_channels_missing")
    if require_oxygen_channels and not _has_oxygen_channel(seen):
        raise ResidueInventoryRefusal(
            "residue_oxygen_channels_missing", "vacuum closure requires an O or O2 channel"
        )
    return tuple(terms)


def _atom_totals(
    residue_mol: Mapping[str, float], evaporated_mol: Mapping[str, float]
) -> dict[str, float]:
    totals: defaultdict[str, float] = defaultdict(float)
    for species, amount in (*residue_mol.items(), *evaporated_mol.items()):
        atoms, _molar_mass = _formula_terms(species)
        for element, count in atoms.items():
            totals[element] += float(amount) * count
    return dict(totals)


def _residue_oxygen_channels(
    terms: Sequence[_ChannelTerms], inventory: Mapping[str, float],
) -> tuple[_VacuumOxygenChannel, ...]:
    return tuple(
        _VacuumOxygenChannel(
            species=term.source.species,
            molar_mass_kg_per_mol=term.molar_mass_kg_mol,
            oxygen_atoms=term.atom_counts.get("O", 0.0),
            parent_oxygen_demand=term.parent_oxygen_demand,
            pO2_exponent=(term.atom_counts.get("O", 0.0) - term.parent_oxygen_demand) / 2.0,
            alpha=float(term.source.alpha),
            alpha_source=term.source.alpha_source,
            active=term.is_active(inventory),
        )
        for term in terms
    )

def _check_residue_atom_residual(element, residual, scale, context):
    """Shared atom-conservation acceptance; callers retain their arithmetic."""
    if abs(residual) > max(1.0e-15, 5.0e-12 * scale):
        raise ResidueInventoryRefusal(
            "residue_atom_balance_failed",
            f"{element} atom residual {residual:.17g} mol {context}",
        )


def _residue_atom_closure(
    initial_totals,
    final_totals,
    buffer_oxygen_exchange_mol=0.0,
    exhausted_totals=None,
):
    """One scale-aware atom-closure check for both residue paths.

    Exhausted moles are a separate left-associative term. Folding them into
    the final total first cancels the sub-ulp oxygen residual.
    """
    exhausted_totals = exhausted_totals or {}
    elements = set(initial_totals) | set(final_totals) | set(exhausted_totals)
    closure = {}
    for element in sorted(elements):
        residual = initial_totals.get(element, 0.0) - final_totals.get(element, 0.0)
        exhausted = exhausted_totals.get(element, 0.0)
        if exhausted:
            residual -= exhausted
        if element == "O":
            residual += buffer_oxygen_exchange_mol
        closure[element] = residual
        compared_final = (
            abs(final_totals.get(element, 0.0) + exhausted)
            if exhausted
            else abs(final_totals.get(element, 0.0))
        )
        scale = max(
            abs(initial_totals.get(element, 0.0)),
            compared_final,
            1.0e-300,
        )
        _check_residue_atom_residual(
            element, residual, scale, "exceeds scale-aware tolerance"
        )
    return closure


def _finite_step_fluxes(
    terms: Sequence[_ChannelTerms],
    inventory_mol: Mapping[str, float],
    *,
    temperature_K: float,
    area_m2: float,
    pressures_Pa: Mapping[str, float],
    background_pressure_Pa: float = 0.0,
    carrier_pressure_Pa: float | None = None,
    carrier_gas: str = "N2",
    gas_film_length_m: float | None = None,
    include_below_threshold: bool = False,
    include_subthreshold_fluxes: bool = True,
    subthreshold_rates_kg_hr_out: dict[str, float] | None = None,
) -> dict[str, float]:
    """Run the authoritative HKL provider at the solved channel pressures."""
    parent_channels = [
        term for term in terms
        if term.parent_moles_per_product > 0.0 and term.source.alpha > 0.0
    ]
    if not parent_channels:
        return {}
    total_carrier_pressure_Pa = (
        background_pressure_Pa
        if carrier_pressure_Pa is None
        else float(carrier_pressure_Pa)
    )
    gas_resistance_enabled = carrier_pressure_Pa is not None and total_carrier_pressure_Pa > 0.0
    if gas_resistance_enabled and gas_film_length_m is None:
        raise ResidueInventoryRefusal("residue_gas_film_length_not_stated")
    provider = BuiltinEvaporationFluxProvider()
    request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": dict(inventory_mol)},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=total_carrier_pressure_Pa / PA_PER_BAR,
        control_inputs={
            "vapour_batch_flux_pressures_Pa": {
                term.source.species: _net_evaporation_pressure_Pa(
                    float(pressures_Pa[term.source.species]), background_pressure_Pa
                )
                for term in parent_channels
            },
            "overhead_partials_Pa": {
                term.source.species: 0.0 for term in parent_channels
            },
            "molar_mass_kg_mol": {
                term.source.species: term.molar_mass_kg_mol for term in parent_channels
            },
            "stoich_by_species": {
                term.source.species: {
                    "parent_oxide": term.source.parent_oxide,
                    "oxide_per_product_kg": term.oxide_per_product_kg,
                    "O2_per_product_kg": term.o2_per_product_kg,
                }
                for term in parent_channels
            },
            "available_oxide_kg": {
                term.source.species: float(inventory_mol.get(term.source.parent_oxide or "", 0.0))
                * _formula_terms(term.source.parent_oxide or "")[1]
                for term in parent_channels
            },
            "melt_surface_area_m2": area_m2,
            "alpha": {
                term.source.species: float(term.source.alpha) for term in parent_channels
            },
            "evaporation_series_resistance": {
                "gas_resistance_enabled": gas_resistance_enabled,
                "melt_resistance_enabled": False,
            },
            "overhead_pressure_pa": total_carrier_pressure_Pa,
            "commanded_pressure_pa": total_carrier_pressure_Pa,
            "stir_factor": 0.0,
            **(
                {
                    "carrier_gas": carrier_gas,
                    "gas_film_length_m": gas_film_length_m,
                }
                if carrier_pressure_Pa is not None
                else {}
            ),
        },
    )
    result = provider.dispatch(request)
    diagnostic = dict(result.diagnostic or {})
    if str(result.status) != "ok":
        raise ResidueInventoryRefusal(
            "residue_flux_refused",
            f"builtin HKL provider returned {result.status}: {diagnostic}",
        )
    if diagnostic.get("missing_alpha"):
        raise ResidueInventoryRefusal(
            "missing_evaporation_alpha",
            f"catalog channels have no executable alpha: {sorted(diagnostic['missing_alpha'])}",
        )
    rates = dict(diagnostic.get("evaporation_flux_kg_hr") or {})
    if include_below_threshold:
        subthreshold_rates = (
            (diagnostic.get("below_threshold_evaporation_flux") or {}).get(
                "fluxes_kg_hr"
            )
            or {}
        )
        zero_net = diagnostic.get("zero_net_evaporation_flux") or {}
        recorded_zero_species = {
            str(species)
            for species, rate in zero_net.items()
            if isinstance(rate, (int, float))
            and not isinstance(rate, bool)
            and float(rate) == 0.0
        } if isinstance(zero_net, Mapping) else set()
        if include_subthreshold_fluxes:
            rates.update(subthreshold_rates)
        elif subthreshold_rates_kg_hr_out is not None:
            for species, rate in subthreshold_rates.items():
                species_key = str(species)
                numeric_rate = float(rate)
                if species_key in rates or species_key in recorded_zero_species:
                    continue
                if numeric_rate == 0.0:
                    rates[species_key] = 0.0
                elif numeric_rate > 0.0:
                    subthreshold_rates_kg_hr_out[species_key] = numeric_rate
        if isinstance(zero_net, Mapping):
            for species, rate in zero_net.items():
                if (
                    isinstance(rate, bool)
                    or not isinstance(rate, (int, float))
                    or float(rate) != 0.0
                ):
                    continue
                rates[str(species)] = 0.0
    return {str(species): float(rate) / _SECONDS_PER_HOUR for species, rate in rates.items()}


def _residue_oxygen_balance(
    terms,
    inventory,
    pressure_at,
    temperature,
    background_pressure_Pa=0.0,
    on_accepted_evaluation=None,
):
    """The shared channel stoichiometry and pressure-root call for both paths."""
    try:
        root_kwargs = {}
        if background_pressure_Pa:
            root_kwargs["background_pressure_Pa"] = background_pressure_Pa
        if on_accepted_evaluation is not None:
            root_kwargs["on_accepted_evaluation"] = on_accepted_evaluation
        return _solve_vacuum_oxygen_balance(
            pressure_at,
            _residue_oxygen_channels(terms, inventory),
            temperature_K=temperature,
            **root_kwargs,
        )
    except ResidueInventoryRefusal:
        raise
    except ValueError as exc:
        # The shared root still emits ValueError for this contract violation.
        # Preserve its distinction without changing that owner's acceptance.
        if str(exc).startswith("pressure law exponent mismatch for "):
            raise ResidueInventoryRefusal(
                "residue_pressure_law_exponent_mismatch", str(exc)
            ) from exc
        raise


def _integrate_residue_inventory_once(
    initial_inventory_mol: Mapping[str, float],
    channels: Sequence[ResidueChannel],
    pressure_model: Callable[[Mapping[str, float], float], Mapping[str, float]],
    *,
    temperature_K: float,
    duration_s: float,
    area_evolution_m2: Sequence[float] | None = None,
    buffered_fO2_log: float | None = None,
    background_pressure_Pa: float = 0.0,
    carrier_pressure_Pa: float | None = None,
    carrier_gas: str = "N2",
    gas_film_length_m: float | None = None,
) -> ResidueInventoryResult:
    """Integrate free evaporation with an engine-specific pressure callback.

    Premise: a vacuum melt loses gas while each vapor channel debits the oxide
    parent that supplies its non-oxygen atoms. At the start of every finite
    sub-step the callback evaluates that engine's pressure laws at trial
    ``log10(pO2 / bar)`` and the shared R1a balance selects the congruent root.
    The builtin HKL provider then evaluates
    ``J_i = alpha_i * (p_i - p_bulk,i) / sqrt(2*pi*M_i*R*T)`` in mol m^-2 s^-1;
    the explicit species background ceiling is subtracted once in the shared
    root and HKL driver (zero for open-sink callers). Optional carrier total
    pressure separately enables gas-film resistance; it does not become
    species back-pressure. The provider receives net driving pressures and
    the declared area, so its returned kg h^-1 is converted at the boundary
    back to mol s^-1.

    For a parent with inventory ``N`` mol and requested parent draw ``r`` mol
    s^-1, analytic depletion debits ``N * (1 - exp(-r*dt/N))`` mol during the
    step. Concurrent channels sharing a parent divide that debit in proportion
    to their HKL parent draw. Inventory and atom closure stay mol-native; gas
    mass is never subtracted as oxide mass. After those finite parent debits,
    the oxygen atom remainder is computed from the actual gas products and
    divided between O and O2 in the solved pressure-root flux ratio. This is
    the finite-step correction: ``nO_coproduct = Σ(nO_parent * parent_debit) -
    Σ(nO_gas * product_moles)`` and ``nO + 2*nO2 = nO_coproduct``. The frozen
    instantaneous O/O2 rates set only the partition ratio; they are not
    multiplied by dt and called the committed coproduct.

    Temperatures are K, pressure-model outputs are Pa, area is m^2, duration
    and areas are seconds and m^2, inventories and gas amounts are mol, and
    formula masses are kg mol^-1. A zero alpha or zero pressure gives zero
    channel flux; as dt tends to zero the analytic debit tends to ``r*dt``;
    for large dt no parent can be depleted below zero. Missing area evolution
    is a typed absence because the integrator must not choose geometry policy.
    """
    if area_evolution_m2 is None or len(area_evolution_m2) == 0:
        raise ResidueInventoryRefusal(
            "melt_surface_area_evolution_missing",
            "free evaporation requires an explicit per-step area evolution",
        )
    if not math.isfinite(background_pressure_Pa) or background_pressure_Pa < 0.0:
        raise ResidueInventoryRefusal("residue_background_pressure_invalid")
    if carrier_pressure_Pa is not None and (
        not math.isfinite(carrier_pressure_Pa) or carrier_pressure_Pa < 0.0
    ):
        raise ResidueInventoryRefusal("residue_carrier_pressure_invalid")
    if carrier_pressure_Pa is not None and carrier_pressure_Pa > 0.0:
        if gas_film_length_m is None or (
            not math.isfinite(gas_film_length_m) or gas_film_length_m <= 0.0
        ):
            raise ResidueInventoryRefusal("residue_gas_film_length_not_stated")
    temperature = float(temperature_K)
    duration = float(duration_s)
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ResidueInventoryRefusal("residue_temperature_invalid")
    if not math.isfinite(duration) or duration <= 0.0:
        raise ResidueInventoryRefusal("residue_duration_invalid")
    areas = tuple(float(area) for area in area_evolution_m2)
    if any(not math.isfinite(area) or area <= 0.0 for area in areas):
        raise ResidueInventoryRefusal("melt_surface_area_invalid")
    inventory = {str(species): float(amount) for species, amount in initial_inventory_mol.items()}
    if not inventory or any(not math.isfinite(value) or value < 0.0 for value in inventory.values()):
        raise ResidueInventoryRefusal("residue_inventory_invalid")
    buffered_logp = None if buffered_fO2_log is None else float(buffered_fO2_log)
    if buffered_logp is not None and (
        not math.isfinite(buffered_logp) or buffered_logp > 0.0
    ):
        raise ResidueInventoryRefusal("oxygen_condition_invalid")
    run_context = getattr(pressure_model, "_residue_step_context", None)
    try:
        base_step = int(run_context.get("step", 1)) if isinstance(run_context, Mapping) else 1
        base_time_s = float(run_context.get("time_s", 0.0)) if isinstance(run_context, Mapping) else 0.0
    except (TypeError, ValueError, OverflowError):
        base_step, base_time_s = 1, 0.0
    trajectory = getattr(pressure_model, "_residue_omission_trajectory", None)
    if not isinstance(trajectory, _ResidueOmissionTrajectory):
        trajectory = _ResidueOmissionTrajectory()
    original_channels = tuple(channels)

    def refresh_below_threshold_flux_notice() -> None:
        if (
            not isinstance(trajectory, _ResidueOmissionTrajectory)
            or not trajectory.below_threshold_flux_records
        ):
            return
        from simulator.battery.enums import NoticeKind, Quantity
        from simulator.battery.records import Notice

        disclosure = {
            species: {
                "records": records,
                "integrated_parent_mass_bound_kg": math.fsum(
                    record["parent_mass_bound_kg"] for record in records
                ),
            }
            for species, records in sorted(
                trajectory.below_threshold_flux_records.items()
            )
        }
        total_bound_kg = math.fsum(
            item["integrated_parent_mass_bound_kg"]
            for item in disclosure.values()
        )
        notice = Notice(
            kind=NoticeKind.INPUT_OMITTED,
            affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
            reason=(
                "below_threshold_flux_excluded; provider rates and integrated "
                "parent-mass bounds by species="
                f"{json.dumps(disclosure, sort_keys=True)}; "
                "reported total mass loss is a LOWER BOUND; excluded rates "
                f"could add at most {total_bound_kg:.17g} kg"
            ),
            origin=_BELOW_THRESHOLD_FLUX_ORIGIN,
        )
        pressure_notices = [
            existing
            for existing in _residue_below_threshold_omission_notices(
                pressure_model
            )
            if getattr(existing, "origin", None)
            != _BELOW_THRESHOLD_FLUX_ORIGIN
        ]
        pressure_notices.append(notice)
        trajectory.below_threshold_flux_omission_notices[:] = pressure_notices

    def zero_flux_result() -> ResidueInventoryResult:
        refresh_below_threshold_flux_notice()
        totals = _atom_totals(inventory, {})
        return ResidueInventoryResult(
            residue_mol=dict(inventory),
            evaporated_mol={},
            pO2_bar_by_step=(None,) * len(areas),
            pO2_balance_bracket_boundary_by_step=(None,) * len(areas),
            pO2_balance_floor_steps=0,
            pO2_balance_floor_first_step=None,
            pO2_balance_floor_time_fraction=0.0,
            pO2_balance_floor_time_s=0.0,
            pO2_balance_floor_pO2_bar=None,
            atom_closure_mol=_residue_atom_closure(totals, totals),
        )

    if trajectory.truncated:
        return zero_flux_result()

    def record_openimcc_omissions(species: set[str]) -> None:
        if not species:
            return
        omitted = getattr(pressure_model, "engine_omitted_channels", None)
        if not isinstance(omitted, set):
            omitted = set(omitted or ())
            pressure_model.engine_omitted_channels = omitted
        omitted.update(species)
        by_parent = getattr(
            pressure_model, "engine_omitted_channels_by_parent", None
        )
        if not isinstance(by_parent, dict):
            by_parent = defaultdict(set)
            pressure_model.engine_omitted_channels_by_parent = by_parent
        for channel in original_channels:
            if channel.species in species and channel.parent_oxide is not None:
                by_parent.setdefault(channel.parent_oxide, set()).add(channel.species)
        _record_openimcc_residue_omissions(
            pressure_model, trajectory=trajectory
        )

    if getattr(pressure_model, "engine", None) == "openimcc":
        pressure_model._residue_step_context = {
            "step": base_step,
            "time_s": base_time_s,
        }
        probe_logp = buffered_logp if buffered_logp is not None else -10.0
        previously_available = getattr(
            pressure_model, "engine_available_channels", None
        )
        known_available = (
            {str(species) for species in previously_available}
            if previously_available is not None
            else {channel.species for channel in original_channels}
        )
        available_species = {
            str(species) for species in pressure_model(inventory, probe_logp)
        }
        if previously_available is not None:
            available_species.intersection_update(previously_available)
        newly_omitted = known_available - available_species
        pressure_model.engine_available_channels = available_species
        record_openimcc_omissions(newly_omitted)
        channels = tuple(
            channel for channel in channels if channel.species in available_species
        )
        active_parent_channels = {
            channel.species
            for channel in original_channels
            if channel.parent_oxide is not None
            and inventory.get(channel.parent_oxide, 0.0) > 0.0
        }
        classification = _classify_residue_step(
            available_species,
            active_parent_channels,
            trajectory.has_flux,
            buffered=buffered_logp is not None,
        )
        if classification == "OMITTED_AFTER_FLUX":
            trajectory.truncated = True
            return zero_flux_result()
        if classification == "OMITTED_NO_FLUX_REFUSE":
            refusal = _openimcc_all_channels_omitted_refusal(
                pressure_model, original_channels
            )
            if refusal is None:
                refusal = ResidueInventoryRefusal(
                    "engine_omitted_all_channels",
                    _openimcc_residue_omission_reason(
                        tuple(sorted(newly_omitted)),
                        tuple(sorted(
                            getattr(pressure_model, "engine_notice_texts", ())
                            or ()
                        )),
                        getattr(
                            pressure_model,
                            "engine_omitted_first_by_channel",
                            None,
                        ),
                    ),
                )
            raise refusal
        if classification == "OXYGEN_TRUNCATION":
            _mark_oxygen_trajectory_truncated(
                pressure_model,
                trajectory,
                omitted_oxygen_channels=newly_omitted & _OXYGEN_CHANNELS,
            )
            return zero_flux_result()
        if classification == "OXYGEN_MISSING_REFUSE":
            raise ResidueInventoryRefusal(
                "residue_oxygen_channels_missing",
                "vacuum closure requires an O or O2 channel",
            )
    terms = _channel_terms(
        channels, require_oxygen_channels=buffered_logp is None
    )
    term_by_species = {term.source.species: term for term in terms}
    dt_s = duration / len(areas)
    evaporated: defaultdict[str, float] = defaultdict(float)
    snapshots: list[ResidueTrajectoryPoint] = []
    elapsed_s = 0.0
    pO2_steps: list[float | None] = []
    bracket_boundary_steps: list[OxygenBalanceBracketBoundary | None] = []
    buffer_oxygen_exchange_mol = 0.0
    returned_channels: set[str] | None = None

    def capture_step() -> None:
        nonlocal elapsed_s
        # Premise: each area sample advances one equal-duration interval.
        # Algebra: elapsed = elapsed + duration / number_of_intervals.
        # Unit check: s + s = s. Limiting case: one interval ends at duration.
        elapsed_s += dt_s
        snapshots.append(
            ResidueTrajectoryPoint(
                elapsed_s=elapsed_s,
                temperature_K=temperature,
                residue_mol=dict(inventory),
                evaporated_mol=dict(evaporated),
                buffer_oxygen_exchange_mol=buffer_oxygen_exchange_mol,
            )
        )

    def record_subthreshold_flux_bounds(
        rates_kg_hr: Mapping[str, float], area_index: int
    ) -> None:
        if not isinstance(trajectory, _ResidueOmissionTrajectory) or not rates_kg_hr:
            return
        for species, rate_kg_hr in rates_kg_hr.items():
            term = term_by_species[species]
            trajectory.below_threshold_flux_records[species].append(
                {
                    "step": base_step + area_index,
                    "time_s": base_time_s + (area_index + 1) * dt_s,
                    "rate_kg_hr": float(rate_kg_hr),
                    "parent_mass_bound_kg": (
                        float(rate_kg_hr)
                        / _SECONDS_PER_HOUR
                        * dt_s
                        * term.oxide_per_product_kg
                    ),
                }
            )

    def available_active_parent_terms() -> list[_ChannelTerms]:
        if getattr(pressure_model, "engine", None) == "openimcc":
            available = getattr(pressure_model, "engine_available_channels", None)
            omitted = set(
                getattr(pressure_model, "engine_omitted_channels", ()) or ()
            )
        else:
            available = None
            omitted = set()
        return [
            term
            for term in terms
            if term.source.species not in omitted
            and (available is None or term.source.species in available)
            and term.parent_moles_per_product > 0.0
            and term.source.alpha > 0.0
            and inventory.get(term.source.parent_oxide or "", 0.0) > 0.0
        ]

    def available_active_parent_channels() -> set[str]:
        return {
            channel.species
            for channel in channels
            if channel.parent_oxide is not None
            and inventory.get(channel.parent_oxide, 0.0) > 0.0
        }

    def omit_channel_for_later_flux(
        species: str, active_parent_channels: set[str]
    ) -> None:
        nonlocal channels, terms, term_by_species
        available = set(
            getattr(pressure_model, "engine_available_channels", ()) or ()
        )
        if returned_channels is None:
            newly_omitted = {species}
            if species not in available:
                raise ResidueInventoryRefusal("channel_missing", species)
        else:
            newly_omitted = available - returned_channels
            if species not in newly_omitted:
                raise ResidueInventoryRefusal("channel_missing", species)
        if not newly_omitted:
            raise ResidueInventoryRefusal("channel_missing", species)
        has_flux = trajectory.has_flux or any(
            amount > 0.0 for amount in evaporated.values()
        )
        accepted_returned_channels = (
            set() if returned_channels is None else returned_channels & available
        )
        classification = _classify_residue_step(
            accepted_returned_channels,
            active_parent_channels,
            has_flux,
            buffered=buffered_logp is not None,
        )
        available.difference_update(newly_omitted)
        pressure_model.engine_available_channels = available
        record_openimcc_omissions(newly_omitted)
        channels = tuple(channel for channel in channels if channel.species in available)
        if classification == "OMITTED_AFTER_FLUX":
            trajectory.has_flux = True
            trajectory.truncated = True
            channels = ()
            terms = ()
            term_by_species = {}
            return
        if classification == "OMITTED_NO_FLUX_REFUSE":
            refusal = _openimcc_all_channels_omitted_refusal(
                pressure_model, original_channels
            )
            if refusal is None:
                refusal = ResidueInventoryRefusal(
                    "engine_omitted_all_channels",
                    _openimcc_residue_omission_reason(
                        tuple(sorted(newly_omitted)),
                        tuple(sorted(
                            getattr(pressure_model, "engine_notice_texts", ())
                            or ()
                        )),
                        getattr(
                            pressure_model,
                            "engine_omitted_first_by_channel",
                            None,
                        ),
                    ),
                )
            raise refusal
        if classification == "OXYGEN_TRUNCATION":
            trajectory.has_flux = True
            _mark_oxygen_trajectory_truncated(
                pressure_model,
                trajectory,
                omitted_oxygen_channels=newly_omitted & _OXYGEN_CHANNELS,
            )
            channels = ()
            terms = ()
            term_by_species = {}
            return
        if classification == "OXYGEN_MISSING_REFUSE":
            raise ResidueInventoryRefusal(
                "residue_oxygen_channels_missing",
                "vacuum closure requires an O or O2 channel",
            )
        terms = (
            _channel_terms(
                channels, require_oxygen_channels=buffered_logp is None
            )
            if channels
            else ()
        )
        term_by_species = {term.source.species: term for term in terms}

    # Supplied channels define the supported pressure bundle. Root metadata
    # uses formula atom counts, matching R1a's (nO_gas - nO_parent) balance.
    for area_index, area_m2 in enumerate(areas):
        returned_channels = None
        if getattr(pressure_model, "engine", None) == "openimcc":
            pressure_model._residue_step_context = {
                "step": base_step + area_index,
                "time_s": base_time_s + area_index * dt_s,
            }
        active_parent_terms = available_active_parent_terms()
        if not active_parent_terms:
            pO2_steps.append(None)
            bracket_boundary_steps.append(None)
            capture_step()
            continue

        def pressure_at(log10_pO2_bar: float) -> Mapping[str, float]:
            nonlocal returned_channels
            engine_inventory = {
                species: amount
                for species, amount in inventory.items()
                if amount > 0.0
            }
            pressures = pressure_model(engine_inventory, float(log10_pO2_bar))
            if getattr(pressure_model, "engine", None) == "openimcc":
                returned_channels = {str(species) for species in pressures}
            _record_openimcc_residue_omissions(
                pressure_model, trajectory=trajectory
            )
            _require_active_residue_pressures(
                pressure_model, terms, engine_inventory, pressures
            )
            return pressures

        def accepted_pressure_evaluation(log10_pO2_bar: float) -> None:
            accepted_callback = getattr(
                pressure_model, "_on_accepted_evaluation", None
            )
            if callable(accepted_callback):
                accepted_inventory = {
                    species: amount
                    for species, amount in inventory.items()
                    if amount > 0.0
                }
                accepted_callback(float(log10_pO2_bar), accepted_inventory)

        pressures: Mapping[str, float] | None = None
        while True:
            try:
                balance = None
                if buffered_logp is None:
                    try:
                        balance = _residue_oxygen_balance(
                            terms,
                            inventory,
                            pressure_at,
                            temperature,
                            background_pressure_Pa,
                            on_accepted_evaluation=accepted_pressure_evaluation,
                        )
                    except ResidueInventoryRefusal:
                        raise
                    except ValueError as exc:
                        # No positive parent pressure is the zero-flux limit,
                        # not a fabricated zero oxygen root.
                        low_pressure = pressure_at(-15.0)
                        if not any(
                            float(low_pressure[term.source.species]) > 0.0
                            for term in active_parent_terms
                        ):
                            pO2_steps.append(None)
                            bracket_boundary_steps.append(None)
                            break
                        raise ResidueInventoryRefusal(
                            "residue_oxygen_balance_failed", str(exc)
                        ) from exc
                    pO2_steps.append(balance.pO2_bar)
                    bracket_boundary_steps.append(balance.bracket_boundary)
                    pressures = balance.pressures_Pa
                else:
                    pressures = pressure_at(buffered_logp)
                    active_terms = tuple(
                        term for term in terms if term.is_active(inventory)
                    )
                    for term in active_terms:
                        pressure = float(pressures[term.source.species])
                        if not math.isfinite(pressure) or pressure < 0.0:
                            raise ResidueInventoryRefusal(
                                "residue_buffered_pressure_invalid",
                                f"invalid pressure for {term.source.species!r}",
                            )
                    pO2_steps.append(10.0**buffered_logp)
                    bracket_boundary_steps.append(None)
                break
            except _ResidueChannelOmittedDuringRun as exc:
                omit_channel_for_later_flux(
                    exc.species,
                    available_active_parent_channels(),
                )
                if isinstance(trajectory, _ResidueOmissionTrajectory) and trajectory.truncated:
                    pressures = None
                    pO2_steps.append(None)
                    bracket_boundary_steps.append(None)
                    break
                active_parent_terms = available_active_parent_terms()
                if not active_parent_terms:
                    pO2_steps.append(None)
                    bracket_boundary_steps.append(None)
                    break
        if pressures is None:
            capture_step()
            continue

        active_flux_terms = tuple(
            term for term in terms if term.is_active(inventory)
        )
        subthreshold_rates_kg_hr: dict[str, float] = {}
        requested_rates_kg_s = _finite_step_fluxes(
            active_flux_terms,
            inventory,
            temperature_K=temperature,
            area_m2=area_m2,
            pressures_Pa=pressures,
            background_pressure_Pa=background_pressure_Pa,
            carrier_pressure_Pa=carrier_pressure_Pa,
            carrier_gas=carrier_gas,
            gas_film_length_m=gas_film_length_m,
            include_below_threshold=True,
            include_subthreshold_fluxes=False,
            subthreshold_rates_kg_hr_out=subthreshold_rates_kg_hr,
        )
        record_subthreshold_flux_bounds(subthreshold_rates_kg_hr, area_index)
        expected_flux_species = {
            term.source.species
            for term in active_flux_terms
            if term.parent_moles_per_product > 0.0 and term.source.alpha > 0.0
        }
        missing_flux_species = (
            expected_flux_species
            - set(requested_rates_kg_s)
            - set(subthreshold_rates_kg_hr)
        )
        if missing_flux_species:
            raise ResidueInventoryRefusal(
                "residue_flux_channel_missing",
                "builtin HKL provider omitted active channels: "
                + ", ".join(sorted(missing_flux_species)),
            )
        requested_product_mol_s = {
            species: rate_kg_s / term_by_species[species].molar_mass_kg_mol
            for species, rate_kg_s in requested_rates_kg_s.items()
        }
        channels_by_parent: defaultdict[str, list[tuple[_ChannelTerms, float]]] = defaultdict(list)
        for species, product_rate in requested_product_mol_s.items():
            term = term_by_species[species]
            parent = term.source.parent_oxide
            if parent is None or product_rate <= 0.0:
                continue
            channels_by_parent[parent].append((term, product_rate))

        actual_parent_debits: dict[str, float] = {}
        actual_products: dict[str, float] = {}
        for parent, parent_channels in channels_by_parent.items():
            available_parent = float(inventory.get(parent, 0.0))
            requested_parent_rate = math.fsum(
                product_rate * term.parent_moles_per_product
                for term, product_rate in parent_channels
            )
            if available_parent <= 0.0 or requested_parent_rate <= 0.0:
                continue
            # Analytic first-order depletion in mol: 1-exp(-k*dt), with
            # k = requested parent mol s^-1 / current parent mol.
            debit = available_parent * -math.expm1(
                -requested_parent_rate * dt_s / available_parent
            )
            debit = min(available_parent, max(0.0, debit))
            actual_parent_debits[parent] = debit
            inventory[parent] = max(0.0, available_parent - debit)
            for term, product_rate in parent_channels:
                share = (
                    product_rate * term.parent_moles_per_product
                    / requested_parent_rate
                )
                product_mol = (
                    debit * share / term.parent_moles_per_product
                )
                actual_products[term.source.species] = product_mol
                evaporated[term.source.species] += product_mol

        oxygen_removed_mol = math.fsum(
            debit
            * _formula_terms(parent)[0].get("O", 0.0)
            for parent, debit in actual_parent_debits.items()
        )
        oxygen_in_parent_gases_mol = math.fsum(
            amount * term_by_species[species].atom_counts.get("O", 0.0)
            for species, amount in actual_products.items()
        )
        if buffered_logp is not None:
            buffer_oxygen_exchange_mol += (
                oxygen_in_parent_gases_mol - oxygen_removed_mol
            )
        else:
            assert balance is not None
            finite_step_oxygen_mol = oxygen_removed_mol - oxygen_in_parent_gases_mol
            oxygen_scale = max(oxygen_removed_mol, oxygen_in_parent_gases_mol, 1.0e-300)
            if finite_step_oxygen_mol < -max(1.0e-15, 1.0e-12 * oxygen_scale):
                raise ResidueInventoryRefusal(
                    "finite_step_oxygen_requires_inbound_oxygen",
                    f"actual parent debit requires {-finite_step_oxygen_mol:.17g} mol oxygen input",
                )
            finite_step_oxygen_mol = max(0.0, finite_step_oxygen_mol)
            raw_o = balance.channel_fluxes_mol_m2_s.get("O", 0.0) * area_m2 * dt_s
            raw_o2 = balance.channel_fluxes_mol_m2_s.get("O2", 0.0) * area_m2 * dt_s
            raw_oxygen_atoms = raw_o + 2.0 * raw_o2
            if finite_step_oxygen_mol > 0.0:
                if raw_oxygen_atoms <= 0.0:
                    raise ResidueInventoryRefusal(
                        "finite_step_oxygen_partition_missing",
                        "solved O/O2 pressure partition has no positive oxygen flux",
                    )
                partition_scale = finite_step_oxygen_mol / raw_oxygen_atoms
                actual_o = raw_o * partition_scale
                actual_o2 = raw_o2 * partition_scale
                if actual_o > 0.0:
                    evaporated["O"] += actual_o
                if actual_o2 > 0.0:
                    evaporated["O2"] += actual_o2

        capture_step()
        if any(amount > 0.0 for amount in actual_products.values()):
            trajectory.has_flux = True

    initial_totals = _atom_totals(initial_inventory_mol, {})
    final_totals = _atom_totals(inventory, evaporated)
    closure = _residue_atom_closure(
        initial_totals, final_totals, buffer_oxygen_exchange_mol
    )
    floor_step_indices = [
        index
        for index, boundary in enumerate(bracket_boundary_steps, start=1)
        if boundary == "lower"
    ]
    floor_steps = len(floor_step_indices)
    floor_time_s = duration * floor_steps / len(areas)
    first_floor_step = floor_step_indices[0] if floor_step_indices else None
    refresh_below_threshold_flux_notice()
    return ResidueInventoryResult(
        residue_mol=dict(inventory),
        evaporated_mol=dict(evaporated),
        trajectory=tuple(snapshots),
        pO2_bar_by_step=tuple(pO2_steps),
        pO2_balance_bracket_boundary_by_step=tuple(bracket_boundary_steps),
        pO2_balance_floor_steps=floor_steps,
        pO2_balance_floor_first_step=first_floor_step,
        pO2_balance_floor_time_fraction=floor_time_s / duration,
        pO2_balance_floor_time_s=floor_time_s,
        pO2_balance_floor_pO2_bar=(
            pO2_steps[first_floor_step - 1]
            if first_floor_step is not None
            else None
        ),
        atom_closure_mol=closure,
        buffer_oxygen_exchange_mol=buffer_oxygen_exchange_mol,
    )


def integrate_residue_inventory(
    initial_inventory_mol: Mapping[str, float],
    channels: Sequence[ResidueChannel],
    pressure_model: Callable[[Mapping[str, float], float], Mapping[str, float]],
    *,
    temperature_K: float,
    duration_s: float,
    area_evolution_m2: Sequence[float] | None = None,
    buffered_fO2_log: float | None = None,
    background_pressure_Pa: float = 0.0,
    carrier_pressure_Pa: float | None = None,
    carrier_gas: str = "N2",
    gas_film_length_m: float | None = None,
) -> ResidueInventoryResult:
    """Integrate once, dropping omitted channels from all later flux evaluation."""
    return _integrate_residue_inventory_once(
        initial_inventory_mol,
        channels,
        pressure_model,
        temperature_K=temperature_K,
        duration_s=duration_s,
        area_evolution_m2=area_evolution_m2,
        buffered_fO2_log=buffered_fO2_log,
        background_pressure_Pa=background_pressure_Pa,
        carrier_pressure_Pa=carrier_pressure_Pa,
        carrier_gas=carrier_gas,
        gas_film_length_m=gas_film_length_m,
    )


def _hashimoto_primary_policy() -> tuple[str, str]:
    """Return the predeclared arm and geometry; this policy has no data input."""
    return _HASHIMOTO_PRIMARY_ALPHA_ARM, _HASHIMOTO_PRIMARY_GEOMETRY


@dataclass(frozen=True)
class KnudsenResidueResult:
    residue_mol: Mapping[str, float]
    evaporated_mol: Mapping[str, float]
    retained_oxygen_atoms_mol: float
    atom_closure_mol: Mapping[str, float]
    pO2_bar_by_step: tuple[float, ...]


def _integrate_knudsen_residue_inventory_once(
    initial_inventory_mol: Mapping[str, float],
    channels: Sequence[ResidueChannel],
    pressure_model: Callable[[Mapping[str, float], float, float], Mapping[str, float]],
    *,
    temperature_path: Sequence[tuple[float, float]],
    measured_mass_loss_fraction: float,
    near_saturated: bool,
    source_fO2_log_by_interval: Sequence[float | None],
    linear_temperature: bool = False,
) -> KnudsenResidueResult:
    """Integrate molecular effusion on the measured *total* mass-loss extent.

    Each path pair is (cumulative kg/kg loss, printed step temperature K).
    Near saturation, q_i = P_i/sqrt(M_i); the common orifice, Clausing and
    sqrt(2*pi*R*T) factors cancel. All escaping gases, INCLUDING O and O2,
    contribute to D = sum(M_i*q_i). Then dn_i = m0*q_i/D * dxi, so
    sum(M_i*dn_i)/m0 = dxi [kg/kg]. For a single volatile gas this reduces
    exactly to n_lost = m0*xi/M, independent of its pressure or apparatus.

    Oxide moles track cations for the existing pressure/composition callbacks.
    Oxygen atoms are tracked separately: source-conditioned O/O2 escape need
    not match the oxygen in those oxide equivalents. No external oxygen
    supply or stoichiometric replacement of the effusing O flux is assumed.
    """
    if not near_saturated:
        raise ResidueInventoryRefusal("knudsen_near_saturation_invalid")
    try:
        target = float(measured_mass_loss_fraction)
    except (TypeError, ValueError) as exc:
        raise ResidueInventoryRefusal("measured_mass_loss_fraction_missing_or_invalid") from exc
    if not math.isfinite(target) or not 0.0 <= target < 1.0:
        raise ResidueInventoryRefusal("measured_mass_loss_fraction_missing_or_invalid")
    inventory = {str(k): float(v) for k, v in initial_inventory_mol.items()}
    if not inventory or any(not math.isfinite(v) or v < 0.0 for v in inventory.values()):
        raise ResidueInventoryRefusal("initial_composition_invalid")
    initial_atoms = _atom_totals(inventory, {})
    m0 = math.fsum(n * _formula_terms(k)[1] for k, n in inventory.items())
    if m0 <= 0.0:
        raise ResidueInventoryRefusal("initial_composition_invalid")
    try:
        path = tuple((float(x), float(t)) for x, t in temperature_path)
    except (TypeError, ValueError) as exc:
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid") from exc
    if (
        not path or len(path) != len(source_fO2_log_by_interval)
        or any(not math.isfinite(x) or not math.isfinite(t) or t <= 0.0
               or x <= 0.0 or x >= 1.0 for x, t in path)
        or any(b[0] <= a[0] or b[1] < a[1] for a, b in zip(path, path[1:]))
        or path[-1][0] < target
    ):
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")
    trajectory = getattr(pressure_model, "_residue_omission_trajectory", None)
    if not isinstance(trajectory, _ResidueOmissionTrajectory):
        trajectory = _ResidueOmissionTrajectory()
    if trajectory.truncated:
        previous = trajectory.knudsen_result
        if isinstance(previous, KnudsenResidueResult):
            return KnudsenResidueResult(
                residue_mol=dict(previous.residue_mol),
                evaporated_mol={},
                retained_oxygen_atoms_mol=previous.retained_oxygen_atoms_mol,
                atom_closure_mol=dict(previous.atom_closure_mol),
                pO2_bar_by_step=(),
            )
        preserved_inventory = {
            str(species): float(amount)
            for species, amount in initial_inventory_mol.items()
        }
        totals = _atom_totals(preserved_inventory, {})
        return KnudsenResidueResult(
            residue_mol=preserved_inventory,
            evaporated_mol={},
            retained_oxygen_atoms_mol=totals.get("O", 0.0),
            atom_closure_mol=_residue_atom_closure(totals, totals),
            pO2_bar_by_step=(),
        )
    available = getattr(pressure_model, "engine_available_channels", None)
    if available is not None:
        channels = tuple(
            channel for channel in channels if channel.species in available
        )
    if (
        not channels
        and getattr(pressure_model, "engine", None) == "openimcc"
        and getattr(pressure_model, "engine_omitted_channels", ())
    ):
        raise ResidueInventoryRefusal(
            "engine_omitted_all_channels",
            _openimcc_residue_omission_reason(
                tuple(pressure_model.engine_omitted_channels),
                tuple(sorted(getattr(pressure_model, "engine_notice_texts", ()) or ())),
                getattr(pressure_model, "engine_omitted_first_by_channel", None),
            ),
        )
    terms = _channel_terms(channels)
    if any(term.source.alpha != 1.0 for term in terms):
        raise ResidueInventoryRefusal("knudsen_equilibrium_channels_required")
    from scipy.integrate import solve_ivp
    from simulator.chemistry.langmuir_knudsen import (
        knudsen_effusion_relative_weight,
    )

    parents = tuple(inventory)
    gases = tuple(term.source.species for term in terms)
    omitted_during_run: set[str] = set(
        getattr(pressure_model, "engine_omitted_channels", ()) or ()
    )
    oxygen_index = len(parents)
    gas_offset = oxygen_index + 1
    state = [inventory[k] for k in parents] + [initial_atoms.get("O", 0.0)] + [0.0] * len(gases)
    pO2_steps: list[float] = []
    xi = 0.0
    previous_endpoint, previous_temperature = 0.0, path[0][1]
    absolute_tolerance = 1e-12 * math.fsum(inventory.values())
    for interval_index, ((endpoint, temperature), logp) in enumerate(
        zip(path, source_fO2_log_by_interval), start=1
    ):
        if getattr(pressure_model, "engine", None) == "openimcc":
            pressure_model._residue_step_context = {
                "step": interval_index,
                "extent": xi,
                "temperature_K": temperature,
            }
        if logp is not None and (not math.isfinite(logp) or logp > 0.0):
            raise ResidueInventoryRefusal("oxygen_condition_invalid")
        stop = min(target, endpoint)
        trial_only_omissions: dict[str, tuple[Mapping[str, float], float]] = {}

        def current_temperature_at(extent: float) -> float:
            if not linear_temperature:
                return temperature
            fraction = (extent - previous_endpoint) / (endpoint - previous_endpoint)
            return previous_temperature + fraction * (temperature - previous_temperature)

        def commit_membership(
            species: set[str], accepted_extent: float, classification: str,
        ) -> None:
            if not species:
                return
            pressure_model._residue_step_context = {
                "step": interval_index,
                "extent": accepted_extent,
                "temperature_K": current_temperature_at(accepted_extent),
            }
            available = set(getattr(pressure_model, "engine_available_channels", ()) or gases)
            available.difference_update(omitted_during_run)
            if not species.issubset(available):
                raise ResidueInventoryRefusal(
                    "channel_missing", ",".join(sorted(species))
                )
            available.difference_update(species)
            pressure_model.engine_available_channels = available
            omitted = getattr(pressure_model, "engine_omitted_channels", None)
            if not isinstance(omitted, set):
                omitted = set(omitted or ())
                pressure_model.engine_omitted_channels = omitted
            omitted.update(species)
            omitted_during_run.update(species)
            for channel in species:
                trial_only_omissions.pop(channel, None)
            by_parent = getattr(
                pressure_model, "engine_omitted_channels_by_parent", None
            )
            if not isinstance(by_parent, Mapping):
                by_parent = defaultdict(set)
                pressure_model.engine_omitted_channels_by_parent = by_parent
            for term in terms:
                if (
                    term.source.species in species
                    and term.source.parent_oxide is not None
                ):
                    by_parent.setdefault(term.source.parent_oxide, set()).add(
                        term.source.species
                    )
            _record_openimcc_residue_omissions(
                pressure_model, trajectory=trajectory
            )
            if classification == "OMITTED_AFTER_FLUX":
                trajectory.has_flux = True
                trajectory.truncated = True
                return
            if classification == "OMITTED_NO_FLUX_REFUSE":
                refusal = _openimcc_all_channels_omitted_refusal(
                    pressure_model, tuple(term.source for term in terms)
                )
                if refusal is None:
                    refusal = ResidueInventoryRefusal(
                        "engine_omitted_all_channels",
                        _openimcc_residue_omission_reason(
                            tuple(sorted(omitted)),
                            tuple(sorted(
                                getattr(pressure_model, "engine_notice_texts", ())
                                or ()
                            )),
                            getattr(
                                pressure_model,
                                "engine_omitted_first_by_channel",
                                None,
                            ),
                        ),
                    )
                raise refusal
            if classification == "OXYGEN_TRUNCATION":
                trajectory.has_flux = True
                _mark_oxygen_trajectory_truncated(
                    pressure_model,
                    trajectory,
                    omitted_oxygen_channels=species & _OXYGEN_CHANNELS,
                )
                return
            if classification == "OXYGEN_MISSING_REFUSE":
                raise ResidueInventoryRefusal(
                    "residue_oxygen_channels_missing",
                    "vacuum closure requires an O or O2 channel",
                )

        def active_state(amounts: Sequence[float]) -> tuple[dict[str, float], dict[str, float]]:
            current = {k: max(0.0, float(v)) for k, v in zip(parents, amounts)}
            active = {k: v for k, v in current.items() if v > 0.0}
            return current, active

        last_committed = None
        opening_failure = None

        def state_pressures(extent, amounts, *, accepted):
            nonlocal opening_failure
            current, active = active_state(amounts)
            temperature_here = current_temperature_at(extent)
            active_terms = tuple(
                term for term in terms if term.source.species not in omitted_during_run
            )
            # This cache lives for just one accepted composition and temperature.
            # The oxygen solver may revisit its root while validating exponents.
            samples = {}
            if accepted and opening_failure is not None:
                p, raw = opening_failure
                samples[p] = raw
                opening_failure = None

            def pressure_at(p):
                nonlocal opening_failure
                if p in samples:
                    pressures = samples[p]
                else:
                    pressures = pressure_model(active, p, temperature_here)
                if accepted:
                    samples[p] = pressures
                else:
                    for species, (prior, prior_extent) in trial_only_omissions.items():
                        if species not in pressures:
                            previous = pressure_model(
                                prior, p, current_temperature_at(prior_extent)
                            )
                            if species in previous:
                                pressures = dict(pressures)
                                pressures[species] = previous[species]
                try:
                    _require_active_residue_pressures(
                        pressure_model, active_terms, current, pressures
                    )
                except _ResidueChannelOmittedDuringRun:
                    # A missing opening channel can prevent even the first
                    # derivative. The start is already accepted in that case.
                    if (
                        not accepted and extent == xi
                        and last_committed != (extent, tuple(amounts))
                    ):
                        opening_failure = p, pressures
                    raise
                return pressures

            def classify(pressures):
                return _classify_residue_step(
                    (pressures.keys() & gases) - omitted_during_run,
                    (term.source.species for term in active_terms
                     if term.parent_moles_per_product > 0.0 and term.is_active(current)),
                    trajectory.has_flux or math.fsum(amounts[gas_offset:]) > 0.0,
                    buffered=False,
                )

            roots = []
            classification = None
            while True:
                try:
                    if logp is None:
                        balance = _residue_oxygen_balance(
                            active_terms, current, pressure_at, temperature_here,
                            on_accepted_evaluation=roots.append if accepted else None,
                        )
                        pressures = balance.pressures_Pa
                        if accepted:
                            pO2_steps.append(balance.pO2_bar)
                    else:
                        pressures = pressure_at(logp)
                        if accepted:
                            roots.append(logp)
                    break
                except _ResidueChannelOmittedDuringRun:
                    if not accepted:
                        raise
                    # OpenIMCC scales returned keys with pO2. A partial loss
                    # still admits a closure on the returned channels alone.
                    anchor = next(reversed(samples))
                    pressures = samples[anchor]
                    classification = classify(pressures)
                    if logp is None and classification == "CONTINUE":
                        active_terms = tuple(
                            term for term in active_terms if term.source.species in pressures
                        )
                        continue
                    roots.append(anchor)
                    break
                except ResidueInventoryRefusal:
                    raise
                except ValueError as exc:
                    raise ResidueInventoryRefusal(
                        "residue_oxygen_balance_failed", str(exc)
                    ) from exc
            if accepted:
                root = roots[0]
                returned = samples[root]
                if logp is not None:
                    pO2_steps.append(10.0**logp)
                accept = getattr(pressure_model, "_on_accepted_evaluation", None)
                if callable(accept):
                    accept(root, active)
                missing = {
                    term.source.species for term in terms
                    if term.is_active(current)
                    and term.source.species not in omitted_during_run
                    and term.source.species not in returned
                }
                commit_membership(missing, extent, classification or classify(returned))
            return pressures

        def derivative(extent, amounts):
            if trajectory.truncated:
                return [0.0] * len(amounts)
            current, _active = active_state(amounts)
            pressures = state_pressures(extent, amounts, accepted=False)
            rates = {}
            for term in terms:
                species = term.source.species
                if (
                    species in omitted_during_run
                    or not term.is_active(current)
                ):
                    rates[species] = 0.0
                    continue
                pressure = float(pressures[species])
                if not math.isfinite(pressure) or pressure < 0.0:
                    raise ResidueInventoryRefusal("residue_pressure_invalid", species)
                rates[species] = knudsen_effusion_relative_weight(
                    pressure, term.molar_mass_kg_mol
                )
            denominator = math.fsum(
                term.molar_mass_kg_mol * rates[term.source.species]
                for term in terms
            )
            if not math.isfinite(denominator) or denominator <= 0.0:
                raise ResidueInventoryRefusal("knudsen_extent_unreachable")
            products = {k: m0 * q / denominator for k, q in rates.items()}
            parent_draw: defaultdict[str, float] = defaultdict(float)
            oxygen_draw = 0.0
            for term in terms:
                rate = products[term.source.species]
                if term.source.parent_oxide is not None:
                    parent_draw[term.source.parent_oxide] += (
                        rate * term.parent_moles_per_product
                    )
                oxygen_draw += rate * term.atom_counts.get("O", 0.0)
            if amounts[oxygen_index] == 0.0 and oxygen_draw > 0.0:
                raise ResidueInventoryRefusal(
                    "knudsen_near_saturation_oxygen_exhausted",
                    "oxygen absent from the weighed charge",
                )
            return (
                [-parent_draw[k] for k in parents]
                + [-oxygen_draw]
                + [products[k] for k in gases]
            )

        def commit_state(extent, amounts):
            nonlocal last_committed
            identity = (extent, tuple(amounts))
            if identity == last_committed:
                return False
            before = len(omitted_during_run)
            state_pressures(extent, amounts, accepted=True)
            last_committed = identity
            return len(omitted_during_run) > before

        def solve_extent(
            start: float, start_state: Sequence[float], bound: float
        ) -> tuple[list[float], float, tuple[int, ...]]:
            accepted_state = [float(value) for value in start_state]
            if bound <= start or trajectory.truncated:
                return accepted_state, start, ()
            event_indices = [
                i for i, parent in enumerate(parents)
                if accepted_state[i] > 0.0
                and any(term.source.parent_oxide == parent for term in terms)
            ]
            if accepted_state[oxygen_index] > 0.0:
                event_indices.append(oxygen_index)
            events = []
            for index in event_indices:
                def exhausted(extent, amounts, index=index):
                    return amounts[index]
                exhausted.terminal = True
                exhausted.direction = -1
                events.append(exhausted)
            prefix = []

            def record_accepted(extent, amounts):
                # SciPy checks events at accepted steps. A constant positive
                # value never triggers root finding or terminates a step.
                prefix.append((float(extent), amounts.copy()))
                return 1.0

            events.append(record_accepted)
            try:
                solution = solve_ivp(
                    derivative,
                    (start, bound),
                    accepted_state,
                    method="DOP853",
                    events=events,
                    rtol=1e-8,
                    atol=absolute_tolerance,
                )
            except _ResidueChannelOmittedDuringRun as exc:
                failure = exc
                columns = prefix
            else:
                if not solution.success:
                    raise ResidueInventoryRefusal(
                        "knudsen_extent_nonconvergence", solution.message
                    )
                failure = None
                # Only the returned columns include the interpolated terminal
                # state in place of the step that crossed the depletion event.
                columns = zip(solution.t, solution.y.T)

            # Advance the retry origin through the accepted prefix. A restart
            # either advances extent or removes a channel permanently.
            for extent, amounts in columns:
                start = float(extent)
                accepted_state = list(map(float, amounts))
                removed = commit_state(start, accepted_state)
                if trajectory.truncated:
                    return accepted_state, start, ()
                if removed and (failure is not None or start < solution.t[-1]):
                    trial_only_omissions.clear()
                    return solve_extent(start, accepted_state, bound)

            if failure is not None:
                # Bisection halves the span to the existing cutoff. Thereafter
                # each retry removes a channel or adds a previously untried
                # fallback verified at the accepted opening.
                if (
                    opening_failure is not None
                    or bound - start <= 1.0e-10 * max(1.0, abs(stop))
                ):
                    removed = commit_state(start, accepted_state)
                    if trajectory.truncated:
                        return accepted_state, start, ()
                    if not removed:
                        if failure.species in trial_only_omissions:
                            # The provider failed even at the verified source.
                            raise ResidueInventoryRefusal(
                                "channel_missing", failure.species
                            ) from failure
                        _current, accepted_active = active_state(accepted_state)
                        trial_only_omissions[failure.species] = (accepted_active, start)
                    return solve_extent(start, accepted_state, bound)
                midpoint = start + (bound - start) / 2.0
                middle_state, middle_extent, middle_hits = solve_extent(
                    start, accepted_state, midpoint
                )
                if (
                    middle_extent < midpoint
                    or middle_hits
                    or trajectory.truncated
                ):
                    return middle_state, middle_extent, middle_hits
                return solve_extent(midpoint, middle_state, bound)
            if math.fsum(accepted_state[gas_offset:]) > 0.0:
                if isinstance(trajectory, _ResidueOmissionTrajectory):
                    trajectory.has_flux = True
            hits = tuple(
                index
                for index, values in zip(event_indices, solution.t_events)
                if len(values)
            )
            trial_only_omissions.clear()
            return accepted_state, start, hits

        while xi < stop:
            if trajectory.truncated:
                break
            state, xi, exhausted_indices = solve_extent(xi, state, stop)
            for index in exhausted_indices:
                if index == oxygen_index and xi < stop:
                    raise ResidueInventoryRefusal(
                        "knudsen_near_saturation_oxygen_exhausted",
                        "source-conditioned effusion requires more oxygen than the weighed charge contains",
                    )
                state[index] = 0.0
            if any(value < -absolute_tolerance for value in state):
                raise ResidueInventoryRefusal("knudsen_inventory_negative")
            state = [max(0.0, value) for value in state]
        previous_endpoint, previous_temperature = endpoint, temperature
        if xi >= target:
            break
        if trajectory.truncated:
            break
    inventory = dict(zip(parents, state[:oxygen_index]))
    oxygen = state[oxygen_index]
    evaporated = dict(zip(gases, state[gas_offset:]))
    final_atoms = _atom_totals(inventory, evaporated)
    final_atoms["O"] = oxygen + _atom_totals({}, evaporated).get("O", 0.0)
    closure = _residue_atom_closure(initial_atoms, final_atoms)
    result = KnudsenResidueResult(
        dict(inventory), dict(evaporated), oxygen, closure, tuple(pO2_steps)
    )
    trajectory.knudsen_result = result
    return result


def integrate_knudsen_residue_inventory(
    initial_inventory_mol: Mapping[str, float],
    channels: Sequence[ResidueChannel],
    pressure_model: Callable[[Mapping[str, float], float, float], Mapping[str, float]],
    *,
    temperature_path: Sequence[tuple[float, float]],
    measured_mass_loss_fraction: float,
    near_saturated: bool,
    source_fO2_log_by_interval: Sequence[float | None],
    linear_temperature: bool = False,
) -> KnudsenResidueResult:
    """Integrate the measured extent while retaining completed gas flux."""
    return _integrate_knudsen_residue_inventory_once(
        initial_inventory_mol,
        channels,
        pressure_model,
        temperature_path=temperature_path,
        measured_mass_loss_fraction=measured_mass_loss_fraction,
        near_saturated=near_saturated,
        source_fO2_log_by_interval=source_fO2_log_by_interval,
        linear_temperature=linear_temperature,
    )


def _hashimoto_point_value(record: Mapping[str, Any]) -> float:
    state = record.get("state")
    if not isinstance(state, Mapping) or state.get("tag") != "value":
        raise ResidueInventoryRefusal("hashimoto_printed_input_missing")
    # The same serialized point is a temperature, a mass, or a pressure.
    # The nominal reader is the one pressure identity uses, so a band's
    # point is the call pressure and a bare decimal stays a bare decimal.
    point = nominal_pressure_pa(state)
    if point is None:
        raise ResidueInventoryRefusal("hashimoto_printed_input_invalid")
    try:
        numeric = float(point)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ResidueInventoryRefusal("hashimoto_printed_input_invalid") from exc
    if not math.isfinite(numeric):
        raise ResidueInventoryRefusal("hashimoto_printed_input_invalid")
    return numeric


def _omission_proof(record: object) -> tuple[float, float] | None:
    """Return threshold and computed pressure when the record is a real proof."""

    if not isinstance(record, Mapping):
        return None
    try:
        threshold_pa = float(record.get("reporting_threshold_Pa"))
        computed_pa = float(record.get("computed_pressure_Pa"))
    except (TypeError, ValueError):
        return None
    if (
        not math.isfinite(threshold_pa)
        or not math.isfinite(computed_pa)
        or computed_pa < 0.0
        or computed_pa > threshold_pa
    ):
        return None
    return threshold_pa, computed_pa


def _residue_pressure_formula(
    channel: str, catalog_formulas: Mapping[str, str] | None,
) -> str:
    if catalog_formulas is not None:
        return catalog_formulas.get(channel, channel)
    from simulator.diagnostic_helpers.binary_pot_battery import _gas_formula_for_oxygen_balance

    return _gas_formula_for_oxygen_balance(channel)


def _residue_pressures_by_formula(
    published: Mapping[str, float],
    catalog_formulas: Mapping[str, str] | None = None,
) -> dict[str, float]:
    from simulator.diagnostic_helpers.binary_pot_battery import _OxygenBalanceRefusal

    pressures = {}
    for channel, pressure in published.items():
        try:
            formula = _residue_pressure_formula(channel, catalog_formulas)
        except _OxygenBalanceRefusal as exc:
            raise ResidueInventoryRefusal(exc.reason_code, str(exc)) from exc
        if formula in pressures:
            raise ResidueInventoryRefusal("residue_pressure_channels_ambiguous", formula)
        pressures[formula] = float(pressure)
    return pressures


def _translate_recorded_pressure_omissions(
    pressures: dict[str, float],
    response: object,
    required: set[str],
    notices: list[Any],
    records_out: dict[str, dict[str, Any]],
    noticed: set[str],
    *,
    catalog_formulas: Mapping[str, str] | None = None,
    origin: str = "Knudsen residue pressure adapter",
) -> None:
    """Turn only provider-recorded below-threshold omissions into zero pressure.

    Any other absent key stays absent, so the caller still refuses it as missing.
    """

    diagnostic = getattr(response, "diagnostics", None)
    if not isinstance(diagnostic, Mapping):
        return
    vapor = diagnostic.get("vapor_pressure_diagnostic")
    if not isinstance(vapor, Mapping):
        return
    omissions = vapor.get("below_reporting_threshold_omissions")
    if not isinstance(omissions, Mapping) or not omissions:
        return
    from simulator.battery.enums import NoticeKind, Quantity
    from simulator.battery.records import Notice
    from simulator.diagnostic_helpers.binary_pot_battery import _OxygenBalanceRefusal

    for key, record in omissions.items():
        proof = _omission_proof(record)
        if proof is None or not isinstance(record, Mapping):
            continue
        if str(record.get("species")) != str(key):
            continue
        try:
            formula = _residue_pressure_formula(key, catalog_formulas)
        except _OxygenBalanceRefusal:
            continue
        if formula not in required or formula in pressures:
            continue
        threshold_pa, computed_pa = proof
        pressures[formula] = 0.0
        records_out[formula] = {
            "species": str(key),
            "reporting_threshold_Pa": threshold_pa,
            "computed_pressure_Pa": computed_pa,
            "field": record.get("field"),
            "pressure_rail": record.get("pressure_rail"),
            "provenance": (
                "BuiltinVaporPressureProvider.below_reporting_threshold_omissions"
            ),
        }
        if formula in noticed:
            continue
        noticed.add(formula)
        notices.append(
            Notice(
                kind=NoticeKind.INPUT_OMITTED,
                affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                reason=(
                    f"{formula} pressure omitted below reporting threshold "
                    f"{threshold_pa!r} Pa; computed_pressure_Pa={computed_pa!r}; "
                    f"field={record.get('field')!r}; "
                    f"pressure_rail={record.get('pressure_rail')!r}; "
                    "provenance=BuiltinVaporPressureProvider."
                    "below_reporting_threshold_omissions"
                ),
                origin=origin,
            )
        )


def _append_omission_notices(notices: list[Any], callbacks: Mapping[Any, Any]) -> None:
    for callback in callbacks.values():
        for notice in (
            *_residue_below_threshold_omission_notices(callback),
            *getattr(callback, "engine_omission_notices", ()),
        ):
            if notice not in notices:
                notices.append(notice)


def _residue_channel_matches_target(
    target_formula: str, species: str, parent_oxide: str | None
) -> bool:
    if target_formula in {species, parent_oxide}:
        return True
    if parent_oxide is None:
        return False
    try:
        target_atoms, _target_mass = _formula_terms(target_formula)
        parent_atoms, _parent_mass = _formula_terms(parent_oxide)
    except ResidueInventoryRefusal:
        return False
    elements = set(target_atoms)
    return (
        len(elements) == 1
        and "O" not in elements
        and next(iter(elements)) in parent_atoms
    )


def _openimcc_residue_omission_reason(
    omitted_channels: Sequence[str],
    engine_notices: Sequence[str] = (),
    first_omitted_by_channel: Mapping[str, Mapping[str, object]] | None = None,
    *,
    truncation_reason: str | None = None,
    engine: str = "openimcc",
) -> str:
    detail = (
        f"{engine} omitted gas channels: "
        + ", ".join(sorted(set(omitted_channels)))
        + "; total mass loss / O-balance is a LOWER BOUND"
    )
    notices = tuple(str(notice) for notice in engine_notices if str(notice))
    if notices:
        detail += "; engine notice: " + " | ".join(notices)
    if truncation_reason:
        detail += f"; trajectory truncated because {truncation_reason}"
    if first_omitted_by_channel:
        timing = []
        for species in sorted(set(omitted_channels)):
            record = first_omitted_by_channel.get(species)
            if not isinstance(record, Mapping):
                continue
            try:
                step = int(record["step"])
            except (KeyError, TypeError, ValueError):
                continue
            if "time_s" in record:
                try:
                    time_s = float(record["time_s"])
                except (TypeError, ValueError):
                    continue
                timing.append(
                    f"{species} omitted from step {step} "
                    f"(t = {time_s:.6g} s) onward"
                )
            else:
                location = []
                for key, label, unit in (
                    ("extent", "extent", "kg/kg"),
                    ("temperature_K", "T", "K"),
                ):
                    try:
                        if key in record:
                            location.append(
                                f"{label} = {float(record[key]):.6g} {unit}"
                            )
                    except (TypeError, ValueError, OverflowError):
                        continue
                suffix = f" ({', '.join(location)})" if location else ""
                timing.append(
                    f"{species} omitted from step {step}{suffix} onward"
                )
        if timing:
            detail += "; " + "; ".join(timing)
    return detail


def _record_openimcc_residue_omissions(
    pressure_model: Callable[..., Mapping[str, float]],
    *,
    step_number: int | None = None,
    time_s: float | None = None,
    trajectory: _ResidueOmissionTrajectory | None = None,
) -> None:
    """Record the first integration step that lost each OpenIMCC channel."""
    if getattr(pressure_model, "engine", None) != "openimcc":
        return
    omitted = tuple(
        sorted(
            str(species)
            for species in (getattr(pressure_model, "engine_omitted_channels", ()) or ())
        )
    )
    if not omitted:
        return
    context = getattr(pressure_model, "_residue_step_context", None)
    if isinstance(context, Mapping):
        try:
            step_number = int(context.get("step", step_number or 1))
            if "time_s" in context:
                time_s = float(context["time_s"])
            else:
                time_s = None
        except (TypeError, ValueError):
            pass
    if step_number is None:
        step_number = 1
    if time_s is None and not isinstance(context, Mapping):
        time_s = 0.0
    first = getattr(pressure_model, "engine_omitted_first_by_channel", None)
    if not isinstance(first, dict):
        first = {}
        pressure_model.engine_omitted_first_by_channel = first
    for species in omitted:
        record: dict[str, object] = {"step": int(step_number)}
        if time_s is not None:
            record["time_s"] = float(time_s)
        if isinstance(context, Mapping):
            for key in ("extent", "temperature_K"):
                try:
                    if key in context:
                        record[key] = float(context[key])
                except (TypeError, ValueError, OverflowError):
                    pass
        first.setdefault(species, record)
    if trajectory is None:
        candidate = getattr(pressure_model, "_residue_omission_trajectory", None)
        trajectory = (
            candidate if isinstance(candidate, _ResidueOmissionTrajectory) else None
        )
    truncation_reason = (
        trajectory.truncation_reason
        if isinstance(trajectory, _ResidueOmissionTrajectory)
        else None
    )
    reason = _openimcc_residue_omission_reason(
        omitted,
        tuple(sorted(getattr(pressure_model, "engine_notice_texts", ()) or ())),
        first,
        truncation_reason=truncation_reason,
    )
    notices = list(getattr(pressure_model, "engine_omission_notices", ()) or ())
    updated = [replace(notice, reason=reason) for notice in notices]
    if not updated:
        from simulator.battery.enums import NoticeKind, Quantity
        from simulator.battery.records import Notice

        updated.append(
            Notice(
                kind=NoticeKind.INPUT_OMITTED,
                affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                reason=reason,
                origin="engine:openimcc",
            )
        )
    pressure_model.engine_omission_notices = updated
    if isinstance(trajectory, _ResidueOmissionTrajectory):
        trajectory.omission_notices[:] = updated


def _residue_trajectory_has_flux(pressure_model: object) -> bool:
    trajectory = getattr(pressure_model, "_residue_omission_trajectory", None)
    return bool(getattr(trajectory, "has_flux", False))


def _residue_trajectory_is_truncated(pressure_model: object) -> bool:
    trajectory = getattr(pressure_model, "_residue_omission_trajectory", None)
    return bool(getattr(trajectory, "truncated", False))


def _residue_below_threshold_omission_notices(
    pressure_model: object,
) -> tuple[Any, ...]:
    trajectory = getattr(pressure_model, "_residue_omission_trajectory", None)
    notices: list[Any] = []
    for notice in (
        *(getattr(pressure_model, "below_threshold_omission_notices", ()) or ()),
        *(
            getattr(trajectory, "below_threshold_flux_omission_notices", ())
            or ()
        ),
    ):
        if notice not in notices:
            notices.append(notice)
    return tuple(notices)


def _residue_trajectory_truncation_record(
    trajectory: object,
) -> dict[str, object] | None:
    if not isinstance(trajectory, _ResidueOmissionTrajectory):
        return None
    if trajectory.truncation_reason != _OXYGEN_TRAJECTORY_TRUNCATION_REASON:
        return None
    return {
        "reason": trajectory.truncation_reason,
        "step": trajectory.truncation_step,
    }


def _mark_oxygen_trajectory_truncated(
    pressure_model: Callable[..., Mapping[str, float]],
    trajectory: _ResidueOmissionTrajectory | None = None,
    *,
    omitted_oxygen_channels: Iterable[str] = (),
) -> None:
    omitted_oxygen = set(omitted_oxygen_channels) & _OXYGEN_CHANNELS
    omitted = getattr(pressure_model, "engine_omitted_channels", None)
    if omitted_oxygen:
        if not isinstance(omitted, set):
            omitted = set(omitted or ())
            pressure_model.engine_omitted_channels = omitted
        omitted.update(omitted_oxygen)
        first = getattr(pressure_model, "engine_omitted_first_by_channel", None)
        if not isinstance(first, dict):
            first = {}
            pressure_model.engine_omitted_first_by_channel = first
        context = getattr(pressure_model, "_residue_step_context", None)
        try:
            step = int(context.get("step", 1)) if isinstance(context, Mapping) else 1
            time_s = (
                float(context["time_s"])
                if isinstance(context, Mapping) and "time_s" in context
                else None
            )
        except (TypeError, ValueError, OverflowError):
            step, time_s = 1, None
        for species in omitted_oxygen:
            record: dict[str, object] = {"step": step}
            if time_s is not None:
                record["time_s"] = time_s
            if isinstance(context, Mapping):
                for key in ("extent", "temperature_K"):
                    try:
                        if key in context:
                            record[key] = float(context[key])
                    except (TypeError, ValueError, OverflowError):
                        pass
            first.setdefault(species, record)
    if trajectory is None:
        candidate = getattr(pressure_model, "_residue_omission_trajectory", None)
        trajectory = candidate if isinstance(candidate, _ResidueOmissionTrajectory) else None
    if trajectory is not None:
        context = getattr(pressure_model, "_residue_step_context", None)
        try:
            step = int(context.get("step", 1)) if isinstance(context, Mapping) else 1
        except (TypeError, ValueError, OverflowError):
            step = 1
        trajectory.truncated = True
        trajectory.truncation_reason = _OXYGEN_TRAJECTORY_TRUNCATION_REASON
        trajectory.truncation_step = step
    _record_openimcc_residue_omissions(pressure_model, trajectory=trajectory)


def _residue_trajectory_truncation_target_refusal(
    target_formula: str, truncation: object
) -> ResidueInventoryRefusal | None:
    if not isinstance(truncation, Mapping):
        return None
    reason = truncation.get("reason")
    if reason != _OXYGEN_TRAJECTORY_TRUNCATION_REASON:
        return None
    try:
        step = int(truncation["step"])
    except (KeyError, TypeError, ValueError, OverflowError):
        step = None
    detail = (
        f"{target_formula} later loss is unknown after oxygen-channel truncation"
        + (f" at step {step}" if step is not None else "")
    )
    return ResidueInventoryRefusal(str(reason), detail)


def _openimcc_all_channels_omitted_refusal(
    pressure_model: Callable[..., Mapping[str, float]],
    channels: Sequence[ResidueChannel],
) -> ResidueInventoryRefusal | None:
    if getattr(pressure_model, "engine", None) != "openimcc":
        return None
    if _residue_trajectory_has_flux(pressure_model):
        return None
    omitted = {
        str(species)
        for species in (getattr(pressure_model, "engine_omitted_channels", ()) or ())
    }
    if not omitted:
        return None
    requested = {channel.species for channel in channels}
    available = getattr(pressure_model, "engine_available_channels", None)
    remaining = (
        requested & set(available)
        if available is not None
        else requested - omitted
    )
    if remaining:
        return None
    detail = _openimcc_residue_omission_reason(
        tuple(sorted(omitted)),
        tuple(sorted(getattr(pressure_model, "engine_notice_texts", ()) or ())),
        getattr(pressure_model, "engine_omitted_first_by_channel", None),
    )
    return ResidueInventoryRefusal("engine_omitted_all_channels", detail)


def _residue_engine_omitted_target_refusal(
    target_formula: str,
    omitted_by_parent: Mapping[str | None, Sequence[str]],
    *,
    engine_notices: Sequence[Any] = (),
    truncation: object = None,
) -> ResidueInventoryRefusal | None:
    """Prefer a direct target omission over a run-wide oxygen truncation."""
    matching = tuple(
        (None if parent is None else str(parent), str(species))
        for parent, species_rows in omitted_by_parent.items()
        for species in species_rows
        if _residue_channel_matches_target(target_formula, str(species), parent)
    )
    if not matching:
        return _residue_trajectory_truncation_target_refusal(target_formula, truncation)
    return ResidueInventoryRefusal(
        f"engine_omitted_channel:{target_formula}",
        json.dumps(
            {
                "target_formula": target_formula,
                "omitted_channels": tuple(species for _parent, species in matching),
                "omitted_parents": tuple(parent for parent, _species in matching),
                "engine_notices": tuple(engine_notices),
            },
            sort_keys=True,
            default=str,
        ),
    )


def _mass_loss_residue_target_refusal(
    formula: str, payload: object
) -> ResidueInventoryRefusal | None:
    """Check a cached mass-loss result for this oxide or element on the point arm."""
    if not isinstance(payload, str) or not payload:
        return None
    record = json.loads(payload)
    if not isinstance(record, Mapping):
        return None
    truncations = record.get("trajectory_truncation_by_trajectory", {})
    return _residue_engine_omitted_target_refusal(
        formula,
        record.get("engine_omitted_channels_by_parent", {}),
        engine_notices=record.get("engine_notice_texts", ()),
        truncation=truncations.get("point") if isinstance(truncations, Mapping) else None,
    )


def _openimcc_residue_pressure_values(
    base_pressure_bar: Mapping[str, float],
    channel_parents: Sequence[tuple[str, str | None]],
    pressure_exponents: Mapping[str, float],
    log10_pO2_bar: float,
    *,
    target_formula: str | None = None,
    engine_notices: Sequence[str] = (),
) -> tuple[dict[str, float], tuple[str, ...]]:
    """Scale present OpenIMCC pressures while keeping omitted channels absent."""
    omitted = tuple(
        species
        for species, _parent in channel_parents
        if species not in base_pressure_bar
    )
    if target_formula is not None:
        omitted_by_parent: defaultdict[str | None, list[str]] = defaultdict(list)
        for species, parent in channel_parents:
            if species in omitted:
                omitted_by_parent[parent].append(species)
        refusal = _residue_engine_omitted_target_refusal(
            target_formula,
            omitted_by_parent,
            engine_notices=engine_notices,
        )
        if refusal is not None:
            raise refusal
    pO2_bar = 10.0**float(log10_pO2_bar)
    pressures = {
        species: (
            float(base_pressure_bar[species])
            * pO2_bar ** pressure_exponents[species]
            * PA_PER_BAR
        )
        for species, _parent in channel_parents
        if species in base_pressure_bar
    }
    return pressures, omitted


def _make_residue_pressure_model(
    engine: str,
    gas_channels: Sequence[tuple[str, Sequence[Any]]],
    gas_pack: object,
    *,
    temperature_K: float,
    total_pressure_Pa: float,
    engine_metadata: dict[str, str],
    engine_flags: set[str],
    missing_channels_reason: str,
    caller: str,
    floor_inversion_diagnostics: dict[str, dict[str, object]] | None = None,
    target_formula: str | None = None,
    omission_trajectory: _ResidueOmissionTrajectory | None = None,
    defer_omission_commit: bool = False,
) -> Callable[[Mapping[str, float], float], Mapping[str, float]]:
    """Build the engine pressure closure shared by the residue cohorts."""
    trajectory = omission_trajectory or _ResidueOmissionTrajectory()
    pressure_exponents = {
        str(species): (
            1.0
            if str(species) == "O2"
            else -float(reaction[2]) / float(reaction[1])
        )
        for species, reaction in gas_channels
    }
    if engine == "openimcc":
        from openimcc.kernel import ImccNonconvergenceError

        from simulator.diagnostic_helpers.binary_pot_battery import (
            _ENGINE_OUTER_TIMEOUT_S,
        )
        from simulator.melt_backend import openimcc_bridge

        pressure_state_cache: dict[
            tuple[tuple[str, float], ...],
            tuple[Mapping[str, float], tuple[str, ...], Callable[..., None]],
        ] = {}
        omitted_channels = trajectory.omitted_channels
        omitted_channels_by_parent = trajectory.omitted_channels_by_parent
        engine_notice_texts = trajectory.engine_notice_texts
        omission_notices = trajectory.omission_notices
        omitted_first_by_channel = trajectory.first_by_channel
        channel_parents = {
            str(species): (
                None
                if reaction[0] is None or not str(reaction[0]).strip()
                else str(reaction[0])
            )
            for species, reaction in gas_channels
        }
        # Frozen on the first out-of-domain inventory so later steps, whose
        # in-domain moles have moved, do not mint a second wt% flag.
        frozen_spectator_flag: list[str] = []

        def pressure_model(
            inventory: Mapping[str, float], log10_pO2_bar: float
        ) -> Mapping[str, float]:
            key = tuple(
                sorted((str(oxide), float(amount)) for oxide, amount in inventory.items())
            )
            cached = pressure_state_cache.get(key)
            if cached is None:
                current_composition = {
                    oxide: amount for oxide, amount in key if amount > 0.0
                }
                # Same object when every positive oxide is in the parent basis,
                # so an in-domain charge keeps today's cache key and floats.
                engine_composition, spectators = (
                    _partition_openimcc_residue_composition(current_composition)
                )
                if spectators and not engine_composition:
                    raise ResidueInventoryRefusal(
                        "initial_composition_invalid",
                        "no oxide inside the IMCC-SF04 parent basis",
                    )
                try:
                    timeout_s = _ENGINE_OUTER_TIMEOUT_S["openimcc"]
                    state = _cached_isolated_openimcc_state(
                        engine_composition,
                        temperature_K,
                        timeout_s=timeout_s,
                        allow_extrapolation=True,
                        allow_out_of_envelope=True,
                    )
                except ImccNonconvergenceError as exc:
                    raise ResidueEngineNonconvergence("openimcc", str(exc)) from exc
                except TimeoutError as exc:
                    raise ResidueEngineNonconvergence(
                        "openimcc",
                        f"{caller} OpenIMCC timeout: {exc}",
                        reason=f"engine_timeout:openimcc:{caller.lower().replace(' ', '_')}",
                    ) from exc
                flags = {str(flag) for flag in state.flags}
                if state.extrapolated:
                    flags.add("openimcc_extrapolated")
                metadata = {
                    "model_id": state.pack_model_id,
                    "datapack_version": state.pack_version,
                    "pack_digest": state.pack_digest,
                    "openimcc_version": state.openimcc_version,
                }
                base_pressure_bar = openimcc_bridge.evaluate_gas(
                    state.parent_oxide_activities,
                    temperature_K,
                    1.0,
                    gas_pack,
                    parent_oxides=state.parent_oxides,
                    allow_extrapolation=True,
                    gas_pack_selection=(
                        openimcc_bridge.DEFAULT_GAS_PACK_SELECTION
                    ),
                )
                engine_notices = tuple(
                    str(notice) for notice in getattr(state, "notices", ()) or ()
                )

                def publish_state(_logp, _inventory):
                    if spectators:
                        if not frozen_spectator_flag:
                            frozen_spectator_flag.append(
                                _residue_spectator_flag(
                                    current_composition, spectators, gas_channels
                                )
                            )
                        engine_flags.add(frozen_spectator_flag[0])
                    engine_flags.update(flags)
                    engine_metadata.update(metadata)
                    engine_notice_texts.update(engine_notices)

                pressure_state_cache[key] = base_pressure_bar, engine_notices, publish_state
            else:
                base_pressure_bar, engine_notices, publish_state = cached
            if defer_omission_commit:
                pressure_model._on_accepted_evaluation = publish_state
            else:
                publish_state(log10_pO2_bar, inventory)
            pressures, missing = _openimcc_residue_pressure_values(
                base_pressure_bar,
                tuple(channel_parents.items()),
                pressure_exponents,
                log10_pO2_bar,
                target_formula=target_formula,
                engine_notices=engine_notices,
            )
            if not defer_omission_commit:
                trajectory.record_omissions(missing, channel_parents)
                _record_openimcc_residue_omissions(pressure_model)
            if missing and not defer_omission_commit:
                from simulator.battery.enums import NoticeKind, Quantity
                from simulator.battery.records import Notice

                notice = Notice(
                    kind=NoticeKind.INPUT_OMITTED,
                    affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                    reason=_openimcc_residue_omission_reason(
                        tuple(omitted_channels),
                        engine_notices,
                        omitted_first_by_channel,
                    ),
                    origin="engine:openimcc",
                )
                if notice not in omission_notices:
                    omission_notices.append(notice)
            return {
                species: pressure
                for species, pressure in pressures.items()
                if species not in omitted_channels
            }

        pressure_model.engine_omitted_channels = omitted_channels
        pressure_model.engine_omitted_channels_by_parent = omitted_channels_by_parent
        pressure_model.engine_omitted_first_by_channel = omitted_first_by_channel
        pressure_model.engine_notice_texts = engine_notice_texts
        pressure_model.engine_omission_notices = omission_notices
        pressure_model.engine = "openimcc"
        pressure_model._residue_omission_trajectory = trajectory
        return pressure_model

    if engine == "internal-analytical":
        from simulator.diagnostic_helpers.binary_pot_battery import (
            PO2_COMMANDED,
            Po2Request,
            _InternalAnalyticalInputRefusal,
            internal_analytical_residue_vapor_pressure,
            _new_internal_analytical_core,
        )
        from simulator.chemistry.offgas_fo2 import OffgasFO2Unavailable, _oxygen_atom_partial_pressure_bar
        from simulator.vapour_rail.nasa_cea import NasaCeaError

        analytical_core = _new_internal_analytical_core()
        accepted_diagnostics_by_logp: dict[
            float, tuple[dict[str, object], ...]
        ] = {}
        pending_omission_diagnostics_by_evaluation: dict[
            tuple[tuple[tuple[str, float], ...], float],
            tuple[tuple[Any, ...], dict[str, dict[str, Any]], set[str]],
        ] = {}

        def accept_pressure_diagnostics(
            log10_pO2_bar: float,
            inventory: Mapping[str, float] | None = None,
        ) -> None:
            key = float(log10_pO2_bar)
            if floor_inversion_diagnostics is not None:
                for diagnostic in accepted_diagnostics_by_logp.get(key, ()):
                    floor_inversion_diagnostics.setdefault(
                        str(diagnostic["species"]), diagnostic
                    )
            pending_key = None
            if inventory is not None:
                inventory_key = tuple(
                    sorted((str(oxide), float(amount)) for oxide, amount in inventory.items())
                )
                exact_key = (inventory_key, key)
                if exact_key in pending_omission_diagnostics_by_evaluation:
                    pending_key = exact_key
                else:
                    matches = [
                        candidate
                        for candidate in pending_omission_diagnostics_by_evaluation
                        if candidate[0] == inventory_key
                        and abs(candidate[1] - key) <= 1.0e-10
                    ]
                    if matches:
                        pending_key = min(matches, key=lambda item: abs(item[1] - key))
            else:
                matches = [
                    candidate
                    for candidate in pending_omission_diagnostics_by_evaluation
                    if abs(candidate[1] - key) <= 1.0e-10
                ]
                if matches:
                    pending_key = matches[-1]
            pending = (
                pending_omission_diagnostics_by_evaluation.pop(pending_key)
                if pending_key is not None
                else None
            )
            if pending is not None:
                evaluation_notices, evaluation_records, evaluation_noticed = pending
                for notice in evaluation_notices:
                    if notice not in omission_notices:
                        omission_notices.append(notice)
                omission_records.update(evaluation_records)
                noticed_omissions.update(evaluation_noticed)

        omission_notices: list[Any] = []
        omission_records: dict[str, dict[str, Any]] = {}
        noticed_omissions: set[str] = set()
        def pressure_model(
            inventory: Mapping[str, float], log10_pO2_bar: float
        ) -> Mapping[str, float]:
            try:
                response = internal_analytical_residue_vapor_pressure(
                    core=analytical_core,
                    temperature_C=temperature_K - 273.15,
                    pressure_bar=total_pressure_Pa / PA_PER_BAR,
                    composition_kg=None,
                    composition_mol=inventory,
                    fO2_log=log10_pO2_bar,
                    po2_request=Po2Request(
                        mode=PO2_COMMANDED,
                        po2_bar=10.0**float(log10_pO2_bar),
                    ),
                    include_diagnostic_shadows=False,
                )
            except _InternalAnalyticalInputRefusal as exc:
                raise ResidueInventoryRefusal(exc.code, str(exc)) from exc
            pressures = _residue_pressures_by_formula(response.vapor_pressures_Pa)
            required = {str(species) for species, _reaction in gas_channels}
            pO2_bar = 10.0**float(log10_pO2_bar)
            if "O2" in required and "O2" not in pressures:
                pressures["O2"] = pO2_bar * PA_PER_BAR
            if "O" in required and "O" not in pressures:
                try:
                    pressures["O"] = _oxygen_atom_partial_pressure_bar(
                        temperature_K, pO2_bar,
                        extract_path=Path(__file__).resolve().parents[2] / "data/literature/extracts/nasa-cea-thermo.yaml",
                    ) * PA_PER_BAR
                except (OffgasFO2Unavailable, NasaCeaError, OSError) as exc:
                    raise ResidueInventoryRefusal("residue_oxygen_pressure_unavailable", str(exc)) from exc
            if defer_omission_commit:
                evaluation_notices: list[Any] = []
                evaluation_records: dict[str, dict[str, Any]] = {}
                evaluation_noticed: set[str] = set()
                _translate_recorded_pressure_omissions(
                    pressures,
                    response,
                    required,
                    evaluation_notices,
                    evaluation_records,
                    evaluation_noticed,
                )
                evaluation_key = tuple(
                    sorted((str(oxide), float(amount)) for oxide, amount in inventory.items())
                )
                pending_omission_diagnostics_by_evaluation[
                    (evaluation_key, float(log10_pO2_bar))
                ] = (
                    tuple(evaluation_notices),
                    evaluation_records,
                    evaluation_noticed,
                )
            else:
                _translate_recorded_pressure_omissions(
                    pressures,
                    response,
                    required,
                    omission_notices,
                    omission_records,
                    noticed_omissions,
                )
            if floor_inversion_diagnostics is not None:
                vapor_diagnostic = response.diagnostics.get(
                    "vapor_pressure_diagnostic"
                )
                floor_notices = (
                    vapor_diagnostic.get("pO2_floor_inversion_notices_by_species")
                    if isinstance(vapor_diagnostic, Mapping)
                    else None
                )
                evaluation_diagnostics: list[dict[str, object]] = []
                if isinstance(floor_notices, Mapping):
                    for species, detail in floor_notices.items():
                        if not isinstance(detail, Mapping):
                            continue
                        evaluation_diagnostics.append(
                            {
                                "kind": "floor_inversion",
                                "species": str(species),
                                "reason": str(
                                    detail.get("reason") or "floor_inversion"
                                ),
                                "original": detail.get("pO2_bar_used"),
                                "band": detail.get("certified_band"),
                                "detail": dict(detail),
                            }
                        )
                accepted_diagnostics_by_logp[float(log10_pO2_bar)] = tuple(
                    evaluation_diagnostics
                )
            # A missing channel is not a zero flux. NaO and KO are not aliases
            # of Na and K: the monoxide pO2 exponent has the opposite sign, and
            # the analytical catalog has no partial pressure for them or for Rb.
            missing = [
                str(species)
                for species, _reaction in gas_channels
                if str(species) not in pressures
            ]
            if missing:
                if floor_inversion_diagnostics is None:
                    detail = ", ".join(missing)
                else:
                    detail = json.dumps(
                        {
                            "missing_channels": missing,
                            "engine_floor_inversion_diagnostics": tuple(
                                floor_inversion_diagnostics.values()
                            ),
                        },
                        sort_keys=True,
                        default=str,
                        separators=(",", ":"),
                    )
                raise ResidueInventoryRefusal(missing_channels_reason, detail)
            return {
                str(species): float(pressures[str(species)])
                for species, _reaction in gas_channels
            }

        if floor_inversion_diagnostics is not None or defer_omission_commit:
            pressure_model._on_accepted_evaluation = accept_pressure_diagnostics
        pressure_model.below_threshold_omission_notices = omission_notices
        pressure_model.below_threshold_omission_records = omission_records
        pressure_model._residue_omission_trajectory = trajectory
        return pressure_model

    raise ResidueInventoryRefusal(
        "engine_capability_unsupported",
        f"engine={engine}; capability=free_evaporation_residue_integrator",
    )


def _located_point(located: object | None) -> float | None:
    if located is None:
        return None
    state = getattr(located, "state", None)
    if state is None or not getattr(state, "is_value", False):
        return None
    value = getattr(state, "value", None)
    kind = getattr(value, "kind", None)
    if getattr(kind, "value", kind) != "point":
        return None
    try:
        number = float(value.point)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _mass_loss_schedule_preset(
    experiment: Experiment | None,
    observation: Observation,
    source_document: Mapping[str, Any],
    temperature_K: float | None,
) -> Experiment | None:
    """Resolve an observation schedule, filling the Markova Table 2 holds."""
    if (
        observation.source_id != "kems-026-markova-1984"
        or experiment is None
        or temperature_K is None
    ):
        return experiment

    sample_id = str(experiment.experiment_id).rsplit("::", 1)[-1]
    if sample_id not in {"V", "VI"}:
        return experiment

    method_context = next(
        (
            context
            for block in (source_document.get("species") or {}).values()
            if isinstance(block, Mapping)
            for context in block.get("context", ()) or ()
            if isinstance(context, Mapping)
            if context.get("observation_id")
            == "markova_1984_kems_method_stepwise_heating"
        ),
        None,
    )
    method_values = None if method_context is None else method_context.get("values")
    step_duration_min = (
        method_values.get("step_duration_min")
        if isinstance(method_values, Mapping)
        else None
    )
    if not isinstance(step_duration_min, (int, float)) or step_duration_min <= 0:
        return experiment

    table = next(
        (
            row
            for block in (source_document.get("species") or {}).values()
            if isinstance(block, Mapping)
            for row in block.get("observations", ()) or ()
            if isinstance(row, Mapping)
            and row.get("observation_id", "").startswith(
                "markova_1984_table2_residual_melt_"
            )
            and isinstance(row.get("values"), Mapping)
            and row["values"].get("composition_id") == sample_id
        ),
        None,
    )
    if table is None:
        return experiment

    series = table["values"].get("series") or ()
    # The T=0 row is the initial charge, not a run temperature or a hold.
    printed_steps = [
        row
        for row in series
        if isinstance(row, Mapping)
        and isinstance(row.get("T_C"), (int, float))
        and float(row["T_C"]) > 0.0
        and isinstance(row.get("mass_loss_pct"), (int, float))
    ]
    target_C = float(temperature_K) - CELSIUS_TO_KELVIN_OFFSET
    target_index = next(
        (
            index
            for index, row in enumerate(printed_steps)
            if math.isclose(float(row["T_C"]), target_C, abs_tol=0.01)
        ),
        None,
    )
    if target_index is None:
        return experiment
    printed_steps = printed_steps[: target_index + 1]
    if any(
        float(right["T_C"]) <= float(left["T_C"])
        for left, right in zip(printed_steps, printed_steps[1:])
    ):
        return experiment

    # Premise: each inferred Table 2 temperature is held for the printed 15 min.
    # Algebra: t_total = Σ(15 min per step) = n × 15 min; each interval uses its listed T.
    # Unit check: n × min × 60 s/min leaves seconds.
    # Sanity value: the final VI grid has 11 holds, so t_total = 165 min = 9900 s.
    step_duration_s = float(step_duration_min) * float(_SECONDS_PER_MINUTE)
    duration_locator_raw = method_context.get("locator", {})
    duration_locator = (
        Locator(**{
            key: duration_locator_raw[key]
            for key in (
                "page", "published_page", "pdf_page_index", "table", "paragraph",
                "section", "note",
            )
            if duration_locator_raw.get(key) is not None
        })
        if isinstance(duration_locator_raw, Mapping)
        else None
    )
    setpoints = []
    for row in printed_steps:
        locator_raw = row.get("locator")
        locator = (
            Locator(**{
                key: locator_raw[key]
                for key in (
                    "page", "published_page", "pdf_page_index", "table",
                    "note",
                )
                if locator_raw.get(key) is not None
            })
            if isinstance(locator_raw, Mapping)
            else None
        )
        setpoints.append(
            ThermalSetpoint(
                temperature_K=Located(
                    State.of(
                        Value(
                            ValueKind.POINT,
                            point=Decimal(
                                str(
                                    float(row["T_C"])
                                    + CELSIUS_TO_KELVIN_OFFSET
                                )
                            ),
                        )
                    ),
                    locator,
                ),
                hold_duration_s=Located(
                    State.of(
                        Value(ValueKind.POINT, point=Decimal(str(step_duration_s)))
                    ),
                    duration_locator,
                ),
            )
        )
    total_duration_s = step_duration_s * len(setpoints)
    existing_schedule = experiment.thermal_schedule or ThermalSchedule()
    existing_method = existing_schedule.method
    original_method = (
        str(existing_method.state.value)
        if existing_method is not None and existing_method.state.is_value
        else "stepwise heating"
    )
    schedule_assumption = (
        "mass_loss_schedule_assumption: scoring preset: Markova 1984 step schedule; "
        "stated assumption: "
        "15-minute holds at each nonzero printed Table 2 temperature through this row, "
        "in table order; step set inferred from the table T grid"
    )
    schedule = replace(
        existing_schedule,
        method=Located(
            State.of(f"{original_method}; {schedule_assumption}"),
            None if existing_method is None else existing_method.locator,
        ),
        setpoints_and_holds=tuple(setpoints),
        total_duration_s=Located(
            State.of(
                Value(ValueKind.POINT, point=Decimal(str(total_duration_s)))
            )
        ),
    )
    return replace(experiment, thermal_schedule=schedule)


def _markova_mass_loss_schedule_for_experiment(
    experiment: object | None,
) -> tuple[ThermalSchedule, str] | None:
    """Return the typed Markova schedule and its assumption notice, if present."""
    schedule = getattr(experiment, "thermal_schedule", None)
    if not isinstance(schedule, ThermalSchedule):
        return None
    method = getattr(schedule, "method", None)
    method_state = getattr(method, "state", None)
    method_text = str(getattr(method_state, "value", ""))
    if "scoring preset: Markova 1984 step schedule" not in method_text:
        return None
    flag_marker = "mass_loss_schedule_assumption:"
    flag_index = method_text.find(flag_marker)
    assumption = (
        method_text[flag_index:] if flag_index >= 0 else method_text
    )
    return schedule, assumption


def _printed_finite_number(carrier: object) -> float | None:
    """A finite printed number, including zero. Prose is not a number.

    Accepts a Located value or a State. A quoted number such as ``'60'``
    or ``'0'`` is a printed clock. A bound is not a point.
    """

    if carrier is None:
        return None
    state = getattr(carrier, "state", None)
    if state is None:
        state = carrier
    if not getattr(state, "is_value", False):
        return None
    value = getattr(state, "value", None)
    kind = getattr(value, "kind", None)
    if getattr(kind, "value", kind) == "point":
        value = getattr(value, "point", None)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(Decimal(text))
        except (InvalidOperation, ValueError, ArithmeticError):
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, (int, float, Decimal)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None
    return None


def _identity_exposure_duration_s(observation: object) -> tuple[float, str] | None:
    """identity.exposure.duration_s in seconds, including a printed zero."""

    identity = getattr(observation, "identity", None)
    exposure_state = getattr(identity, "exposure", None)
    if exposure_state is None or not getattr(exposure_state, "is_value", False):
        return None
    exposure = getattr(exposure_state, "value", None)
    number = _printed_finite_number(getattr(exposure, "duration_s", None))
    if number is None:
        return None
    return number, "identity.exposure.duration_s"


def _point_minute_duration(observation: object) -> tuple[float, str] | None:
    """The first located point time_min or duration_min, converted to seconds.

    1 min = 60 s. An unknown located minute does not block the next field.
    A printed zero is returned as 0 s.
    """

    point_conditions = getattr(observation, "point_conditions", None)
    if not isinstance(point_conditions, Mapping):
        return None
    for field in ("time_min", "duration_min"):
        located = point_conditions.get(field)
        if located is None or getattr(located, "locator", None) is None:
            continue
        number = _printed_finite_number(located)
        if number is None:
            continue
        return number * float(_SECONDS_PER_MINUTE), f"point_conditions.{field}"
    return None


def _v1_minute_duration(observation: object) -> tuple[float, str] | None:
    """A v1 minute clock already scaled to seconds by the printed-run index."""

    from simulator.battery.score import (
        _PRINTED_MINUTE_DURATION_FIELDS,
        _extract_run_amount,
        _residue_sample_token,
    )

    token = _residue_sample_token(observation)
    if not token:
        return None
    source_id = str(getattr(observation, "source_id", None) or "")
    for field in _PRINTED_MINUTE_DURATION_FIELDS:
        found = _extract_run_amount(source_id, token, field)
        if found is None:
            continue
        return float(found[0]), field
    return None


def _identity_sample_mass_kg(observation: object) -> float | None:
    """identity.sample_mass_kg when it is a positive number of kilograms."""

    identity = getattr(observation, "identity", None)
    number = _printed_finite_number(getattr(identity, "sample_mass_kg", None))
    if number is None or number <= 0.0:
        return None
    return number


def _printed_initial_mass_kg(observation: object) -> float | None:
    """v1 initial_mass_mg_as_printed, converted to kg by the printed-run index.

    1 mg = 1e-6 kg. Historical starting_weight_g and mass_before_mg stay
    on the residue mass owner and are not read here.
    """

    from simulator.battery.score import (
        _printed_input_by_field,
        _residue_sample_token,
    )

    token = _residue_sample_token(observation)
    if not token:
        return None
    source_id = str(getattr(observation, "source_id", None) or "")
    found = _printed_input_by_field(
        source_id, token, "initial_mass_mg_as_printed"
    )
    if found is None or found[0] <= 0:
        return None
    return float(found[0])


_FLAGGED_DURATION_FIELDS = frozenset({
    "identity.exposure.duration_s",
    "point_conditions.time_min",
    "point_conditions.duration_min",
    "duration_min_as_published",
    "time_min",
    "duration_min",
})


def _duration_seconds_with_source(
    experiment: object | None, observation: object | None
) -> tuple[float | None, str]:
    """Use the experiment duration, or a located printed row duration if absent."""

    def source_label(field: str, located: object | None) -> str:
        locator = getattr(located, "locator", None)
        if locator is None:
            return field
        parts = [
            f"{name}={value}"
            for name in ("page", "published_page", "pdf_page_index", "table")
            if (value := getattr(locator, name, None)) is not None
        ]
        note = getattr(locator, "note", None)
        if note is not None:
            parts.append(str(note))
        return f"{field} ({', '.join(parts)})" if parts else field

    schedule = getattr(experiment, "thermal_schedule", None)
    experiment_duration = (
        None if schedule is None else getattr(schedule, "total_duration_s", None)
    )
    experiment_duration_s = _located_point(experiment_duration)
    if experiment_duration_s is not None:
        markova_schedule = _markova_mass_loss_schedule_for_experiment(experiment)
        if markova_schedule is not None:
            return (
                experiment_duration_s,
                source_label(
                    "scoring_preset.markova_1984_step_schedule",
                    getattr(markova_schedule[0], "method", None),
                ),
            )
        return (
            experiment_duration_s,
            source_label("experiment.thermal_schedule.total_duration_s", experiment_duration),
        )

    # An unknown located duration_s/duration_h keeps its label when no
    # later clock is a positive number. A later printed zero is the same
    # absence and must not rename the Zhang zero-duration pin.
    fallback: tuple[float | None, str] | None = None
    point_conditions = getattr(observation, "point_conditions", None)
    if isinstance(point_conditions, Mapping):
        # Zhang's printed Time min. is stored as seconds in the extract:
        # 1 min × 60 s/min = 60 s (for example, 15 min = 900 s).
        for field in ("duration_s", "duration_h"):
            located = point_conditions.get(field)
            if located is None or getattr(located, "locator", None) is None:
                continue
            duration = _printed_finite_number(located)
            note = getattr(getattr(located, "locator", None), "note", None)
            if field == "duration_h" and isinstance(note, str) and (
                "each printed temperature step" in note
            ):
                # Markova's 15 min is one step in a cumulative series, not a
                # whole-run hold; the paper does not print the step count/total.
                return None, source_label(f"point_conditions.{field}", located)
            if field == "duration_h" and duration is not None:
                # 1 h × 3600 s/h = 3600 s; reuse the battery's seconds-per-hour constant.
                duration *= _SECONDS_PER_HOUR
            label = source_label(f"point_conditions.{field}", located)
            if duration is None:
                if fallback is None:
                    fallback = (None, label)
                continue
            return duration, label

    def admit_later(found: tuple[float, str] | None) -> tuple[float, str] | None:
        if found is None:
            return None
        amount, _label = found
        if amount > 0.0:
            return found
        if fallback is None and amount == 0.0:
            return found
        return None

    later = admit_later(_identity_exposure_duration_s(observation))
    if later is None:
        later = admit_later(_point_minute_duration(observation))
    if later is None:
        later = admit_later(_v1_minute_duration(observation))
    if later is not None:
        return later
    if fallback is not None:
        return fallback
    return None, "no located experiment or row duration"


class _FieldedOxideWeights(dict):
    """wt% map that also names the field the yield owner admitted."""

    field: str


def _tag_oxide_weights(weights: dict[str, float], field: str) -> dict[str, float]:
    tagged = _FieldedOxideWeights(weights)
    tagged.field = field
    return tagged


def _numeric_oxide_wt_map(value: object) -> dict[str, float] | None:
    """A component map of finite nonnegative numbers. A string is not a map."""

    if not isinstance(value, Mapping) or not value:
        return None
    weights: dict[str, float] = {}
    for name, amount in value.items():
        token = str(name)
        if token.startswith("_") or isinstance(amount, bool) or amount is None:
            continue
        if not isinstance(amount, (int, float, Decimal, str)):
            return None
        try:
            number = float(Decimal(str(amount)))
        except (InvalidOperation, ValueError, ArithmeticError):
            return None
        if not math.isfinite(number) or number < 0.0:
            return None
        weights[token] = number
    if not weights or not any(amount > 0.0 for amount in weights.values()):
        return None
    return weights


def _composition_oxide_wt_percent(composition: object) -> dict[str, float] | None:
    """wt% from a typed composition.

    mass_percent components are already wt% and do not go through the mole
    projector. mole_percent is a percent scale; the projector's
    w_i = 100 * n_i * M_i / sum(n_j * M_j) cancels that scale. None means
    the basis is not one this owner converts.
    """

    components = getattr(composition, "components", None)
    if not components:
        return None
    raw_basis = getattr(composition, "amount_basis", "")
    amount_basis = str(getattr(raw_basis, "value", raw_basis))
    if amount_basis == "mass_percent":
        try:
            weights = {str(oxide): float(amount) for oxide, amount in components}
        except (TypeError, ValueError, OverflowError) as exc:
            raise ResidueInventoryRefusal("initial_composition_invalid") from exc
    elif amount_basis in {
        "mole_fraction", "moles", "mole", "mole_percent", "mol_inventory",
    }:
        try:
            amounts = {str(oxide): float(amount) for oxide, amount in components}
        except (TypeError, ValueError, OverflowError) as exc:
            raise ResidueInventoryRefusal("initial_composition_invalid") from exc
        if any(not math.isfinite(x) or x < 0.0 for x in amounts.values()):
            raise ResidueInventoryRefusal("initial_composition_invalid")
        if not any(amount > 0.0 for amount in amounts.values()):
            raise ResidueInventoryRefusal("initial_composition_invalid")
        return _hashimoto_project_oxide_wt_pct(amounts)
    else:
        return None
    if any(not math.isfinite(x) or x < 0.0 for x in weights.values()):
        raise ResidueInventoryRefusal("initial_composition_invalid")
    if not any(amount > 0.0 for amount in weights.values()):
        raise ResidueInventoryRefusal("initial_composition_invalid")
    return weights


def _point_start_oxide_wt_percent(
    observation: object | None,
) -> tuple[dict[str, float], str] | None:
    point_conditions = getattr(observation, "point_conditions", None)
    if not isinstance(point_conditions, Mapping):
        return None
    field = "starting_composition"
    located = point_conditions.get(field)
    state = None if located is None else getattr(located, "state", None)
    if state is None or not getattr(state, "is_value", False):
        return None
    weights = _numeric_oxide_wt_map(getattr(state, "value", None))
    if weights is not None:
        return weights, f"point_conditions.{field}"
    return None


def _initial_oxide_wt_percent(
    sample: object, observation: object | None = None
) -> dict[str, float]:
    """Starting oxide wt% for the yield integrator.

    Only sample.initial_composition or a located point-condition start has a
    starting role. A sample's untyped printed map and an observation's identity
    composition may describe the final residue, so neither establishes the
    initial charge. The returned dict's ``field`` attribute names the source.
    Callers that replace this function with a plain dict supply no field, and
    no new notice is emitted.
    """

    initial = getattr(sample, "initial_composition", None)
    state = None if initial is None else getattr(initial, "state", None)
    if state is not None and getattr(state, "is_value", False):
        composition = getattr(state, "value", None)
        components = getattr(composition, "components", None)
        if not components:
            raise ResidueInventoryRefusal(
                "initial_composition_not_stated", "sample.initial_composition"
            )
        weights = _composition_oxide_wt_percent(composition)
        if weights is None:
            raw_basis = getattr(composition, "amount_basis", "")
            amount_basis = str(getattr(raw_basis, "value", raw_basis))
            raise ResidueInventoryRefusal(
                "initial_composition_basis_not_supported", amount_basis
            )
        return _tag_oxide_weights(weights, "sample.initial_composition")
    point = _point_start_oxide_wt_percent(observation)
    if point is not None:
        weights, field = point
        return _tag_oxide_weights(weights, field)
    raise ResidueInventoryRefusal(
        "initial_composition_not_stated", "sample.initial_composition"
    )


def _mass_loss_sourced_alphas(
    experiment: object,
    source_document: Mapping[str, Any],
    temperature_K: float,
) -> dict[str, dict[str, Any]]:
    """Resolve experiment-linked Arrhenius fits and exact-temperature points."""
    from simulator.battery.extract_context import iter_extract_context_containers

    experiment_id = str(getattr(experiment, "experiment_id", ""))
    local_id = experiment_id.rsplit("::", 1)[-1]
    document_experiment_ids = {
        str(item.get("experiment_id"))
        for item in (source_document.get("experiments") or ())
        if isinstance(item, Mapping) and item.get("experiment_id")
    }
    fits: dict[str, dict[str, Any]] = {}
    for _formula, rows in iter_extract_context_containers(source_document):
        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            applies = {
                str(name) for name in (row.get("applies_to_experiments") or ())
            }
            # A source that prints one campaign names that experiment on the
            # coefficient. Residue rows from the same document are migrated
            # under another id; the coefficient still belongs to them. A
            # document with two experiments keeps the id match, so one
            # campaign's coefficient is not applied to the other.
            same_campaign = (
                len(document_experiment_ids) == 1
                and bool(applies)
                and applies <= document_experiment_ids
            )
            if (
                local_id not in applies
                and experiment_id not in applies
                and not same_campaign
            ):
                continue
            values = row.get("values")
            if not isinstance(values, Mapping) or "alpha_form" not in values:
                continue
            form = values["alpha_form"]
            try:
                species = str(values["gas_species"]).removesuffix("(g)")
                locator = row["locator"]
                observation_id = row["observation_id"]
                if not species or not observation_id or not locator:
                    raise ValueError("alpha source identity or locator missing")
                if row["units"] != "dimensionless":
                    raise ValueError("unsupported alpha units")
                form_type = form["type"]
                if form_type == "arrhenius":
                    prefactor = float(form["gamma_o"])
                    energy = float(form["E_J_per_mol"])
                    gas_constant = float(form["R_J_per_mol_K"])
                    low, high = map(float, row["T_range_K"])
                    if (
                        not all(math.isfinite(x) for x in (
                            prefactor, energy, gas_constant, low, high, temperature_K
                        ))
                        or min(prefactor, gas_constant, low, temperature_K) <= 0.0
                        or energy < 0.0 or high < low
                    ):
                        raise ValueError("invalid Arrhenius alpha fit")
                    alpha, _sigma = _evaluate_extracted_arrhenius_alpha({
                        "gamma_o": prefactor, "E_J_per_mol": energy,
                        "R_J_per_mol_K": gas_constant,
                    }, temperature_K)
                    extrapolated = not low <= temperature_K <= high
                    domain = [low, high]
                elif form_type == "point":
                    point_temperature = float(form["temperature_K"])
                    alpha = float(form["alpha"])
                    if (
                        not math.isfinite(point_temperature)
                        or not math.isfinite(temperature_K)
                        or point_temperature <= 0.0
                    ):
                        raise ValueError("invalid point alpha temperature")
                    # A printed Table 4 coefficient belongs only to its named
                    # temperature series. No interpolation or temperature law
                    # is sourced, so any other segment uses the flagged default.
                    if temperature_K != point_temperature:
                        continue
                    extrapolated = False
                    domain = [point_temperature, point_temperature]
                else:
                    raise ValueError("unsupported alpha form")
                if not math.isfinite(alpha) or not 0.0 < alpha <= 1.0:
                    raise ValueError("alpha outside physical interval")
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ResidueInventoryRefusal(
                    "evaporation_coefficients_invalid", str(row.get("observation_id"))
                ) from exc
            if species in fits:
                raise ResidueInventoryRefusal(
                    "evaporation_coefficients_ambiguous", species
                )
            fits[species] = {
                "alpha": alpha,
                "source_observation_id": observation_id,
                "locator": dict(locator),
                "quote": row.get("quote"),
                "T_range_K": domain,
                "extrapolated": extrapolated,
                "alpha_form_type": form_type,
                "temperature_K": temperature_K,
            }
    return fits


# Float copy of the scorer's printed area scales. The integrator reads the
# SI value the scorer already stored. The Decimal owner is
# score._PRINTED_AREA_FIELD_SCALES. Converting this path would change the
# mass-loss floats.
_MASS_LOSS_EXPOSED_AREA_FIELDS = (
    ("exposed_area_m2", 1.0),
    ("exposed_area_mm2", 1.0e-6),
    ("exposed_area_cm2", 1.0e-4),
)


def _located_row_condition_point(
    observation: object | None,
    fields: tuple[tuple[str, float], ...],
) -> float | None:
    point_conditions = getattr(observation, "point_conditions", None)
    if not isinstance(point_conditions, Mapping):
        return None
    for field, si_scale in fields:
        located = point_conditions.get(field)
        if located is None or getattr(located, "locator", None) is None:
            continue
        value = _located_point(located)
        if value is None:
            state = getattr(located, "state", None)
            raw = getattr(state, "value", None)
            if not getattr(state, "is_value", False):
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError, OverflowError):
                continue
        if math.isfinite(value):
            return value * si_scale
    return None


def _mass_loss_equivalent_sphere_area_m2(
    sample_mass_kg: float,
    density_kg_m3: float,
) -> float:
    """Area of a sphere with the stated mass and density."""
    mass = float(sample_mass_kg)
    density = float(density_kg_m3)
    if not math.isfinite(mass) or mass <= 0.0:
        raise ResidueInventoryRefusal("sample_mass_not_stated")
    if not math.isfinite(density) or density <= 0.0:
        raise ResidueInventoryRefusal("sample_density_not_stated")
    # Premise: a levitated bead is a sphere, and for an unshaped powder or
    # pellet the sphere is the minimum surface area at fixed volume. Algebra:
    # V=m/rho and A=4*pi*r^2 with V=4*pi*r^3/3 give
    # A=(36*pi)^(1/3)*(m/rho)^(2/3). Unit check: kg/(kg/m^3)=m^3, then
    # (m^3)^(2/3)=m^2. Sanity: doubling mass at fixed density multiplies A
    # by 2^(2/3); a 10% density error changes A by about 7% because A scales
    # as rho^(-2/3). The sphere is a point estimate for a wire-loop bead and
    # a one-sided minimum-area bound for powder, pellets, and unknown shapes.
    return (36.0 * math.pi) ** (1.0 / 3.0) * (mass / density) ** (2.0 / 3.0)


def _mass_loss_printed_crucible_inner_diameter_m(
    experiment: object,
) -> tuple[float | None, str | None]:
    apparatus = getattr(experiment, "apparatus", None)
    geometry = None if apparatus is None else getattr(apparatus, "geometry", None)
    dimensions = (
        {} if geometry is None
        else getattr(geometry, "cell_internal_dimensions", None) or {}
    )
    for key in ("inner_diameter_m", "crucible_inner_diameter_m", "diameter_m"):
        located = dimensions.get(key)
        if located is None or getattr(located, "locator", None) is None:
            continue
        candidate = _located_point(located)
        if candidate is not None and candidate > 0.0:
            return candidate, key
    return None, None


def _mass_loss_default_area(
    experiment: object,
    observation: object,
    source: Mapping[str, Any],
    sample_mass_kg: float,
) -> dict[str, object]:
    """Choose and disclose the stated area default after printed geometry fails."""
    sample = getattr(experiment, "sample", None)
    form_located = getattr(sample, "form", None)
    form = (
        str(form_located.state.value).casefold()
        if (
            form_located is not None
            and form_located.state.is_value
            and form_located.locator is not None
        )
        else ""
    )
    form_basis = "migrated_sample_form" if form else None
    if not form:
        source_id = source.get("source_id")
        observation_id = getattr(observation, "observation_id", "")
        source_matches = bool(
            source_id and str(observation_id).startswith(f"{source_id}::")
        )
        row_name = getattr(getattr(observation, "locator", None), "paragraph", None)
        located_forms = set()
        for block in (source.get("species") or {}).values() if source_matches else ():
            for row in block.get("observations") or ():
                if not isinstance(row, Mapping):
                    continue
                sample_name = row.get("experiment")
                if (
                    row_name is not None
                    and sample_name is not None
                    and str(sample_name).casefold() != str(row_name).casefold()
                ):
                    continue
                surface = (row.get("equipment") or {}).get("sample_surface_area") or {}
                value = surface.get("value")
                locator = surface.get("locator")
                if (
                    isinstance(value, Mapping)
                    and isinstance(locator, Mapping)
                    and value.get("form")
                ):
                    located_forms.add(str(value["form"]).casefold())
        if len(located_forms) == 1:
            form = located_forms.pop()
            form_basis = "source_printed_sample_surface_form"
    diameter_m, diameter_source = _mass_loss_printed_crucible_inner_diameter_m(
        experiment
    )

    density = None
    density_tier = "not_required_source_printed_diameter"
    equivalent_sphere_area = None
    if diameter_m is None:
        source_density = _located_row_condition_point(
            observation,
            (("sample_density_kg_m3", 1.0), ("density_kg_m3", 1.0)),
        )
        density_tier = "source_printed_density"
        if source_density is None:
            volume = _located_point(getattr(sample, "volume_m3", None))
            volume_locator = getattr(getattr(sample, "volume_m3", None), "locator", None)
            mass_locator = getattr(getattr(sample, "mass_kg", None), "locator", None)
            if (
                volume is not None and volume > 0.0
                and volume_locator is not None and mass_locator is not None
            ):
                source_density = sample_mass_kg / volume
                density_tier = "source_printed_mass_over_volume"
        if source_density is None:
            from simulator.material_densities import resolve_melt_density_kg_m3

            # OpenIMCC exposes no liquid-density result on this residue path.
            # If an engine density reaches the resolver, it belongs in this
            # argument; here its documented fallback is labeled explicitly.
            density, density_tier = resolve_melt_density_kg_m3(None)
        else:
            density = source_density
        equivalent_sphere_area = _mass_loss_equivalent_sphere_area_m2(
            sample_mass_kg, density
        )
    form_is_powder_or_pellet = "powder" in form or "pellet" in form
    form_is_wire_loop = "loop" in form or "wire" in form
    form_is_bead = any(token in form for token in ("droplet", "bead", "levitat"))
    if diameter_m is not None:
        # A printed internal diameter gives a free circular surface when a
        # charge fills that cross-section: A=pi*d^2/4 (m^2). As d tends to
        # zero the free area tends to zero; reject non-positive diameters.
        area_m2 = math.pi * diameter_m**2 / 4.0
        basis = f"source_printed_cell_internal_diameter:{diameter_source}"
        geometry_direction = "point_estimate"
    else:
        assert equivalent_sphere_area is not None
        area_m2 = equivalent_sphere_area
        if form_is_wire_loop:
            basis = "geometry_assumed_equivalent_sphere_wire_loop_bead"
            geometry_direction = "point_estimate"
        elif form_is_bead:
            basis = "geometry_assumed_equivalent_sphere_printed_bead"
            geometry_direction = "point_estimate"
        elif form_is_powder_or_pellet:
            basis = "geometry_assumed_equivalent_sphere_lower_bound_area"
            geometry_direction = "one_sided_lower_bound"
        else:
            basis = "geometry_assumed_equivalent_sphere_shape_unverified"
            geometry_direction = "one_sided_lower_bound"

    density_areas = (
        tuple(sorted((
            _mass_loss_equivalent_sphere_area_m2(sample_mass_kg, density * 0.9),
            _mass_loss_equivalent_sphere_area_m2(sample_mass_kg, density * 1.1),
        )))
        if density is not None else ()
    )
    transport_length_m = (
        diameter_m
        if diameter_m is not None
        else math.sqrt(equivalent_sphere_area / math.pi)
    )
    transport_length_sensitivity_m = [
        math.sqrt(area / math.pi) for area in density_areas
    ]
    melt_note = (
        "; if the printed powder/pellet composition melts at a scheduled hold, "
        "it collapses toward a bead and the area bias narrows; collapse is not modeled"
        if form_is_powder_or_pellet else ""
    )
    return {
        "area_m2": area_m2,
        "basis": basis,
        "original_reason": (
            "underdetermined_apparatus: missing exposed_area_m2; no located "
            "row or experiment area is available"
        ),
        "density_kg_m3": density,
        "density_tier": density_tier,
        "density_sensitivity_kg_m3": (
            [density * 0.9, density * 1.1] if density is not None else None
        ),
        "area_sensitivity_m2": list(density_areas),
        "transport_length_m": transport_length_m,
        "transport_length_basis": (
            f"source_printed_cell_internal_diameter:{diameter_source}"
            if diameter_m is not None
            else "equivalent_sphere_diameter_from_sample_mass_and_density"
        ),
        "transport_length_sensitivity_m": transport_length_sensitivity_m,
        "geometry_direction": geometry_direction,
        "form": form or "not_printed",
        "form_basis": form_basis,
        "density_sensitivity_is_confidence_interval": False,
        "melt_collapse_note": melt_note.strip(),
    }


def _mass_loss_gas_film_length_m(
    experiment: object,
    observation: object,
    source: Mapping[str, Any],
    *,
    sample_mass_kg: float,
    area_default: Mapping[str, object] | None,
) -> tuple[float, str | None]:
    """Resolve sample-scale d for the existing stagnant-sphere R_gas owner."""
    printed_diameter_m, diameter_source = (
        _mass_loss_printed_crucible_inner_diameter_m(experiment)
    )
    if printed_diameter_m is not None:
        return printed_diameter_m, None

    geometry = area_default or _mass_loss_default_area(
        experiment, observation, source, sample_mass_kg
    )
    diameter_m = float(geometry["transport_length_m"])
    # Premise: for an equivalent sphere A=pi*d^2; algebra gives
    # d=sqrt(A/pi). Unit check: sqrt(m^2)=m. A printed crucible diameter has
    # already won above. At P_tot -> 0 the provider disables R_gas and returns
    # the free-molecular HKL limit, independent of this finite d.
    return diameter_m, (
        "mass_loss_gas_film_length_assumption: original_reason="
        "transport length not stated; "
        f"default=equivalent_sphere_diameter; d_m={diameter_m:.17g}; "
        f"density_kg_m3={geometry.get('density_kg_m3')}; "
        f"density_tier={geometry.get('density_tier')}; "
        f"basis={geometry.get('transport_length_basis')}; "
        f"sensitivity_m={geometry.get('transport_length_sensitivity_m')}"
    )


def _mass_loss_area_inputs(
    experiment: object,
    observation: object,
    source: Mapping[str, Any],
    *,
    sample_mass_kg: float,
) -> tuple[float, float, float | None, Mapping[str, object] | None]:
    """Use located initial area, validating printed endpoints when available."""
    source_id = source.get("source_id")
    observation_id = getattr(observation, "observation_id", "")
    source_matches = bool(
        source_id and str(observation_id).startswith(f"{source_id}::")
    )
    # Raw table row locators migrate to the observation paragraph; Experiment
    # Locator has no row field (its raw row is retained only as a note).
    row_name = getattr(getattr(observation, "locator", None), "paragraph", None)
    point = getattr(getattr(observation, "value", None), "point", None)
    if point is None or not 0.0 <= float(point) < 1.0:
        raise ResidueInventoryRefusal("observed_mass_loss_not_stated")
    observed_loss = float(point)
    matches = set()
    for block in (source.get("species") or {}).values() if source_matches else ():
        for row in block.get("observations") or ():
            surface = (row.get("equipment") or {}).get("sample_surface_area") or {}
            samples = surface.get("value")
            if not isinstance(samples, list):
                continue
            for sample in samples:
                if sample.get("sample") != row_name:
                    continue
                try:
                    uncertainty = surface["uncertainty"]
                    diameter = float(sample["diameter_mm"])
                    percent = float(uncertainty[
                        "one_mm_percent" if diameter == 1.0 else "larger_samples_percent"
                    ])
                    initial = float(sample["initial_area_mm2"]) * 1.0e-6
                    final = float(sample["final_area_mm2"]) * 1.0e-6
                    if not all(math.isfinite(x) and x > 0 for x in (
                        initial, final, diameter, percent
                    )) or diameter < 1.0 or not uncertainty.get("locator"):
                        raise ValueError("invalid area evidence")
                    matches.add((initial, final, percent / 100.0))
                except (KeyError, TypeError, ValueError) as exc:
                    raise ResidueInventoryRefusal("sample_area_uncertainty_not_stated") from exc
    if not matches:
        # Zhang Table S1 prints the initial exposed area but no final-area
        # endpoint. The geometry integrator needs A0 and derives its changing
        # area under the declared shrinking-sphere model; do not present that
        # modeled endpoint as a second source measurement.
        initial = _located_row_condition_point(
            observation, _MASS_LOSS_EXPOSED_AREA_FIELDS
        )
        sample = getattr(experiment, "sample", None)
        if initial is None or initial <= 0.0:
            apparatus = getattr(experiment, "apparatus", None)
            geometry = None if apparatus is None else getattr(apparatus, "geometry", None)
            initial = _located_point(
                None if geometry is None else getattr(geometry, "exposed_area_m2", None)
            )
        if initial is None or initial <= 0.0:
            sample_area = getattr(sample, "surface_area_m2", None)
            if sample_area is not None and getattr(sample_area, "locator", None) is not None:
                initial = _located_point(sample_area)
        if initial is None or initial <= 0.0:
            area_default = _mass_loss_default_area(
                experiment, observation, source, sample_mass_kg
            )
            initial = float(area_default["area_m2"])
        else:
            area_default = None
        return (
            initial,
            _self_similar_area_m2(initial, 1.0 - observed_loss, 1.0),
            None,
            area_default,
        )
    if len(matches) != 1:
        raise ResidueInventoryRefusal("sample_area_endpoints_not_stated")
    initial, final, relative_uncertainty = matches.pop()
    predicted_final = _self_similar_area_m2(initial, 1.0 - observed_loss, 1.0)
    if abs(final - predicted_final) > relative_uncertainty * predicted_final:
        raise ResidueInventoryRefusal("area_shape_not_self_similar", json.dumps({
            "initial_area_m2": initial, "final_area_m2": final,
            "self_similar_final_area_m2": predicted_final,
            "relative_area_uncertainty": relative_uncertainty,
        }, sort_keys=True))
    return initial, final, relative_uncertainty, None


def _ramp_segments(start_K: float, end_K: float, rate_K_s: float) -> tuple[tuple[float, float], ...]:
    """Composite midpoint quadrature for a linear heating ramp."""
    duration = (end_K - start_K) / rate_K_s
    steps = max(1, math.ceil(duration / float(_SECONDS_PER_MINUTE)))
    return tuple(
        (start_K + (end_K - start_K) * (index + 0.5) / steps, duration / steps)
        for index in range(steps)
    )


def _mass_loss_thermal_segments(
    experiment: object, temperature_K: float, duration_s: float,
) -> tuple[float, float, tuple[tuple[float, float], ...]]:
    """Return preheat rectangle and documented (T midpoint K, duration s)."""
    schedule = getattr(experiment, "thermal_schedule", None)
    total_duration = (
        None if schedule is None else getattr(schedule, "total_duration_s", None)
    )
    if _located_point(total_duration) is None:
        # Tachibana Table 3 and Zhang Table 1 report independent isothermal
        # runs: hold = printed Time; h × _SECONDS_PER_HOUR gives seconds
        # (Tachibana row 1: 8 h = 28800 s). Their shared ramp/preheat notes
        # are not per-row, so only the located row hold enters this path.
        return temperature_K, 0.0, ((temperature_K, duration_s),)
    markova_schedule = _markova_mass_loss_schedule_for_experiment(experiment)
    if markova_schedule is not None:
        schedule, _assumption = markova_schedule
        steps = []
        for setpoint in schedule.setpoints_and_holds or ():
            at = _located_point(setpoint.temperature_K)
            hold = _located_point(setpoint.hold_duration_s)
            if (
                at is None or hold is None or hold <= 0.0
                or (steps and at <= steps[-1][0])
            ):
                raise ResidueInventoryRefusal("thermal_schedule_invalid")
            steps.append((at, hold))
        # Premise: each inferred printed-temperature step holds for 15 min.
        # Algebra: total time is Σ(step holds); integrate each listed T over its hold.
        # Unit check: every hold and the summed duration are in seconds.
        # Sanity value: 11 VI holds give 11 × 900 s = 9900 s (165 min).
        scheduled_duration_s = math.fsum(hold for _at, hold in steps)
        if (
            not steps
            or not math.isclose(steps[-1][0], temperature_K, abs_tol=1e-9)
            or not math.isclose(scheduled_duration_s, duration_s, rel_tol=0.0, abs_tol=1e-9)
        ):
            raise ResidueInventoryRefusal("thermal_schedule_invalid")
        return max(at for at, _hold in steps), 0.0, tuple(steps)
    ramps = getattr(schedule, "ramps", None)
    method = getattr(getattr(schedule, "method", None), "state", None)
    method_text = str(getattr(method, "value", ""))
    if not ramps or "about an hour" not in method_text:
        raise ResidueInventoryRefusal("preheat_bound_not_stated")
    maximum = _located_point(ramps[0].start_temperature_K)
    if maximum is None:
        raise ResidueInventoryRefusal("preheat_maximum_not_stated")
    holds = {}
    for hold in getattr(schedule, "setpoints_and_holds", None) or ():
        at = _located_point(hold.temperature_K)
        duration = _located_point(hold.hold_duration_s)
        if at is None or duration is None or duration <= 0.0 or at in holds:
            raise ResidueInventoryRefusal("thermal_schedule_invalid")
        holds[at] = duration
    segments = []
    last = maximum
    for ramp in ramps:
        start = _located_point(ramp.start_temperature_K)
        end = _located_point(ramp.end_temperature_K)
        rate = _located_point(ramp.rate_K_s)
        if start != last or end is None or rate is None or rate <= 0.0 or end <= start:
            raise ResidueInventoryRefusal("thermal_schedule_invalid")
        segments.extend(_ramp_segments(start, end, rate))
        if end in holds:
            segments.append((end, holds.pop(end)))
        last = end
    if holds or last != temperature_K:
        raise ResidueInventoryRefusal("thermal_schedule_invalid")
    if duration_s > 0.0:
        segments.append((temperature_K, duration_s))
    # The source calls the preheat "about an hour". The rectangle uses that
    # printed approximate duration, never an invented start T or ramp rate.
    return maximum, _SECONDS_PER_HOUR, tuple(segments)


def _mass_loss_bound_gate(
    bound_kg: float, point_loss_kg: float, uncertainty_kg: float | None,
    *, preheat_bound_kg: float,
) -> dict[str, Any]:
    # The alpha=1 default is integrated as the point prediction and disclosed
    # per channel. Only the separate preheat rectangle remains outside L.
    # The bound gate therefore checks preheat against the modeled point loss.
    if not all(math.isfinite(x) and x >= 0.0 for x in (bound_kg, point_loss_kg)):
        raise ResidueInventoryRefusal("mass_loss_fraction_invalid")
    fraction = (bound_kg / point_loss_kg if point_loss_kg > 0.0
                else 0.0 if bound_kg == 0.0 else None)
    fraction_clause_passed = fraction is not None and fraction <= 0.01
    uncertainty_clause_passed = None if uncertainty_kg is None else bound_kg < uncertainty_kg
    diagnostics = {
        "fraction_clause_passed": fraction_clause_passed,
        "uncertainty_clause_passed": uncertainty_clause_passed,
        "point_loss_kg": point_loss_kg, "bound_kg": bound_kg, "bound_fraction": fraction,
        "preheat_bound_kg": preheat_bound_kg,
        "bulk_uncertainty_kg": uncertainty_kg,
        "uncertainty_clause": (
            "bulk mass-loss uncertainty not stated by source"
            if uncertainty_kg is None else "bound must be below stated bulk uncertainty"
        ),
    }
    if not fraction_clause_passed or uncertainty_clause_passed is False:
        raise ResidueInventoryRefusal(
            "preheat_bound_not_negligible", json.dumps(diagnostics, sort_keys=True)
        )
    return diagnostics


def _mass_loss_corner_bounds(
    inventory: Mapping[str, float], channels: Sequence[ResidueChannel],
    pressure_model: Callable[[Mapping[str, float], float], Mapping[str, float]],
    *, unsourced: Sequence[str], temperature_K: float, area_m2: float, duration_s: float,
    include_sourced: bool = False,
    carrier_pressure_Pa: float | None = None,
    carrier_gas: str = "N2",
    gas_film_length_m: float | None = None,
    buffered_fO2_log: float | None = None,
) -> tuple[dict[str, float], dict[str, Any]]:
    if _residue_trajectory_is_truncated(pressure_model):
        return {}, {"omitted_after_flux": True}
    all_omitted = _openimcc_all_channels_omitted_refusal(
        pressure_model, channels
    )
    if all_omitted is not None:
        raise all_omitted
    if (
        getattr(pressure_model, "engine", None) == "openimcc"
        and not channels
        and getattr(pressure_model, "engine_omitted_channels", ())
        and _residue_trajectory_has_flux(pressure_model)
    ):
        return {}, {"omitted_after_flux": True}
    terms = _channel_terms(channels)
    oxygen_channels = _residue_oxygen_channels(terms, inventory)
    # At fixed composition P_i is proportional to pO2**nu_i. The closure is
    # monotone: adding a releaser (nu<0) raises its root; adding a consumer
    # (nu>0) lowers it. Thus all alpha_i in [0,1] lie between the low corner
    # (releasers off, consumers on) and high corner (the reverse). Evaluate
    # each unsourced alpha=1 flux at its maximizing corner: low for nu<0,
    # high for nu>0, either for nu=0. Sum its OWN parent-oxide kg over dt;
    # sourced-flux suppression cannot cancel B. This envelope is not a joint
    # trajectory. The point arm and its original area/inventory remain L.
    roots = []
    if buffered_fO2_log is not None:
        buffered_pressure_bar = 10.0 ** float(buffered_fO2_log)
        roots = [buffered_pressure_bar, buffered_pressure_bar]
    else:
        for low_corner in (True, False):
            selected = tuple(
                replace(channel, alpha=(
                    1.0 if channel.pO2_exponent == 0.0
                    or (channel.pO2_exponent > 0.0) == low_corner else 0.0
                ), alpha_source="alpha<=1 oxygen-corner bound")
                if channel.species in unsourced else channel
                for channel in oxygen_channels
            )
            try:
                roots.append(_solve_vacuum_oxygen_balance(
                    lambda logp: pressure_model(inventory, logp), selected,
                    temperature_K=temperature_K,
                ).pO2_bar)
            except ValueError as exc:
                raise ResidueInventoryRefusal("residue_oxygen_balance_failed", str(exc)) from exc
    low, high = roots
    if low > high:
        raise ResidueInventoryRefusal("mass_loss_corner_order_invalid", str(roots))
    pressures = [pressure_model(inventory, math.log10(root) if root > 0.0 else 0.0)
                 for root in roots]
    # The oxygen solver skips zero-alpha terms. Check both returned maps
    # before selecting fluxes, including the supplier-free corner.
    for returned in pressures:
        try:
            _require_active_residue_pressures(pressure_model, terms, inventory, returned)
        except _ResidueChannelOmittedDuringRun as exc:
            raise ResidueInventoryRefusal("channel_missing", exc.species) from exc
    selected_pressures = {}
    inventory_caps = {}
    for term, channel in zip(terms, oxygen_channels):
        if (term.source.parent_oxide is None or not channel.active
                or (channel.species not in unsourced and not include_sourced)):
            continue
        if channel.species not in unsourced and term.source.alpha == 0.0:
            continue
        index = 0 if channel.pO2_exponent <= 0.0 else 1
        if roots[index] == 0.0 and channel.pO2_exponent < 0.0:
            # A negative-power pressure diverges at a supplier-free low
            # corner. Its physical finite-step ceiling is all available
            # parent, never a zero flux or a clipped logarithmic root.
            inventory_caps[channel.species] = (
                float(inventory.get(term.source.parent_oxide, 0.0))
                * _formula_terms(term.source.parent_oxide)[1]
            )
        else:
            selected_pressures[channel.species] = (
                0.0 if roots[index] == 0.0 and channel.pO2_exponent > 0.0
                else pressures[index][channel.species]
            )
    bound_terms = tuple(replace(term, source=replace(
        term.source, alpha=(1.0 if term.source.species in unsourced else term.source.alpha)
        if term.source.species in selected_pressures else 0.0,
        alpha_source="worst-corner envelope; sourced alphas retained",
    )) for term in terms if term.source.species in selected_pressures)
    rates = _finite_step_fluxes(
        bound_terms, inventory, temperature_K=temperature_K, area_m2=area_m2,
        pressures_Pa=selected_pressures, include_below_threshold=True,
        carrier_pressure_Pa=carrier_pressure_Pa,
        carrier_gas=carrier_gas,
        gas_film_length_m=gas_film_length_m,
    )
    bounds = {}
    for term in terms:
        species = term.source.species
        if species not in selected_pressures:
            continue
        if species not in rates:
            raise ResidueInventoryRefusal(
                "residue_flux_channel_missing", species
            )
        bounds[species] = (
            rates[species] * duration_s * term.oxide_per_product_kg
        )
    bounds.update(inventory_caps)
    return bounds, {"pO2_low_bar": low, "pO2_high_bar": high,
                    "inventory_capped_channels": sorted(inventory_caps)}

def predict_knudsen_residue_composition(
    engine: str, reference, experiment, observations, bench=None,
) -> dict[str, object]:
    """Predict a residue at its own printed loss, never at its measured composition."""
    from dataclasses import replace

    from simulator.battery.enums import AdmissionStatus, MEASURED_EVIDENCE, MethodToken, NoticeKind, Quantity, RegimeClass, ValueKind
    from simulator.battery.identity import quantity_token
    from simulator.battery.records import Notice
    from simulator.battery.source_oxygen import (
        SourceOxygenCondition, SourceOxygenFallback, _printed_source_oxygen_at_point, resolve_source_oxygen,
        source_oxygen_closure_notice,
    )
    from simulator.battery.validity import effusion_regime_unverified

    if engine not in {"openimcc", "internal-analytical"}:
        raise ResidueInventoryRefusal("engine_capability_unsupported", engine)
    if experiment is None or not experiment.method.is_value or experiment.method.value is not MethodToken.KNUDSEN_EFFUSION:
        raise ResidueInventoryRefusal("knudsen_near_saturation_invalid")
    environment = experiment.pressure_environment
    regime = environment.regime
    rows = tuple(observations)
    # Reuse the gas-pressure regime owner's printed Kn and p/d routes.
    # Absence remains the labelled Knudsen-method assumption; contradictory
    # numeric evidence is a refusal, not a reason to assume saturation.
    gas_regime = effusion_regime_unverified(
        experiment, Quantity.P_PARTIAL, observation=reference,
        point_observations=rows,
    )
    contradicted = any(
        not check.passed and (
            check.name == "orifice_pressure_to_diameter"
            or "knudsen_number_orifice" in check.detail
            or "printed_partial_pressure_sum_Pa" in check.detail
        ) for check in gas_regime.checks
    )
    if (regime.regime_class.is_value and regime.regime_class.value is not RegimeClass.MOLECULAR) or contradicted:
        raise ResidueInventoryRefusal("knudsen_near_saturation_invalid", "non-molecular orifice regime")
    wt_pct = _initial_oxide_wt_percent(experiment.sample, reference)
    # A unit reference mass fixes only the mol normalization; no sample mass
    # or apparatus scale is inferred from it. xi is invariant to this scale.
    initial = {oxide: weight / 100.0 / _formula_terms(oxide)[1] for oxide, weight in wt_pct.items()}
    anchors = {}
    for row in rows:
        if (row.experiment_id != reference.experiment_id or row.source_id != reference.source_id
            or quantity_token(row.identity) is not Quantity.MASS_LOSS_FRACTION
            or row.engine is not None or row.admission.status is not AdmissionStatus.ADMITTED
            or row.locator is None
            or not row.evidence.class_.is_value or row.evidence.class_.value not in MEASURED_EVIDENCE
            or row.value.kind is not ValueKind.POINT or row.value.point is None):
            continue
        temperature = row.identity.temperature_K
        if temperature is None or not temperature.is_value:
            continue  # T=0 initial-charge row is not a run temperature.
        t, x = float(temperature.value), float(row.value.point)
        if not math.isfinite(x) or not math.isfinite(t) or not 0.0 < x < 1.0 or t <= 0.0:
            raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")
        if t in anchors and anchors[t][0] != x:
            raise ResidueInventoryRefusal("measured_mass_loss_fraction_ambiguous")
        anchors[t] = (x, row)
    temperature = reference.identity.temperature_K
    if temperature is None or not temperature.is_value:
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")
    target_temperature = float(temperature.value)
    if target_temperature not in anchors:
        raise ResidueInventoryRefusal("measured_mass_loss_fraction_missing_or_invalid")
    if any(
        row.experiment_id == reference.experiment_id
        and row.source_id == reference.source_id
        and quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.engine is None and row.admission.status is AdmissionStatus.ADMITTED
        and row.identity.temperature_K is not None and row.identity.temperature_K.is_value
        and 0.0 < float(row.identity.temperature_K.value) <= target_temperature
        and float(row.identity.temperature_K.value) not in anchors
        for row in rows
    ):
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid", "a printed temperature has no measured mass-loss coordinate")
    path = [(x, t) for t, (x, row) in sorted(anchors.items()) if t <= target_temperature]
    target = anchors[target_temperature][0]
    if not path or any(b[0] <= a[0] for a, b in zip(path, path[1:])):
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")
    schedule = experiment.thermal_schedule
    if schedule is None or schedule.method is None or not schedule.method.state.is_value:
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid", "thermal_schedule.method")

    notices = [Notice(
        kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason="T path is the printed step temperatures held over each mass-loss interval; ramp time between steps not modelled",
        origin="Knudsen residue extent",
    ), Notice(
        kind=NoticeKind.UNVERIFIED_APPARATUS,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason="near-saturation and molecular effusion assumed from the printed Knudsen method; unprinted geometry cannot verify cell saturation",
        origin="Knudsen residue extent",
    )]
    oxygen_sources, source_logs = [], []
    for x, t in path:
        anchor = anchors[t][1]
        # The current residue row may carry a directly printed oxygen condition;
        # its composition value is never consumed by the prediction.
        condition_row = reference if t == target_temperature else anchor
        printed = _printed_source_oxygen_at_point(condition_row, rows)
        pressure = printed[0] if isinstance(printed, tuple) else None
        source = "source_printed"
        used = printed[1] if isinstance(printed, tuple) else ()
        if pressure is None:
            oxygen = printed if isinstance(printed, SourceOxygenFallback) else resolve_source_oxygen(condition_row, rows, bench)
            if isinstance(oxygen, SourceOxygenCondition):
                pressure = oxygen.observation.value.point
                source = "cell_material_gas_ratio" if "cell-metal activity" in oxygen.observation.derivation.relation else "source_printed"
                used = tuple(sorted(oxygen.used_observations))
            else:
                source = "d142_closure"
                flagged = replace(condition_row, provenance={
                    **(condition_row.provenance or {}), "source_oxygen_fallback": oxygen.reason.value,
                })
                notice = source_oxygen_closure_notice(Quantity.RESIDUE_COMPONENT_COMPOSITION, flagged)
                notice = replace(notice, reason=notice.reason + "; SC-360: d-142 is about 3 dex (W) / 2.5 dex (Mo) above measured cell pO2; pO2 sets relative volatility via P_i proportional to pO2^-nu")
                if notice not in notices:
                    notices.append(notice)
        source_logs.append(None if pressure is None else math.log10(float(pressure) / PA_PER_BAR))
        oxygen_sources.append({"mass_loss_fraction": x, "temperature_K": t, "source": source, "used_observations": used})
    provenance = {
        "measured_mass_loss_fraction": target, "temperature_path": path,
        "oxygen_sources": oxygen_sources,
    }
    pressure_callbacks: dict[float, Callable[..., Mapping[str, float]]] = {}
    diagnostic_pressure_callbacks: dict[float, Callable[..., Mapping[str, float]]] = {}
    try:
        try:
            from openimcc import load_gas_datapack
        except ImportError as exc:
            raise ResidueInventoryRefusal("openimcc_not_importable", str(exc)) from exc
        from simulator.diagnostic_helpers.binary_pot_battery import _openimcc_gas_channels_and_omission_notices

        gas_pack = load_gas_datapack()
        gas_channels, omissions = _openimcc_gas_channels_and_omission_notices(tuple(initial), gas_pack)
        if omissions:
            raise ResidueInventoryRefusal("residue_gas_channel_missing", str(omissions))
        active_gas_channels = list(gas_channels)
        channels = tuple(ResidueChannel(str(s), str(s), parent, 1.0,
                        "near-saturated molecular effusion; common orifice factor cancels")
                         for s, (parent, _, _) in gas_channels)
        flags, metadata = set(), {}
        diagnostic_flags, diagnostic_metadata = set(), {}
        target_formula = reference.identity.species.formula
        if not any(
            _residue_channel_matches_target(
                str(target_formula), str(species), parent
            )
            for species, (parent, _n, _o2) in gas_channels
        ):
            raise ResidueInventoryRefusal("residue_gas_channels_missing")

        def make_pressure_model(callbacks, arm_metadata, arm_flags):
            trajectory = _ResidueOmissionTrajectory()

            def pressure_model(inventory, logp, temperature_K):
                if temperature_K not in callbacks:
                    callbacks[temperature_K] = _make_residue_pressure_model(
                        engine, active_gas_channels, gas_pack,
                        temperature_K=temperature_K,
                        total_pressure_Pa=(
                            _located_point(environment.total_pressure_Pa) or 0.0
                        ),
                        engine_metadata=arm_metadata,
                        engine_flags=arm_flags,
                        missing_channels_reason="residue_pressure_channels_missing",
                        caller="Knudsen residue prediction",
                        target_formula=None,
                        omission_trajectory=trajectory,
                        defer_omission_commit=True,
                    )
                callback = callbacks[temperature_K]
                step_context = getattr(
                    pressure_model, "_residue_step_context", None
                )
                if isinstance(step_context, Mapping):
                    callback._residue_step_context = step_context
                pressures = callback(inventory, logp)
                accepted_callback = getattr(
                    callback, "_on_accepted_evaluation", None
                )
                if callable(accepted_callback):
                    pressure_model._on_accepted_evaluation = accepted_callback
                omitted = getattr(pressure_model, "engine_omitted_channels", None)
                if omitted is not None:
                    omitted.update(
                        getattr(callback, "engine_omitted_channels", ()) or ()
                    )
                by_parent = getattr(
                    pressure_model, "engine_omitted_channels_by_parent", None
                )
                for parent, species in (
                    getattr(callback, "engine_omitted_channels_by_parent", {}) or {}
                ).items():
                    if parent is not None:
                        by_parent.setdefault(parent, set()).update(species)
                notices = getattr(pressure_model, "engine_notice_texts", None)
                if notices is not None:
                    notices.update(
                        getattr(callback, "engine_notice_texts", ()) or ()
                    )
                first = getattr(callback, "engine_omitted_first_by_channel", {}) or {}
                for species, record in first.items():
                    if isinstance(record, Mapping):
                        trajectory.first_by_channel.setdefault(str(species), dict(record))
                for notice in getattr(callback, "engine_omission_notices", ()) or ():
                    if notice not in trajectory.omission_notices:
                        trajectory.omission_notices.append(notice)
                available = getattr(
                    pressure_model, "engine_available_channels", None
                )
                if available is None:
                    pressure_model.engine_available_channels = set(pressures)
                return {
                    species: pressure
                    for species, pressure in pressures.items()
                    if species not in trajectory.omitted_channels
                }

            if engine == "openimcc":
                pressure_model.engine = "openimcc"
                pressure_model.engine_available_channels = {
                    channel.species for channel in channels
                }
                pressure_model.engine_omitted_channels = trajectory.omitted_channels
                pressure_model.engine_omitted_channels_by_parent = (
                    trajectory.omitted_channels_by_parent
                )
                pressure_model.engine_omitted_first_by_channel = (
                    trajectory.first_by_channel
                )
                pressure_model.engine_notice_texts = trajectory.engine_notice_texts
                pressure_model.engine_omission_notices = trajectory.omission_notices
                pressure_model._residue_omission_trajectory = trajectory
            else:
                pressure_model._residue_omission_trajectory = trajectory
            return pressure_model

        primary_pressure_model = make_pressure_model(
            pressure_callbacks, metadata, flags
        )
        diagnostic_pressure_model = make_pressure_model(
            diagnostic_pressure_callbacks,
            diagnostic_metadata,
            diagnostic_flags,
        )

        kwargs = dict(temperature_path=path, measured_mass_loss_fraction=target,
                      near_saturated=True, source_fO2_log_by_interval=source_logs)
        primary_trajectory = primary_pressure_model._residue_omission_trajectory
        try:
            primary = integrate_knudsen_residue_inventory(
                initial, channels, primary_pressure_model, **kwargs
            )
        except ResidueInventoryRefusal as exc:
            if exc.reason == "engine_omitted_all_channels":
                omission = _residue_engine_omitted_target_refusal(
                    target_formula, primary_trajectory.omitted_channels_by_parent,
                    engine_notices=tuple(sorted(primary_trajectory.engine_notice_texts)),
                )
                if omission is not None:
                    raise omission from exc
            raise
        composition = _hashimoto_project_oxide_wt_pct(primary.residue_mol)
        diagnostic = {}
        try:
            linear = integrate_knudsen_residue_inventory(
                initial, channels, diagnostic_pressure_model, **kwargs,
                linear_temperature=True,
            )
            linear_composition = _hashimoto_project_oxide_wt_pct(linear.residue_mol)
            diagnostic = {"composition_wt_pct": linear_composition,
                          "difference_from_step_hold_wt_pct": {k: linear_composition[k] - v for k, v in composition.items()}}
            diagnostic_trajectory = (
                diagnostic_pressure_model._residue_omission_trajectory
            )
            diagnostic_by_parent = {
                str(parent): tuple(sorted(species))
                for parent, species in diagnostic_trajectory.omitted_channels_by_parent.items()
                if parent is not None and species
            }
            if diagnostic_by_parent:
                diagnostic["engine_omitted_channels_by_parent"] = diagnostic_by_parent
            if diagnostic_trajectory.engine_notice_texts:
                diagnostic["engine_notice_texts"] = tuple(sorted(
                    diagnostic_trajectory.engine_notice_texts
                ))
            if diagnostic_trajectory.first_by_channel:
                diagnostic["engine_omitted_first_by_channel"] = {
                    species: dict(record)
                    for species, record in diagnostic_trajectory.first_by_channel.items()
                }
        except (ResidueInventoryRefusal, ResidueEngineNonconvergence) as exc:
            diagnostic = {"refusal": getattr(exc, "reason", str(exc))}
            diagnostic_trajectory = diagnostic_pressure_model._residue_omission_trajectory
            if diagnostic_trajectory.omitted_channels_by_parent:
                diagnostic["engine_omitted_channels_by_parent"] = {
                    str(parent): tuple(sorted(species))
                    for parent, species in diagnostic_trajectory.omitted_channels_by_parent.items()
                    if parent is not None and species
                }
        diagnostic_notices = list(diagnostic_trajectory.omission_notices)
        _append_omission_notices(diagnostic_notices, diagnostic_pressure_callbacks)
        if diagnostic_notices:
            diagnostic["notices"] = tuple(diagnostic_notices)
        _append_omission_notices(notices, pressure_callbacks)
        for notice in primary_trajectory.omission_notices:
            if notice not in notices:
                notices.append(notice)
        formula_oxygen_atoms_mol = math.fsum(
            amount * _formula_terms(oxide)[0].get("O", 0.0)
            for oxide, amount in primary.residue_mol.items()
        )
        omitted_by_parent = {
            str(parent): tuple(sorted(species))
            for parent, species in primary_trajectory.omitted_channels_by_parent.items()
            if parent is not None and species
        }
        trajectory_truncation = _residue_trajectory_truncation_record(
            primary_trajectory
        )
        engine_notice_texts = primary_trajectory.engine_notice_texts
        return {
            "composition_wt_pct": composition, "linear_temperature_diagnostic": diagnostic,
            "measured_mass_loss_fraction": target, "temperature_path": path,
            "oxygen_sources": oxygen_sources, "notices": tuple(notices),
            "initial_inventory_mol": dict(initial),
            "final_inventory_mol": dict(primary.residue_mol),
            "retained_oxygen_atoms_mol": primary.retained_oxygen_atoms_mol,
            "final_bulk_mass_adjustment_kg": (
                primary.retained_oxygen_atoms_mol - formula_oxygen_atoms_mol
            ) * _formula_terms("O")[1],
            "atom_closure_mol": dict(primary.atom_closure_mol),
            "escaped_mass_fraction": math.fsum(n * _formula_terms(s)[1] for s, n in primary.evaporated_mol.items()) / math.fsum(n * _formula_terms(s)[1] for s, n in initial.items()),
            "engine_flags": tuple(sorted(flags)), "engine_metadata": metadata,
            **(
                {
                    "engine_omitted_channels_by_parent": omitted_by_parent
                }
                if omitted_by_parent
                else {}
            ),
            **(
                {"engine_notice_texts": tuple(sorted(engine_notice_texts))}
                if engine_notice_texts
                else {}
            ),
            **(
                {"trajectory_truncation": trajectory_truncation}
                if trajectory_truncation is not None
                else {}
            ),
        }
    except (ResidueInventoryRefusal, ResidueEngineNonconvergence) as exc:
        _append_omission_notices(notices, pressure_callbacks)
        exc.provenance = provenance
        exc.notices = tuple(notices)
        raise


def _mass_loss_row_carrier_gas(observation: object | None) -> str | None:
    """Read a located hold atmosphere when experiment sweep gas is unknown."""
    point_conditions = getattr(observation, "point_conditions", None)
    if not isinstance(point_conditions, Mapping):
        return None
    located = point_conditions.get("atmosphere")
    state = getattr(located, "state", None)
    if (
        located is None
        or getattr(located, "locator", None) is None
        or state is None
        or not getattr(state, "is_value", False)
        or not isinstance(getattr(state, "value", None), str)
    ):
        return None
    text = state.value.strip()
    lowered = text.casefold()
    for marker in (" as oxidant/carrier gas", " as carrier gas"):
        boundary = lowered.find(marker)
        if boundary >= 0:
            carrier = text[:boundary].strip()
            text = carrier
            break
    carrier = text.strip()
    return {
        "air": "air",
        "oxygen": "O2",
        "carbon dioxide": "CO2",
        "argon": "Ar",
        "nitrogen": "N2",
    }.get(carrier.casefold(), carrier) or None


def _mass_loss_vacuum_printed(experiment: object, observation: object | None) -> bool:
    """Whether the printed record is a vacuum study.

    The method owner calls this before a defaulted Langmuir regime can be
    mistaken for a printed vacuum method. A partial test double is not a
    vacuum record.
    """

    from simulator.battery.records import Experiment
    from simulator.battery.waypoints import _is_vacuum_study

    if not isinstance(experiment, Experiment):
        return False
    return _is_vacuum_study(experiment, None, observation)


def _species_far_field_background_Pa(
    species_backpressure_Pa: float | None,
    total_pressure_Pa: float | None,
    *,
    zero_background: bool,
) -> float:
    """Species ceiling subtracted in the Hertz-Knudsen far field.

    Premise: the flux is J_i = alpha_i * (P_i,eq - P_i,far) /
    sqrt(2*pi*M_i*R*T). P_i,far is that species' partial pressure. The
    carrier total pressure is a separate gas-film input and is not P_i,far.
    Relation: an open sink uses P_i,far = 0. A vacuum congruent preset
    leaves the species back-pressure unset and may use P_total only when
    P_total is at or below the vacuum ceiling, 1 Pa.
    Units: Pa - Pa = Pa. Using 101325 Pa as P_i,far exceeds oxide vapour
    pressures and zeroes the flux; 0 Pa does not.
    Limit: P_total <= 1 Pa is returned unchanged when the species
    back-pressure was left unset, so a vacuum Langmuir source is unchanged.
    """

    if zero_background:
        return 0.0
    if species_backpressure_Pa is not None:
        return float(species_backpressure_Pa)
    from simulator.battery.waypoints import _VACUUM_PRESSURE_THRESHOLD_PA

    if (
        total_pressure_Pa is not None
        and total_pressure_Pa <= float(_VACUUM_PRESSURE_THRESHOLD_PA)
    ):
        return float(total_pressure_Pa)
    return 0.0


def _mass_loss_method_for_prediction(
    experiment: object,
    *,
    observation: object | None = None,
    temperature_K: float | None = None,
    capability_gate_only: bool = False,
) -> _MassLossMethodDecision | None:
    """Own mass-loss method-to-regime mapping and its stated defaults."""
    from simulator.battery.enums import MethodToken

    method_state = getattr(experiment, "method", None)
    state_like = hasattr(method_state, "is_value")
    method = (
        getattr(method_state, "value", None)
        if state_like and getattr(method_state, "is_value", False)
        else None if state_like else method_state
    )
    method_value = None if method is None else str(getattr(method, "value", method))
    if capability_gate_only and method_value is not None:
        return None
    pressure_environment = getattr(experiment, "pressure_environment", None)
    sweep_located = getattr(pressure_environment, "sweep_gas", None)
    sweep_state = getattr(sweep_located, "state", sweep_located)
    sweep_gas = (
        getattr(sweep_state, "value", None)
        if getattr(sweep_state, "is_value", False)
        else sweep_state
    )
    sweep_components = tuple(getattr(sweep_gas, "components", None) or ())
    gas_text = getattr(sweep_gas, "species", None)
    if gas_text is None:
        component_species = {
            str(getattr(component, "species", "")) for component in sweep_components
        }
        if len(component_species) == 1:
            gas_text = component_species.pop()
    row_gas = _mass_loss_row_carrier_gas(observation)
    row_gas_used = gas_text is None and row_gas is not None
    if row_gas_used:
        gas_text = row_gas
    assumption = None
    hydrogen_ambient = False
    if method is None:
        hydrogen_ambient = str(gas_text or "").strip().casefold() in {
            "h2", "hydrogen",
        } or any(
            getattr(component, "species", None) == "H2"
            for component in sweep_components
        )
        if capability_gate_only:
            return None
        method_value = MethodToken.LANGMUIR_FREE_EVAPORATION.value
        assumption = (
            "mass_loss_method_assumption: experiment.method is absent; "
            "default=langmuir_free_evaporation; kinetic upper bound: "
            "Hertz-Knudsen free evaporation with alpha=1, no Clausing factor, "
            "and no gas film"
        )
        if hydrogen_ambient:
            assumption += (
                "; ambient=H2; default=0 Pa volatile back-pressure for open "
                "sweep; basis=unreacted carrier-gas sink"
            )
    elif method_value == MethodToken.KNUDSEN_EFFUSION.value:
        raise ResidueInventoryRefusal(
            "residue_method_unsupported",
            "method=knudsen_effusion; separate effusion-regime ruling",
        )
    regimes = {
        MethodToken.LANGMUIR_FREE_EVAPORATION.value: "legacy_free_molecular",
        MethodToken.TGA.value: "gas_film",
        MethodToken.SOLAR_FURNACE_PYROLYSIS.value: "gas_film",
        MethodToken.VACUUM_CHAMBER_PYROLYSIS.value: "free_molecular",
    }
    regime = regimes.get(method_value)
    if regime is None:
        original_method = method_value
        method_value = MethodToken.LANGMUIR_FREE_EVAPORATION.value
        regime = "legacy_free_molecular"
        assumption = (
            "mass_loss_method_assumption: "
            f"experiment.method={original_method!r} has no residue adapter; "
            "default=langmuir_free_evaporation; kinetic upper bound: "
            "Hertz-Knudsen free evaporation with alpha=1, no Clausing factor, "
            "and no gas film"
        )

    located_total_pressure = (
        None
        if pressure_environment is None
        else getattr(pressure_environment, "total_pressure_Pa", None)
    )
    total_pressure_Pa = _located_point(located_total_pressure)
    pressure_value = getattr(
        getattr(located_total_pressure, "state", None),
        "value",
        None,
    )
    pressure_is_bound = (
        getattr(getattr(pressure_value, "kind", None), "value", None) == "bound"
        and getattr(pressure_value, "bound_operator", None) in {"<", "<="}
    )
    if pressure_is_bound:
        total_pressure_Pa = float(pressure_value.bound_value)

    # Premise: a defaulted Langmuir method is not a printed vacuum. Oxygen
    # potential is the printed fO2, or DP-010 ambient air
    # (pO2 = 0.21 * P_total) when fO2 is absent and vacuum is not printed.
    # Relation: that fO2 is the block below; P_far stays 0 Pa rather than
    # P_total. Units: 0.21 * 101325 Pa = 21278.25 Pa = 0.2127825 bar,
    # log10(pO2/bar) = log10(0.2127825). Limit: an explicit Langmuir method,
    # or any row whose printed record is vacuum, returns here and keeps the
    # congruent preset.
    if regime == "legacy_free_molecular" and (
        assumption is None or _mass_loss_vacuum_printed(experiment, observation)
    ):
        return _MassLossMethodDecision(
            method=method_value,
            regime=regime,
            assumption=assumption,
            total_pressure_Pa=total_pressure_Pa,
            pressure_is_bound=pressure_is_bound,
            species_backpressure_Pa=0.0 if hydrogen_ambient else None,
            flags=(
                "mass_loss_far_field_species_backpressure_zero_open_sweep: "
                "ambient=H2; default=0 Pa; basis=unreacted carrier-gas sink",
            ) if hydrogen_ambient else (),
        )
    if regime == "free_molecular":
        return _MassLossMethodDecision(
            method=method_value,
            regime=regime,
            assumption=(
                "mass_loss_method_assumption: "
                "method_bridge_vacuum_chamber_as_langmuir; "
                "basis=vacuum_chamber_pyrolysis; free-molecular limit"
            ),
            total_pressure_Pa=total_pressure_Pa,
            pressure_is_bound=pressure_is_bound,
            species_backpressure_Pa=0.0,
            carrier_pressure_Pa=0.0,
            flags=(
                "mass_loss_far_field_species_backpressure_zero_open_purge: "
                "default=0 Pa; basis=open vacuum sink",
            ),
        )

    source_pressure = total_pressure_Pa
    pressure_assumption = None
    if source_pressure is None:
        source_pressure = float(ATM_PA_DECIMAL)
        pressure_assumption = (
            "mass_loss_total_pressure_assumption: source total pressure is "
            f"unstated; default={ATM_PA_DECIMAL} Pa (1 atm); basis=printed purge gas "
            "or DP-010 ambient-air condition"
        )

    air_transport = (
        gas_text is None
        or str(gas_text).strip().casefold()
        in {"air", "ambient air", "atmospheric air"}
    )
    unsupported_carrier_flag = None
    if air_transport:
        carrier_gas = "N2"
    else:
        try:
            from simulator.condensation import _canonical_carrier_gas_key

            carrier_gas = _canonical_carrier_gas_key(gas_text)
        except (TypeError, ValueError):
            carrier_gas = "N2"
            unsupported_carrier_flag = (
                "mass_loss_carrier_unsupported_default: "
                f"printed={gas_text!r}; default=N2; reason=printed carrier gas "
                "is not supported by the transport provider; "
                "basis=existing Chapman-Enskog carrier data"
            )

    flags = [
        "mass_loss_far_field_species_backpressure_zero_open_purge: "
        "default=0 Pa; basis=flowing open-carrier sink",
    ]
    if unsupported_carrier_flag is not None:
        flags.append(unsupported_carrier_flag)
    if row_gas_used:
        flags.append(
            "mass_loss_carrier_from_located_row_atmosphere: "
            f"carrier={row_gas}; basis=observation.point_conditions.atmosphere"
        )
    if gas_text is None:
        flags.append(
            "mass_loss_carrier_unprinted_default_air: default=air; "
            "basis=DP-010 ambient air"
        )
    if air_transport:
        # Chapman-Enskog D_AB is proportional to
        # sqrt(1/M_v + 1/M_c)/(sigma_AB^2*Omega_D*P). Dry-air mean M=28.97
        # g/mol and N2 M=28.014 g/mol differ by 3.4%; the square-root reduced-
        # mass term changes D by at most 1.7% in the heavy-vapor limit. O2 is
        # 21% of air and has a collision size close to N2, so the mixture
        # surrogate is a few-percent transport approximation, not a new gas.
        flags.append(
            "mass_loss_carrier_air_as_n2_transport: carrier=N2; "
            "basis=DP-010 ambient air; few-percent Chapman-Enskog mixture "
            "approximation"
        )

    buffered_fO2_log = None
    point_conditions = getattr(observation, "point_conditions", None)
    if isinstance(point_conditions, Mapping):
        fO2_log = _located_point(point_conditions.get("fO2_log"))
        if fO2_log is not None:
            buffered_fO2_log = fO2_log
        else:
            fO2_Pa = _located_row_condition_point(
                observation,
                (("fO2_Pa", 1.0), ("oxygen_partial_pressure_Pa", 1.0)),
            )
            if fO2_Pa is not None and fO2_Pa > 0.0:
                buffered_fO2_log = math.log10(fO2_Pa / PA_PER_BAR)
    if buffered_fO2_log is None:
        explicit_fO2_Pa = _located_point(
            getattr(getattr(observation, "identity", None), "fO2_Pa", None)
        )
        control = getattr(experiment, "fO2_control", None)
        if explicit_fO2_Pa is None and control is not None:
            explicit_fO2_Pa = _located_point(
                getattr(control, "oxygen_partial_pressure_Pa", None)
            )
        if explicit_fO2_Pa is not None and explicit_fO2_Pa > 0.0:
            buffered_fO2_log = math.log10(explicit_fO2_Pa / PA_PER_BAR)
    from simulator.environment import cover_gas_partial_pressures

    if air_transport and source_pressure > 0.0 and buffered_fO2_log is None:
        pO2_Pa = cover_gas_partial_pressures("air", source_pressure)["O2"]
        buffered_fO2_log = math.log10(pO2_Pa / PA_PER_BAR)
        flags.append(
            "mass_loss_ambient_air_redox_default: pO2=0.21*P_total; "
            f"pO2_Pa={pO2_Pa:.17g}; basis=DP-010"
        )
    if (
        carrier_gas == "O2"
        and source_pressure > 0.0
        and buffered_fO2_log is None
    ):
        pO2_Pa = cover_gas_partial_pressures("O2", source_pressure)["O2"]
        buffered_fO2_log = math.log10(pO2_Pa / PA_PER_BAR)
        flags.append(
            "mass_loss_oxygen_carrier_redox_default: pO2=P_total; "
            f"pO2_Pa={pO2_Pa:.17g}; basis=printed open oxygen carrier"
        )
    if carrier_gas == "CO2" and buffered_fO2_log is None:
        if temperature_K is None or not math.isfinite(temperature_K) or temperature_K <= 0.0:
            raise ResidueInventoryRefusal(
                "temperature_not_stated", "CO2 carrier dissociation temperature"
            )
        try:
            from simulator.chemistry.offgas_fo2 import (
                OffgasFO2Unavailable,
                co2_dissociation_partials_bar,
            )

            dissociation = co2_dissociation_partials_bar(
                float(temperature_K), source_pressure / PA_PER_BAR, 0.0
            )
        except OffgasFO2Unavailable as exc:
            flags.append(
                "mass_loss_co2_carrier_redox_unbuffered_open_sink: "
                f"reason={exc}; basis=existing CO2 dissociation owner unavailable"
            )
        else:
            pO2_bar = float(dissociation["p_O2_bar"])
            if math.isfinite(pO2_bar) and pO2_bar > 0.0:
                buffered_fO2_log = math.log10(pO2_bar)
                flags.append(
                    "mass_loss_co2_carrier_redox_default: "
                    "basis=simulator.chemistry.offgas_fo2."
                    "co2_dissociation_partials_bar; "
                    f"T_K={temperature_K:.17g}; "
                    f"pCO2_bar={source_pressure / PA_PER_BAR:.17g}; "
                    f"pO2_bar={pO2_bar:.17g}; "
                    f"notices={json.dumps(dissociation.get('notices', []), sort_keys=True)}"
                )
            else:
                flags.append(
                    "mass_loss_co2_carrier_redox_unbuffered_open_sink: "
                    f"pO2_bar={pO2_bar}; basis=CO2 dissociation result unavailable"
                )

    if regime == "legacy_free_molecular":
        # The printed method had no vacuum adapter. Keep the flagged Langmuir
        # kinetic default (no gas film) but do not skip the fO2 block above
        # and do not put P_total on the species ceiling.
        if buffered_fO2_log is None and source_pressure > 0.0:
            pO2_Pa = cover_gas_partial_pressures("air", source_pressure)["O2"]
            buffered_fO2_log = math.log10(pO2_Pa / PA_PER_BAR)
            flags.append(
                "mass_loss_ambient_air_redox_default: pO2=0.21*P_total; "
                f"pO2_Pa={pO2_Pa:.17g}; basis=DP-010"
            )
        if hydrogen_ambient:
            flags.append(
                "mass_loss_far_field_species_backpressure_zero_open_sweep: "
                "ambient=H2; default=0 Pa; basis=unreacted carrier-gas sink"
            )
        # carrier_pressure_Pa stays unset, so no gas film is integrated.
        # The open-purge and air-as-N2 flags describe that film. The DP-010
        # redox flag and the 101325 Pa pressure assumption are the defaults
        # that were applied. Limit: a TGA or solar-furnace gas film below
        # still publishes the carrier flags, because that return sets
        # carrier_pressure_Pa.
        carrier_flag_prefixes = (
            "mass_loss_far_field_species_backpressure_zero_open_purge:",
            "mass_loss_carrier_unprinted_default_air:",
            "mass_loss_carrier_air_as_n2_transport:",
        )
        return _MassLossMethodDecision(
            method=method_value,
            regime="legacy_free_molecular",
            assumption=assumption,
            total_pressure_Pa=source_pressure,
            pressure_is_bound=pressure_is_bound,
            species_backpressure_Pa=0.0,
            buffered_fO2_log=buffered_fO2_log,
            pressure_assumption=pressure_assumption,
            flags=tuple(
                flag for flag in flags
                if not flag.startswith(carrier_flag_prefixes)
            ),
        )

    bridge_flag = (
        "method_bridge_tga_gas_film"
        if method_value == MethodToken.TGA.value
        else "method_bridge_solar_furnace"
    )
    assumption = (
        "mass_loss_method_assumption: "
        f"{bridge_flag}; source_method={method_value}; "
        "open-surface gas-film bridge through the existing Langmuir integrator"
    )
    return _MassLossMethodDecision(
        method=method_value,
        regime="gas_film",
        assumption=assumption,
        total_pressure_Pa=source_pressure,
        pressure_is_bound=pressure_is_bound,
        species_backpressure_Pa=0.0,
        carrier_pressure_Pa=source_pressure,
        carrier_gas=carrier_gas,
        buffered_fO2_log=buffered_fO2_log,
        pressure_assumption=pressure_assumption,
        flags=tuple(flags),
    )


def _mass_loss_total_pressure_from_score(observation: object | None):
    """Use the scorer's pressure owner, including its assumption notice."""
    identity = getattr(observation, "identity", None)
    if identity is None:
        raise ResidueInventoryRefusal("total_pressure_not_stated")

    from simulator.battery.enums import Quantity
    from simulator.battery.score import total_pressure_bar_for_score

    pressure_bar, notice, invalid = total_pressure_bar_for_score(
        identity, Quantity.MASS_LOSS_FRACTION
    )
    if invalid is not None:
        raise ResidueInventoryRefusal(invalid)
    flag = (
        None
        if notice is None
        else f"mass_loss_total_pressure_assumption: {notice.reason}"
    )
    return pressure_bar * PA_PER_BAR, notice, flag


def _mass_loss_duration_provenance(
    experiment: object, observation: object | None,
) -> tuple[float | None, str, dict[str, Any]]:
    duration_s, duration_source = _duration_seconds_with_source(
        experiment, observation
    )
    if duration_source.startswith("experiment."):
        schedule = getattr(experiment, "thermal_schedule", None)
        located_duration = (
            None if schedule is None else getattr(schedule, "total_duration_s", None)
        )
    else:
        point_conditions = getattr(observation, "point_conditions", None)
        duration_field = next(
            (
                field for field in ("duration_s", "duration_h")
                if duration_source.startswith(f"point_conditions.{field}")
            ),
            None,
        )
        located_duration = (
            point_conditions.get(duration_field)
            if isinstance(point_conditions, Mapping) and duration_field is not None
            else None
        )
    locator = getattr(located_duration, "locator", None)
    duration_locator = None
    if locator is not None:
        duration_locator = {
            name: value
            for name in ("page", "published_page", "pdf_page_index", "table", "note")
            if (value := getattr(locator, name, None)) is not None
        }
    provenance = {
        "duration_s": duration_s,
        "duration_source": duration_source,
        "duration_locator": duration_locator,
    }
    duration_field = duration_source.split(" (", 1)[0]
    if duration_field in _FLAGGED_DURATION_FIELDS:
        provenance["input_field"] = duration_field
    markova_schedule = _markova_mass_loss_schedule_for_experiment(experiment)
    if markova_schedule is not None:
        provenance["schedule_assumption"] = markova_schedule[1]
    return duration_s, duration_source, provenance


def _ozawa_forsterite_pressures(
    temperature_K: float, flags: set[str],
) -> tuple[tuple[ResidueChannel, ...], Callable[[Mapping[str, float], float], Mapping[str, float]], bool]:
    """Return the JANAF solid channel bundle and its oxygen-coordinate law."""
    from simulator.chemistry.langmuir_knudsen import grounded_alpha
    from simulator.melt_backend.pure_phase_janaf_score import bands_for_table_id
    from simulator.reference_data.janaf import (
        _fusion_missing_gibbs_temperatures,
        _fusion_table_points,
        _interpolate_formation_gibbs,
    )

    band = next(
        band for band in bands_for_table_id("Mg-028").bands
        if band.polymorph == "forsterite"
    )
    t = Decimal(str(temperature_K))
    extrapolated = (
        (band.t_min_K is not None and temperature_K < band.t_min_K)
        or (band.t_max_K is not None and temperature_K >= band.t_max_K)
    )
    reaction = (("Mg-005", 2.0), ("O-012", 1.0), ("Mg-028", -1.0))
    dg = 0.0
    for table, coefficient in reaction:
        points, _digest = _fusion_table_points(table)
        outside = not points[0][0] <= t <= points[-1][0]
        extrapolated |= outside
        if outside:
            flags.add(f"mass_loss_JANAF_extrapolated:{table}:{points[0][0]}–{points[-1][0]} K")
        dg += 1000.0 * coefficient * float(_interpolate_formation_gibbs(
            points, t, _fusion_missing_gibbs_temperatures(table), extrapolate=outside
        ))
    if extrapolated:
        flags.add(f"mass_loss_JANAF_extrapolated:Mg-028 forsterite {band.t_min_K}–{band.t_max_K} K")

    channels = []
    for species, parent in (("Mg", "MgO"), ("SiO", "SiO2")):
        try:
            alpha, _ = grounded_alpha(species, temperature_K)
        except KeyError:
            alpha = 0.0
        if not 0.0 < alpha <= 1.0:
            channel, _ = _assumed_unity_alpha_channel(
                species, parent, "assumed evaporation alpha=1.0; not measured"
            )
            flags.add(f"mass_loss_alpha_assumed_unity:{species}")
        else:
            channel = ResidueChannel(species, species, parent, alpha, "runtime vapour catalog")
            flags.add(f"mass_loss_alpha_phase_assumption:{species}: catalog alpha; crystal applicability unverified")
        channels.append(channel)
    channels.append(ResidueChannel("O2", "O2", None, 1.0, "declared unity oxygen escape"))

    # For a=1, Mg2SiO4(cr) ⇌ 2 Mg(g) + SiO(g) + 3/2 O2(g).
    # O2 is the JANAF elemental standard, hence ΔfG°=0. The HKL condition
    # J_Mg=2 J_SiO gives q=p_Mg/p_SiO=2 sqrt(M_Mg/M_SiO) α_SiO/α_Mg.
    # Then K=exp(-ΔG°/RT)=q² x_SiO³ x_O2^(3/2), so x_SiO=C/sqrt(x_O2).
    # Here x=p/(1 bar). Convert back to Pa for the existing oxygen root,
    # which imposes J_O2=1.5 J_SiO by shared oxygen balance.
    q = 2 * math.sqrt(_formula_terms("Mg")[1] / _formula_terms("SiO")[1])
    q *= channels[1].alpha / channels[0].alpha
    prefactor = math.exp((-dg / (GAS_CONSTANT * temperature_K) - 2 * math.log(q)) / 3)

    def pressures(_inventory, log_pO2_bar):
        oxygen_bar = 10.0**log_pO2_bar
        silicon_Pa = PA_PER_BAR * prefactor / math.sqrt(oxygen_bar)
        return {"Mg": q * silicon_Pa, "SiO": silicon_Pa, "O2": oxygen_bar * PA_PER_BAR}

    return tuple(channels), pressures, extrapolated


def _predict_ozawa_forsterite(
    experiment: object,
    observation: object,
    source: Mapping[str, Any],
    temperature_K: float | None,
) -> ResidueMassLossPrediction:
    """Use the solid forsterite pressure law for the independent Ozawa runs."""
    if temperature_K is None or not math.isfinite(temperature_K) or temperature_K <= 0:
        raise ResidueInventoryRefusal("temperature_not_stated", "identity.temperature_K")
    duration, duration_source, _ = _mass_loss_duration_provenance(experiment, observation)
    if duration is None or duration <= 0:
        raise ResidueInventoryRefusal("duration_not_stated")
    geometry = getattr(getattr(experiment, "apparatus", None), "geometry", None)
    area = _located_point(getattr(geometry, "exposed_area_m2", None))
    observation_id = str(getattr(observation, "observation_id", ""))
    # The extract records the mass as a supporting measurement on the same
    # run. Its final weight and measured loss must never enter this model.
    support = next((
        row["values"].get("supporting_measurements", {})
        for block in (source.get("species") or {}).values()
        for row in block.get("observations") or ()
        if f"{_OZAWA_FORSTERITE}::{row.get('observation_id')}" == observation_id
    ), {})
    mass = _located_point(getattr(getattr(experiment, "sample", None), "mass_kg", None))
    if mass is None and support.get("initial_weight_g") is not None:
        mass = float(support["initial_weight_g"]) * 1.0e-3
    flags = {
        "mass_loss_charge_assumption: pure Mg2SiO4; crystal identified as forsterite",
        "mass_loss_area_self_similarity: scale initial cuboid area with remaining mass^(2/3)",
        "mass_loss_schedule_assumption: Table 1 hold plus folio 83 controlled heating; "
        "20–30 °C/min range represented by 25 °C/min; several hours at 500 °C represented "
        "by 3 h; quench cooling profile unprinted and omitted",
        "mass_loss_orientation_not_modelled: no crystallographic alpha or surface-melt correction",
        "mass_loss_oxygen_escape_assumption: O2 coproduct with unity escape coefficient",
    }
    if mass is None or mass <= 0.0:
        mass = 0.056e-3
        flags.add("mass_loss_mass_assumption: Table 1 charge missing; 828A proxy 56 mg")
    if area is None or area <= 0.0:
        area = 52.438536e-6
        flags.add("mass_loss_area_assumption: Table 1 area missing; 828A proxy 52.438536 mm²")
    pressure, _, pressure_flag = _mass_loss_total_pressure_from_score(observation)
    if pressure_flag:
        flags.add(pressure_flag)
    flags.add(
        f"mass_loss_vacuum_assumption: chamber total={pressure} Pa; "
        "individual bulk partials unprinted; free-molecular zero product back-pressure"
    )

    # Integrate A·J (m² × mol m⁻² s⁻¹) over the printed hold. At fixed
    # T and area the ideal depletion is linear. The owner's finite debit
    # n(1-exp(-z)) with z=A·J·dt/n differs from the linear draw by at most
    # n z²/2 per step. For Ozawa 828A, 0.020 g / (52.44 mm² × 10 h)
    # is about 1e-5 kg m⁻² s⁻¹, the observed average area-normalized loss.
    charge = mass / _formula_terms("Mg2SiO4")[1]
    initial = {"MgO": 2 * charge, "SiO2": charge}
    preheat_K = 500.0 + CELSIUS_TO_KELVIN_OFFSET
    segments = (
        (preheat_K, 3 * _SECONDS_PER_HOUR),
        *_ramp_segments(
            preheat_K, temperature_K, 25.0 / float(_SECONDS_PER_MINUTE)
        ),
        (temperature_K, duration),
    )
    inventory = initial
    elapsed = 0.0
    loss = 0.0
    extrapolated = False
    trajectory = []
    for at_K, seconds in segments:
        channels, pressures, outside = _ozawa_forsterite_pressures(at_K, flags)
        extrapolated |= outside
        integrated = _hashimoto_integrate_geometry(
            inventory, channels, pressures, temperature_K=at_K,
            duration_s=seconds,
            steps=min(
                _HASHIMOTO_N_CAP,
                math.ceil(seconds / float(_SECONDS_PER_MINUTE)),
            ),
            geometry_policy_id="sphere_shrinking", initial_area_m2=area,
            initial_sample_mass_kg=mass,
        )
        if integrated.refusal:
            raise integrated.refusal
        inventory = integrated.inventory_mol
        elapsed += seconds
        loss = math.fsum(
            (amount - inventory[oxide]) * _formula_terms(oxide)[1]
            for oxide, amount in initial.items()
        ) / mass
        trajectory.append({
            "elapsed_s": elapsed, "temperature_K": at_K,
            "mass_loss_fraction": loss,
            "residue_yield_fraction": 1.0 - loss,
            "residue_wt_pct": {"Mg2SiO4": 100.0} if loss < 1 else {},
        })
    return ResidueMassLossPrediction(loss, tuple(sorted(flags)), {
        "duration_s": str(duration), "duration_source": duration_source,
        "thermochemistry_authority": "extrapolated" if extrapolated else "certified",
        "alpha_sources": json.dumps(["JANAF Mg-028, Mg-005, O-012; standard O2"]),
        "alpha_by_channel": json.dumps({channel.species: channel.alpha for channel in channels}),
        "trajectory": json.dumps(trajectory),
    })


def predict_mass_loss_fraction(
    engine: str,
    experiment: object,
    *,
    temperature_K: float | None,
    source_document: Mapping[str, Any] | None = None,
    observation: object | None = None,
    project_composition: bool = False,
) -> ResidueMassLossPrediction:
    """Predict one bulk mass-loss point through the existing residue integrator."""
    if engine not in {"openimcc", "internal-analytical"}:
        raise ResidueInventoryRefusal(
            "engine_capability_unsupported",
            f"engine={engine}; capability=free_evaporation_residue_integrator",
        )

    if getattr(observation, "source_id", None) == _OZAWA_FORSTERITE:
        return _predict_ozawa_forsterite(
            experiment, observation, source_document or {}, temperature_K
        )

    # A no-method H2 sweep has no engine capability, regardless of row inputs.
    try:
        _mass_loss_method_for_prediction(
            experiment, observation=observation, capability_gate_only=True
        )
    except ResidueInventoryRefusal as exc:
        _duration_s, _duration_source, duration_provenance = (
            _mass_loss_duration_provenance(experiment, observation)
        )
        exc.provenance = duration_provenance
        raise

    sample = getattr(experiment, "sample", None)
    wt_pct = _initial_oxide_wt_percent(sample, observation)
    if temperature_K is None or not math.isfinite(float(temperature_K)):
        raise ResidueInventoryRefusal("temperature_not_stated", "identity.temperature_K")
    duration_s, duration_source, duration_provenance = (
        _mass_loss_duration_provenance(experiment, observation)
    )
    composition_field = getattr(wt_pct, "field", None)
    if (
        isinstance(composition_field, str)
        and composition_field
        and composition_field != "sample.initial_composition"
    ):
        duration_provenance["composition_field"] = composition_field
    richter_ramp = (
        getattr(observation, "source_id", None) == RICHTER_CAI_SOURCE_ID
        and bool(getattr(getattr(experiment, "thermal_schedule", None), "ramps", None))
    )
    if duration_s is None or duration_s < 0.0 or (duration_s == 0.0 and not richter_ramp):
        # Name the field the duration owner read. A printed zero on the row
        # is not experiment.thermal_schedule.total_duration_s. A Richter ramp
        # with a zero hold is a real clock, so it is not this refusal.
        refusal = ResidueInventoryRefusal(
            "duration_not_stated", duration_source
        )
        refusal.provenance = duration_provenance
        raise refusal
    try:
        return _predict_mass_loss_fraction_after_duration(
            engine,
            experiment,
            temperature_K=temperature_K,
            source_document=source_document,
            observation=observation,
            sample=sample,
            wt_pct=wt_pct,
            duration_s=duration_s,
            duration_source=duration_source,
            provenance=duration_provenance,
            project_composition=project_composition,
        )
    except (ResidueInventoryRefusal, ResidueEngineNonconvergence) as exc:
        try:
            method_decision = _mass_loss_method_for_prediction(
                experiment,
                observation=observation,
                temperature_K=temperature_K,
            )
            method_assumption = (
                None if method_decision is None else method_decision.assumption
            )
        except ResidueInventoryRefusal:
            method_assumption = None
        if method_assumption is not None:
            duration_provenance["method_assumption"] = method_assumption
        exc.provenance = {
            **getattr(exc, "provenance", {}),
            **duration_provenance,
        }
        raise


def _predict_mass_loss_fraction_after_duration(
    engine: str,
    experiment: object,
    *,
    temperature_K: float | None,
    source_document: Mapping[str, Any] | None,
    observation: object | None,
    sample: object,
    wt_pct: Mapping[str, float],
    duration_s: float,
    duration_source: str,
    provenance: dict[str, Any],
    project_composition: bool = False,
) -> ResidueMassLossPrediction:
    """Run the mass-loss path after the duration owner has admitted its clock."""
    use_bounds = getattr(observation, "source_id", None) == RICHTER_CAI_SOURCE_ID
    flags: set[str] = set()
    sample_mass_kg = _located_point(getattr(sample, "mass_kg", None))

    if sample_mass_kg is None or sample_mass_kg <= 0.0:
        # Zhang's table prints mg (1 mg = 10^-3 g × 10^-3 kg/g = 10^-6 kg).
        # Tachibana's W0 is printed in g (1 g = 10^-3 kg).
        sample_mass_kg = _located_row_condition_point(observation, (
            ("sample_mass_kg", 1.0),
            ("sample_mass_g", 1.0e-3),
            ("sample_mass_mg", 1.0e-6),
        ))
    if sample_mass_kg is None or sample_mass_kg <= 0.0:
        identity_mass = _identity_sample_mass_kg(observation)
        if identity_mass is not None:
            sample_mass_kg = identity_mass
            provenance["mass_field"] = "identity.sample_mass_kg"
    if sample_mass_kg is None or sample_mass_kg <= 0.0:
        printed_mass = _printed_initial_mass_kg(observation)
        if printed_mass is not None:
            sample_mass_kg = printed_mass
            provenance["mass_field"] = "initial_mass_mg_as_printed"
    if sample_mass_kg is None or sample_mass_kg <= 0.0:
        if not use_bounds:
            raise ResidueInventoryRefusal("sample_mass_not_stated", "sample.mass_kg point")
        sample_mass_kg = 25.4e-6
        flags.add(
            "mass_loss_mass_assumption: Table 1 initial mass absent; R3-12 proxy 25.4 mg"
        )
    area_default = None
    if use_bounds or project_composition:
        # Richter predicts forward from A0: the measured endpoint is the loss
        # being predicted and must not set the integration geometry. A residue
        # assay is not a mass-loss fraction, so the endpoint helper cannot
        # read its point. Both paths locate A0; only a missing Richter area
        # takes the R3-12 proxy. A located sample area wins over that proxy.
        apparatus = getattr(experiment, "apparatus", None)
        geometry = None if apparatus is None else getattr(apparatus, "geometry", None)
        area_m2 = _located_point(
            None if geometry is None else getattr(geometry, "exposed_area_m2", None)
        )
        if area_m2 is None or area_m2 <= 0.0:
            area_m2 = _located_row_condition_point(
                observation, _MASS_LOSS_EXPOSED_AREA_FIELDS
            )
        if area_m2 is None or area_m2 <= 0.0:
            sample_area = getattr(sample, "surface_area_m2", None)
            if (
                sample_area is not None
                and getattr(sample_area, "locator", None) is not None
            ):
                area_m2 = _located_point(sample_area)
        if area_m2 is None or area_m2 <= 0.0:
            if not use_bounds:
                raise ResidueInventoryRefusal(
                    "sample_geometry_not_stated",
                    "apparatus.geometry.exposed_area_m2 point",
                )
            area_m2 = 22.4e-6
            flags.add(
                "mass_loss_area_assumption: Table 1 initial area absent; "
                "R3-12 proxy 22.4 mm²"
            )
        if use_bounds:
            final_area_m2 = area_uncertainty = None
        else:
            final_area_m2 = area_m2
            area_uncertainty = None
    else:
        area_inputs = _mass_loss_area_inputs(
            experiment,
            observation,
            source_document or {},
            sample_mass_kg=sample_mass_kg,
        )
        area_m2, final_area_m2, area_uncertainty, area_default = area_inputs
        if area_default is not None:
            provenance["area_default"] = dict(area_default)
            provenance["area_assumption"] = (
                "mass_loss_area_default: "
                + json.dumps(dict(area_default), sort_keys=True)
            )
    method_decision = _mass_loss_method_for_prediction(
        experiment,
        observation=observation,
        temperature_K=temperature_K,
    )
    assert method_decision is not None
    method_assumption = method_decision.assumption
    total_pressure_Pa = method_decision.total_pressure_Pa
    pressure_is_bound = method_decision.pressure_is_bound
    pressure_assumption_flag = method_decision.pressure_assumption
    if pressure_assumption_flag is not None:
        provenance["pressure_assumption"] = pressure_assumption_flag
    if total_pressure_Pa is None:
        # Only the vacuum congruent preset leaves pressure unset. Its scorer
        # default is 1e-6 bar, and the notice names that default. A non-vacuum
        # decision sets 101325 Pa in the method owner and must not take this
        # vacuum default.
        if method_decision.regime not in {"legacy_free_molecular", "free_molecular"}:
            raise ResidueInventoryRefusal(
                "total_pressure_not_stated",
                "non-vacuum mass-loss decision left total pressure unset",
            )
        (
            total_pressure_Pa,
            _pressure_assumption_notice,
            pressure_assumption_flag,
        ) = (
            _mass_loss_total_pressure_from_score(observation)
        )
        if pressure_assumption_flag is not None:
            provenance["pressure_assumption"] = pressure_assumption_flag

    gas_film_length_m = None
    gas_film_length_assumption = None
    if (
        method_decision.regime == "gas_film"
        and method_decision.carrier_pressure_Pa is not None
        and method_decision.carrier_pressure_Pa > 0.0
    ):
        gas_film_length_m, gas_film_length_assumption = (
            _mass_loss_gas_film_length_m(
                experiment,
                observation,
                source_document or {},
                sample_mass_kg=sample_mass_kg,
                area_default=area_default,
            )
        )
        provenance["gas_film_length_assumption"] = gas_film_length_assumption

    initial_inventory_mol = _mass_loss_initial_inventory_mol(
        wt_pct, sample_mass_kg
    )
    try:
        from openimcc import load_gas_datapack
    except ImportError as exc:
        raise ResidueInventoryRefusal("openimcc_not_importable", str(exc)) from exc
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _openimcc_gas_channels_and_omission_notices,
    )

    gas_pack = load_gas_datapack()
    gas_channels, omissions = _openimcc_gas_channels_and_omission_notices(
        tuple(initial_inventory_mol), gas_pack
    )
    if omissions and not use_bounds:
        raise ResidueInventoryRefusal("residue_gas_channel_missing", str(omissions))
    if not gas_channels:
        raise ResidueInventoryRefusal("residue_gas_channels_missing")
    fits = _mass_loss_sourced_alphas(
        experiment, source_document or {}, float(temperature_K)
    )
    if total_pressure_Pa is None or not math.isfinite(total_pressure_Pa) or total_pressure_Pa < 0:
        raise ResidueInventoryRefusal("total_pressure_not_stated")
    preheat_maximum_K, preheat_duration_s, segments = _mass_loss_thermal_segments(
        experiment, float(temperature_K), duration_s
    )
    metadata: dict[str, str] = {}
    modelled_parents = {parent for _species, (parent, *_rest) in gas_channels}
    not_modelled = {
        oxide: amount * _formula_terms(oxide)[1]
        for oxide, amount in initial_inventory_mol.items()
        if amount > 0.0 and oxide not in modelled_parents
    }
    unsupported_mass = math.fsum(not_modelled.values())
    if not_modelled:
        flags.add("mass_loss_not_modelled: missing evaporation channel; retain at initial inventory "
                  "in activity inputs; second-order activity response to unknown loss not modelled")
    if method_assumption is not None:
        flags.add(method_assumption)
    flags.update(method_decision.flags)
    if gas_film_length_assumption is not None:
        flags.add(gas_film_length_assumption)
        flags.add(
            "mass_loss_gas_film_sh2_stagnant_lower_bound: Sh=2; "
            f"gas_film_length_m={gas_film_length_m:.17g}; "
            "basis=stagnant sphere; convection can only increase Sh and loss"
        )
    markova_schedule = _markova_mass_loss_schedule_for_experiment(experiment)
    if markova_schedule is not None:
        flags.add(markova_schedule[1])
    if pressure_assumption_flag is not None:
        flags.add(pressure_assumption_flag)
    flags.add(
        "mass_loss_oxygen_escape_assumption: alpha_O=1.0; alpha_O2=1.0; "
        "declared free-desorption assumption, not independently sourced coefficients; "
        "sensitivity: oxygen escape changes the shared alpha-weighted pO2 root "
        "and therefore the sourced-channel loss"
    )
    if pressure_is_bound:
        flags.add(f"mass_loss_pressure_upper_bound: evaluated at {total_pressure_Pa:.17g} Pa; "
                  "channel bulk partial ceiling; zero-pressure arms are bounds only")
    if preheat_duration_s > 0.0:
        flags.add(
            f"mass_loss_preheat_rectangle: maximum_K={preheat_maximum_K}; "
            f"duration_s={preheat_duration_s}; approximate printed duration; "
            "excluded from point loss; rectangle enters B only"
        )
    if area_uncertainty is None:
        final_area_disclosure = (
            f"; modeled_final_m2={final_area_m2}; "
            "final_area_source=shrinking_sphere_model; final_area_not_printed"
            if final_area_m2 is not None
            else ""
        )
        area_flag = (
            f"mass_loss_area_self_similarity: initial_m2={area_m2}; "
            "relative_area_uncertainty=not_stated; "
            f"area_model=mass^(2/3){final_area_disclosure}"
        )
    else:
        area_flag = (
            f"mass_loss_area_self_similarity: initial_m2={area_m2}; "
            f"final_m2={final_area_m2}; relative_area_uncertainty={area_uncertainty}"
        )
    flags.add(area_flag)
    preheat_bounds_by_channel: defaultdict[str, float] = defaultdict(float)
    assumed_alpha_loss_by_channel: defaultdict[str, float] = defaultdict(float)
    corner_records = []
    inventory_capped_channels = set()
    alpha_records: dict[tuple[str, float], dict[str, Any]] = {}
    trajectory_states = {
        "preheat": _ResidueOmissionTrajectory(),
        "point": _ResidueOmissionTrajectory(),
        "joint": _ResidueOmissionTrajectory(),
    }
    # The shared callback names residue composition for Knudsen and Hashimoto.
    # This path keeps those notices and retargets only the mass-loss quantity.
    omission_notices: list[Any] = []
    omission_notices_by_trajectory: dict[str, list[Any]] = {
        name: [] for name in trajectory_states
    }
    omission_records: dict[str, list[dict[str, Any]]] = {}
    omission_records_by_trajectory: dict[
        str, dict[str, list[dict[str, Any]]]
    ] = {name: {} for name in trajectory_states}
    engine_omitted_channels_by_parent: defaultdict[str, set[str]] = defaultdict(set)
    engine_omitted_first_by_channel: dict[str, dict[str, object]] = {}
    engine_notice_texts: set[str] = set()
    engine_notice_texts_by_trajectory: dict[str, set[str]] = {
        name: set() for name in trajectory_states
    }
    trajectory_truncation_by_trajectory: dict[str, dict[str, object]] = {}
    engine_omitted_channels_by_parent_by_trajectory: dict[
        str, defaultdict[str, set[str]]
    ] = {}
    engine_omitted_first_by_channel_by_trajectory: dict[
        str, dict[str, dict[str, object]]
    ] = {}
    trajectory_clocks = {name: [0, 0.0] for name in trajectory_states}

    def retain_omissions(
        pressure_model: object, trajectory_name: str, *, accepted_point: bool
    ) -> None:
        from simulator.battery.enums import Quantity

        truncation = _residue_trajectory_truncation_record(
            getattr(pressure_model, "_residue_omission_trajectory", None)
        )
        if truncation is not None:
            trajectory_truncation_by_trajectory[trajectory_name] = truncation

        trajectory_channels = engine_omitted_channels_by_parent_by_trajectory.setdefault(
            trajectory_name, defaultdict(set)
        )
        trajectory_first = engine_omitted_first_by_channel_by_trajectory.setdefault(
            trajectory_name, {}
        )

        for notice in (
            *_residue_below_threshold_omission_notices(pressure_model),
            *(getattr(pressure_model, "engine_omission_notices", ()) or ()),
        ):
            adapted = replace(
                notice, affected_quantities=(Quantity.MASS_LOSS_FRACTION,)
            )
            notices = omission_notices_by_trajectory[trajectory_name]
            if adapted not in notices:
                notices.append(adapted)
            if accepted_point and adapted not in omission_notices:
                omission_notices.append(adapted)
        for formula, record in (
            getattr(pressure_model, "below_threshold_omission_records", {}) or {}
        ).items():
            formula = str(formula)
            copied = dict(record)
            trajectory_bucket = omission_records_by_trajectory[
                trajectory_name
            ].setdefault(formula, [])
            if copied not in trajectory_bucket:
                trajectory_bucket.append(copied)
            if accepted_point:
                bucket = omission_records.setdefault(formula, [])
                if copied not in bucket:
                    bucket.append(copied)
        for parent, species in (
            getattr(pressure_model, "engine_omitted_channels_by_parent", {}) or {}
        ).items():
            if parent is not None:
                trajectory_channels[str(parent)].update(str(item) for item in species)
                if accepted_point:
                    engine_omitted_channels_by_parent[str(parent)].update(
                        str(item) for item in species
                    )
        for species, first in (
            getattr(pressure_model, "engine_omitted_first_by_channel", {}) or {}
        ).items():
            if isinstance(first, Mapping):
                trajectory_first.setdefault(str(species), dict(first))
                if accepted_point:
                    engine_omitted_first_by_channel.setdefault(str(species), dict(first))
        current_notice_texts = {
            str(notice)
            for notice in getattr(pressure_model, "engine_notice_texts", ()) or ()
        }
        engine_notice_texts_by_trajectory[trajectory_name].update(
            current_notice_texts
        )
        if accepted_point:
            engine_notice_texts.update(current_notice_texts)

    def omission_notice_records(trajectory_name: str) -> list[dict[str, str]]:
        return [
            {
                "kind": notice.kind.value,
                "reason": notice.reason,
                "origin": notice.origin,
            }
            for notice in omission_notices_by_trajectory[trajectory_name]
        ]

    def omission_payload() -> str | None:
        if (
            not any(omission_notices_by_trajectory.values())
            and not any(omission_records_by_trajectory.values())
            and not any(engine_omitted_channels_by_parent_by_trajectory.values())
            and not trajectory_truncation_by_trajectory
        ):
            return None
        return json.dumps(
            {
                "notices": [
                    {
                        "kind": notice.kind.value,
                        "reason": notice.reason,
                        "origin": notice.origin,
                    }
                    for notice in omission_notices
                ],
                "notices_by_trajectory": {
                    name: omission_notice_records(name)
                    for name in omission_notices_by_trajectory
                },
                "records": omission_records,
                "records_by_trajectory": omission_records_by_trajectory,
                "engine_omitted_channels_by_parent": {
                    parent: tuple(sorted(species))
                    for parent, species in engine_omitted_channels_by_parent.items()
                },
                "engine_omitted_channels_by_parent_by_trajectory": {
                    trajectory: {
                        parent: tuple(sorted(species))
                        for parent, species in by_parent.items()
                    }
                    for trajectory, by_parent in (
                        engine_omitted_channels_by_parent_by_trajectory.items()
                    )
                },
                **(
                    {
                        "engine_omitted_first_by_channel": (
                            engine_omitted_first_by_channel
                        )
                    }
                    if engine_omitted_first_by_channel
                    else {}
                ),
                **(
                    {
                        "engine_omitted_first_by_channel_by_trajectory": (
                            engine_omitted_first_by_channel_by_trajectory
                        )
                    }
                    if engine_omitted_first_by_channel_by_trajectory
                    else {}
                ),
                "engine_notice_texts": tuple(sorted(engine_notice_texts)),
                "engine_notice_texts_by_trajectory": {
                    name: tuple(sorted(texts))
                    for name, texts in engine_notice_texts_by_trajectory.items()
                },
                **(
                    {
                        "trajectory_truncation_by_trajectory": (
                            trajectory_truncation_by_trajectory
                        )
                    }
                    if trajectory_truncation_by_trajectory
                    else {}
                ),
            },
            sort_keys=True,
        )

    def attach_omissions(exc: BaseException) -> None:
        payload = omission_payload()
        if payload is None:
            return
        setattr(exc, "notices", tuple(omission_notices))
        setattr(exc, "below_threshold_omissions", payload)

    def run_segment(
        inventory: Mapping[str, float], at_K: float, seconds: float, *,
        rectangle: bool = False, zero_background: bool = False,
        capture_assumed_alpha_loss: bool = False,
    ) -> tuple[Mapping[str, float], float]:
        trajectory_name = (
            "preheat" if rectangle else "joint" if zero_background else "point"
        )
        omission_trajectory = trajectory_states[trajectory_name]
        if omission_trajectory.truncated:
            return inventory, 0.0
        at_fits = _mass_loss_sourced_alphas(experiment, source_document or {}, at_K)
        assumed_alpha_species: set[str] = set()
        for species, fit in at_fits.items():
            if fit["extrapolated"]:
                flags.add(f"alpha_extrapolated:{species}:source_domain_K={fit['T_range_K']}")
        channels = []
        for species, (parent, *_rest) in gas_channels:
            species = str(species)
            if not parent:
                # Parentless oxygen is the declared stoichiometric coproduct,
                # not an unsourced oxide-bearing evaporation channel.
                provenance = "declared unity oxygen escape; stoichiometric coproduct"
                channel = ResidueChannel(species, species, None, 1.0, provenance)
                record = {
                    "channel": species,
                    "alpha_value": 1.0,
                    "alpha_assumed": False,
                    "alpha_source": provenance,
                }
            elif species in at_fits:
                fit = at_fits[species]
                alpha = fit["alpha"]
                provenance = fit["source_observation_id"]
                channel = ResidueChannel(species, species, parent, alpha, provenance)
                record = {
                    "channel": species,
                    "alpha_value": alpha,
                    "alpha_assumed": False,
                    "alpha_source": provenance,
                    "source_observation_id": provenance,
                    "locator": fit["locator"],
                    "quote": fit["quote"],
                    "alpha_form_type": fit["alpha_form_type"],
                    "temperature_K": at_K,
                }
            else:
                # Hertz-Knudsen flux is J_i = alpha_i * (P_i,eq - P_i) /
                # sqrt(2*pi*m_i*R*T). alpha=1 is its kinetic upper bound;
                # alpha<1 scales flux proportionally in the kinetic limit. The
                # point trajectory below records this channel's alpha=1 loss so
                # its one-sided range is disclosed separately from preheat B.
                # Hashimoto's 2026-11-25 probe found strong FeO-residual
                # sensitivity, so disclose and flag this default on every row.
                channel, record = _assumed_unity_alpha_channel(
                    species,
                    parent,
                    "assumed evaporation alpha=1.0; not measured",
                    disclosure={"temperature_K": at_K},
                )
                flags.add(f"mass_loss_alpha_assumed_unity:{species}")
                assumed_alpha_species.add(species)
            channels.append(channel)
            alpha_records[(species, at_K)] = record
        pressure_model = _make_residue_pressure_model(
            engine, gas_channels, gas_pack, temperature_K=at_K,
            total_pressure_Pa=total_pressure_Pa, engine_metadata=metadata,
            engine_flags=flags, missing_channels_reason="residue_pressure_channels_missing",
            caller="Mass-loss residue prediction",
            omission_trajectory=omission_trajectory,
        )
        steps = min(
            _HASHIMOTO_N_CAP,
            max(1, math.ceil(seconds / float(_SECONDS_PER_MINUTE))),
        )
        step_offset, time_offset_s = trajectory_clocks[trajectory_name]

        def measure(incoming, active_channels, area, duration):
            segment_unsourced = tuple(
                channel.species for channel in active_channels
                if channel.parent_oxide and channel.species not in at_fits
            )
            bounds, corners = _mass_loss_corner_bounds(
                incoming, active_channels, pressure_model, unsourced=segment_unsourced,
                temperature_K=at_K, area_m2=area, duration_s=duration,
                include_sourced=rectangle,
                carrier_pressure_Pa=method_decision.carrier_pressure_Pa,
                carrier_gas=method_decision.carrier_gas or "N2",
                gas_film_length_m=gas_film_length_m,
                buffered_fO2_log=method_decision.buffered_fO2_log,
            )
            if corners.get("omitted_after_flux"):
                return
            inventory_capped_channels.update(corners["inventory_capped_channels"])
            target = preheat_bounds_by_channel
            for species, amount in bounds.items():
                target[species] += amount
            corner_records.append(corners)

        accepted_point = False
        try:
            result = _hashimoto_integrate_geometry(
                inventory, channels, pressure_model, temperature_K=at_K,
                duration_s=seconds,
                steps=steps,
                step_offset=step_offset,
                time_offset_s=time_offset_s,
                geometry_policy_id="sphere_constant" if rectangle else "sphere_shrinking",
                initial_area_m2=area_m2, initial_sample_mass_kg=sample_mass_kg,
                background_pressure_Pa=_species_far_field_background_Pa(
                    method_decision.species_backpressure_Pa,
                    total_pressure_Pa,
                    zero_background=zero_background,
                ),
                **(
                    {
                        "carrier_pressure_Pa": method_decision.carrier_pressure_Pa,
                        "carrier_gas": method_decision.carrier_gas or "N2",
                        "gas_film_length_m": gas_film_length_m,
                    }
                    if method_decision.carrier_pressure_Pa is not None
                    else {}
                ),
                **(
                    {"buffered_fO2_log": method_decision.buffered_fO2_log}
                    if method_decision.buffered_fO2_log is not None
                    else {}
                ),
                **({"on_step": measure} if rectangle else {}),
            )
            if result.refusal is not None:
                raise result.refusal
            all_omitted = _openimcc_all_channels_omitted_refusal(
                pressure_model, channels
            )
            if all_omitted is not None and not _residue_trajectory_has_flux(
                pressure_model
            ):
                raise all_omitted
            trajectory_clocks[trajectory_name][0] += steps
            trajectory_clocks[trajectory_name][1] += seconds
            terms = _channel_terms(channels)
            parent_loss = {
                term.source.species: result.evaporated_mol[term.source.species]
                * term.parent_moles_per_product * _formula_terms(term.source.parent_oxide)[1]
                for term in terms
                if term.source.parent_oxide is not None
                and term.source.species in result.evaporated_mol
            }
            if capture_assumed_alpha_loss:
                omitted_channels = set(
                    getattr(pressure_model, "engine_omitted_channels", ()) or ()
                )
                for species in assumed_alpha_species:
                    if species in parent_loss:
                        assumed_alpha_loss_by_channel[species] += parent_loss[species]
                    elif species not in omitted_channels:
                        assumed_alpha_loss_by_channel[species] += 0.0
            accepted_point = trajectory_name == "point"
            return result.inventory_mol, math.fsum(parent_loss.values())
        finally:
            # Keep attempted diagnostics per arm. Only a completed point
            # segment contributes observations to the reported trajectory.
            retain_omissions(
                pressure_model, trajectory_name, accepted_point=accepted_point
            )

    # The unknown preheat is an upper rectangle only: do not debit it as a
    # measured trajectory. All its removal, not just unsourced channels, joins B.
    try:
        preheat_unavailable = None
        if preheat_duration_s > 0.0:
            try:
                run_segment(
                    initial_inventory_mol, preheat_maximum_K, preheat_duration_s,
                    rectangle=True, zero_background=True,
                )
            except (ResidueInventoryRefusal, ResidueEngineNonconvergence) as exc:
                if not use_bounds:
                    raise
                preheat_unavailable = exc.reason
                flags.add(f"mass_loss_preheat_bound_unavailable:{exc.reason}; retention envelope spans the full remaining mass")
        inventory = initial_inventory_mol
        joint_inventory = initial_inventory_mol
        documented_loss_kg = 0.0
        joint_loss_kg = 0.0
        joint_refusal = None
        trajectory = []
        elapsed = 0.0
        for at_K, seconds in segments:
            inventory, loss = run_segment(
                inventory, at_K, seconds, capture_assumed_alpha_loss=True,
            )
            if joint_refusal is None:
                try:
                    joint_inventory, joint_loss = run_segment(
                        joint_inventory, at_K, seconds, zero_background=True,
                    )
                    joint_loss_kg += joint_loss
                except (ResidueInventoryRefusal, ResidueEngineNonconvergence) as exc:
                    joint_refusal = {"reason": exc.reason, "detail": exc.detail}
            documented_loss_kg += loss
            elapsed += seconds
            if use_bounds:
                composition = _hashimoto_project_oxide_wt_pct(inventory)
                modelled_mass = max(0.0, sample_mass_kg - documented_loss_kg - unsupported_mass)
                intervals = {}
                for oxide, amount in inventory.items():
                    if oxide not in composition:
                        continue
                    oxide_mass = amount * _formula_terms(oxide)[1]
                    if oxide in not_modelled:
                        lower = 0.0
                        upper = 100.0 * oxide_mass / max(
                            modelled_mass + oxide_mass, 1.0e-300
                        )
                    else:
                        lower = composition[oxide]
                        upper = 100.0 * oxide_mass / max(modelled_mass, 1.0e-300)
                    intervals[oxide] = _residue_interval_record(
                        composition[oxide],
                        min(lower, upper),
                        max(lower, upper),
                        unit="oxide_wt_percent",
                    )
                # Losing oxygen closure stops all parent flux. Unconfigured
                # mass already has its own allowance outside modelled_mass.
                if "point" in trajectory_truncation_by_trajectory:
                    omitted_remaining_kg = modelled_mass
                else:
                    omitted_remaining_kg = math.fsum(
                        inventory.get(parent, 0.0) * _formula_terms(parent)[1]
                        for parent in engine_omitted_channels_by_parent
                    )
                trajectory.append({
                    "omitted_remaining_kg": omitted_remaining_kg,
                    "elapsed_s": elapsed, "temperature_K": at_K,
                    "mass_loss_fraction": documented_loss_kg / sample_mass_kg,
                    "residue_yield_fraction": 1.0 - documented_loss_kg / sample_mass_kg,
                    "residue_wt_pct": composition,
                    "residue_wt_pct_intervals": intervals,
                })
        channel_parents = {str(species): parent for species, (parent, *_rest) in gas_channels if parent}
        inventory_bounds_by_parent = {}
        # A divergent preheat channel can remove at most its initial parent mass.
        # Cap the rectangle's accumulated parent sum across steps and gases;
        # this is only an envelope and does not debit the point trajectory.
        # Proportional attribution preserves the preheat bound sum without
        # claiming a physical channel-by-channel allocation.
        for parent in sorted({channel_parents[species] for species in inventory_capped_channels}):
            species = [name for name, oxide in channel_parents.items() if oxide == parent]
            total = math.fsum(preheat_bounds_by_channel.get(name, 0.0) for name in species)
            ceiling = initial_inventory_mol[parent] * _formula_terms(parent)[1]
            scale = min(1.0, ceiling / total) if total > 0.0 else 1.0
            inventory_bounds_by_parent[parent] = {
                "uncapped_bound_kg": total, "ceiling_kg": ceiling,
                "applied_bound_kg": min(total, ceiling),
            }
            for name in species:
                if name in preheat_bounds_by_channel:
                    preheat_bounds_by_channel[name] *= scale
        preheat_bound_kg = math.fsum(preheat_bounds_by_channel.values())
        point_loss_kg = documented_loss_kg
        # Every included channel contributes nonnegative mass loss and oxygen
        # release. An omitted channel's uncomputed mass and O2 share are also
        # nonnegative, so this sum is a lower bound; the absent channel itself
        # is never assigned zero.
        assumed_alpha_total_kg = math.fsum(assumed_alpha_loss_by_channel.values())
        assumed_alpha_fraction = (
            assumed_alpha_total_kg / point_loss_kg if point_loss_kg > 0.0 else None
        )
        assumed_alpha_disclosure = {
            "channels": {
                species: {
                    "contribution_kg": amount,
                    "fraction_of_point": amount / point_loss_kg if point_loss_kg > 0.0 else None,
                }
                for species, amount in sorted(assumed_alpha_loss_by_channel.items())
            },
            "total_contribution_kg": assumed_alpha_total_kg,
            "fraction_of_point": assumed_alpha_fraction,
            "one_sided_range_kg": [point_loss_kg - assumed_alpha_total_kg, point_loss_kg],
        }
        uncertainty = getattr(observation, "uncertainty", None)
        uncertainty_kg = None
        if (
            not project_composition
            and getattr(getattr(uncertainty, "kind", None), "value", "none") != "none"
        ):
            value = getattr(uncertainty, "value", None)
            basis = getattr(uncertainty, "basis", None)
            if value is None or isinstance(value, tuple):
                raise ResidueInventoryRefusal("bulk_mass_loss_uncertainty_not_numeric")
            if basis in {"absolute", "absolute_fraction_of_initial_mass"}:
                uncertainty_kg = float(value) * sample_mass_kg
            elif basis in {"relative", "fraction"}:
                uncertainty_kg = float(value) * float(observation.value.point) * sample_mass_kg
            else:
                raise ResidueInventoryRefusal("bulk_mass_loss_uncertainty_basis_not_stated")
            if not math.isfinite(uncertainty_kg) or uncertainty_kg <= 0.0:
                raise ResidueInventoryRefusal("bulk_mass_loss_uncertainty_invalid")
        evidence = {
            "preheat_bound_kg_by_channel": dict(preheat_bounds_by_channel),
            "joint_arm_loss_kg_non_gating": joint_loss_kg if joint_refusal is None else None,
            "joint_arm_refusal_non_gating": joint_refusal,
            "joint_arm_background_pressure_Pa": 0.0,
            **(
                {"joint_arm_omission_notices": omission_notice_records("joint")}
                if omission_notices_by_trajectory["joint"]
                else {}
            ),
            **(
                {"preheat_arm_omission_notices": omission_notice_records("preheat")}
                if omission_notices_by_trajectory["preheat"]
                else {}
            ),
            "corner_steps": len(corner_records),
            "corner_ordering_verified": all(c["pO2_low_bar"] <= c["pO2_high_bar"] for c in corner_records),
            "pO2_corner_ranges_bar": {
                name: [min(c[name] for c in corner_records), max(c[name] for c in corner_records)]
                for name in ("pO2_low_bar", "pO2_high_bar")
            } if corner_records else {},
            "inventory_capped_channels": sorted(inventory_capped_channels),
            "inventory_bound_kg_by_parent": inventory_bounds_by_parent,
        }
        preheat_trajectory = trajectory_states["preheat"]
        # Test the retained lower bound before substituting a full-mass
        # envelope for an unavailable diagnostic.
        if preheat_trajectory.truncated or preheat_trajectory.omitted_channels:
            from simulator.battery.enums import NoticeKind, Quantity
            from simulator.battery.records import Notice

            lower_fraction = (
                preheat_bound_kg / point_loss_kg if point_loss_kg > 0.0 else None
            )
            diagnostics = {
                "reason": "preheat_bound_not_negligible",
                "preheat_bound_incomplete_due_to_omission": True,
                "preheat_bound_lower_kg": preheat_bound_kg,
                "point_loss_kg": point_loss_kg,
                "preheat_bound_lower_fraction": lower_fraction,
                "preheat_trajectory_truncated": preheat_trajectory.truncated,
                "preheat_omitted_channels": tuple(
                    sorted(preheat_trajectory.omitted_channels)
                ),
                **evidence,
            }
            notice = Notice(
                kind=NoticeKind.INPUT_OMITTED,
                affected_quantities=(Quantity.MASS_LOSS_FRACTION,),
                reason=(
                    "preheat_bound_incomplete_due_to_omission; the retained "
                    "preheat sum is a lower bound and cannot certify the "
                    f"1% gate; lower_fraction={lower_fraction!r}"
                ),
                origin="residue:mass_loss_preheat_bound",
            )
            if notice not in omission_notices:
                omission_notices.append(notice)
            raise ResidueInventoryRefusal(
                "preheat_bound_not_negligible",
                json.dumps(diagnostics, sort_keys=True),
            )
        if preheat_unavailable is not None:
            preheat_bound_kg = sample_mass_kg
        try:
            diagnostics = _mass_loss_bound_gate(
                preheat_bound_kg, point_loss_kg, uncertainty_kg,
                preheat_bound_kg=preheat_bound_kg,
            )
        except ResidueInventoryRefusal as exc:
            if exc.reason != "preheat_bound_not_negligible":
                raise
            diagnostics = json.loads(exc.detail)
            diagnostics.update(evidence)
            if not use_bounds:
                raise ResidueInventoryRefusal(exc.reason, json.dumps(diagnostics, sort_keys=True)) from exc
        diagnostics.update(evidence)
        if use_bounds:
            for point in trajectory:
                lo = point["mass_loss_fraction"]
                allowance = preheat_bound_kg + unsupported_mass + point.pop("omitted_remaining_kg")
                hi = min(1.0, lo + allowance / sample_mass_kg)
                point["mass_loss_fraction_bounds"] = (lo, hi)
                point["residue_yield_fraction_bounds"] = (1.0 - hi, 1.0 - lo)
            lower, upper = trajectory[-1]["mass_loss_fraction_bounds"]
            comparable = preheat_unavailable is None
            try:
                _mass_loss_bound_gate(
                    (upper - lower) * sample_mass_kg, point_loss_kg, uncertainty_kg,
                    preheat_bound_kg=preheat_bound_kg,
                )
            except ResidueInventoryRefusal as exc:
                if exc.reason != "preheat_bound_not_negligible":
                    raise
                comparable = False
            metadata["loss_interval"] = json.dumps({
                "lower": lower, "upper": upper, "width": upper - lower,
                "comparable": comparable,
            })
            metadata["trajectory"] = json.dumps(trajectory)
            metadata["not_modelled"] = json.dumps({
                "initial_mass_kg": not_modelled,
                "reason": "no evaporation channel",
                "initial_wt_pct": 100.0 * unsupported_mass / sample_mass_kg,
                "initial_mol_pct": 100.0 * math.fsum(
                    initial_inventory_mol[oxide] for oxide in not_modelled
                ) / math.fsum(initial_inventory_mol.values()),
            })
        flags.add("mass_loss_bound:" + json.dumps(diagnostics, sort_keys=True))
        metadata["mass_loss_bound"] = json.dumps(diagnostics, sort_keys=True)
        metadata["sourced_alphas"] = json.dumps(fits, sort_keys=True)
        metadata["alpha_sources"] = json.dumps([fit["source_observation_id"] for fit in fits.values()])
        metadata["alpha_by_channel"] = json.dumps(
            [alpha_records[key] for key in sorted(alpha_records)], sort_keys=True
        )
        metadata["alpha_assumed_contributions"] = json.dumps(
            assumed_alpha_disclosure, sort_keys=True
        )
        mass_loss_fraction = point_loss_kg / sample_mass_kg
        if area_default is not None:
            default_record = dict(area_default)
            default_record["predicted_mass_loss_fraction"] = mass_loss_fraction
            sensitivity_areas = tuple(
                float(value) for value in area_default.get("area_sensitivity_m2", ())
            )
            if sensitivity_areas:
                default_record["predicted_mass_loss_fraction_sensitivity"] = [
                    min(
                        1.0,
                        max(0.0, mass_loss_fraction * area / area_m2),
                    )
                    for area in sensitivity_areas
                ]
                default_record["sensitivity_method"] = (
                    "kinetic_area_linear_scaling_estimate"
                )
            else:
                default_record["predicted_mass_loss_fraction_sensitivity"] = None
                default_record["sensitivity_method"] = (
                    "no_finite_geometry_bracket_source_printed"
                )
            area_flag = "mass_loss_area_default: " + json.dumps(
                default_record, sort_keys=True
            )
            flags.add(area_flag)
            metadata["mass_loss_area_default"] = json.dumps(
                default_record, sort_keys=True
            )
            provenance["area_assumption"] = area_flag
        metadata["duration_s"] = str(duration_s)
        metadata["duration_source"] = duration_source
        if use_bounds:
            metadata["residue_identity_conditions"] = json.dumps(
                {
                    "total_pressure_Pa": total_pressure_Pa,
                    "fO2_consumed": False,
                },
                sort_keys=True,
            )
        payload = omission_payload()
        if payload is not None:
            metadata["below_threshold_omissions"] = payload
        if not_modelled:
            metadata["not_modelled_oxides"] = json.dumps(sorted(not_modelled))
        for key in ("input_field", "composition_field", "mass_field"):
            name = provenance.get(key)
            if isinstance(name, str) and name:
                flags.add(f"input_field:{name}")
        composition_wt_pct = None
        final_inventory_mol = None
        if project_composition:
            composition_wt_pct = _hashimoto_project_oxide_wt_pct(inventory)
            final_inventory_mol = {
                str(oxide): float(amount) for oxide, amount in inventory.items()
            }
        if isinstance(wt_pct, _FieldedOxideWeights):
            metadata["composition_field"] = wt_pct.field
        return ResidueMassLossPrediction(
            mass_loss_fraction=mass_loss_fraction,
            engine_flags=tuple(sorted(flags)),
            engine_metadata=metadata,
            composition_wt_pct=composition_wt_pct,
            final_inventory_mol=final_inventory_mol,
        )
    except (ResidueInventoryRefusal, ResidueEngineNonconvergence) as exc:
        attach_omissions(exc)
        raise


def _mass_loss_initial_inventory_mol(
    wt_pct: Mapping[str, float], sample_mass_kg: float
) -> dict[str, float]:
    """Map the printed oxide charge to moles on the stated sample-mass basis."""
    total_wt_pct = math.fsum(wt_pct.values())
    if (
        not math.isfinite(total_wt_pct)
        or total_wt_pct <= 0.0
        or any(not math.isfinite(value) or value < 0.0 for value in wt_pct.values())
    ):
        raise ResidueInventoryRefusal("initial_composition_invalid")
    # Premise: printed oxide mass percentages may miss 100 by source rounding.
    # Normalize each amount w_i by Σw, then n_i=m0*(w_i/Σw)/M_i. The units are
    # kg * 1 / (kg mol^-1) = mol; the R-11 regression checks Σ(n_i M_i)=m0.
    return {
        oxide: sample_mass_kg * (amount / total_wt_pct)
        / _formula_terms(oxide)[1]
        for oxide, amount in wt_pct.items()
    }


def _hashimoto_table_row(table: Any, key: str, temperature_K: float) -> Mapping[str, Any]:
    try:
        selected = table.loc[key]
    except KeyError as exc:
        raise ResidueInventoryRefusal(
            "hashimoto_openimcc_row_missing", f"OpenIMCC row {key!r} is unavailable"
        ) from exc
    rows = list(selected.iterrows())[0:] if hasattr(selected, "iterrows") else [(key, selected)]
    row_records = [row for _index, row in rows]

    def distance(row: Mapping[str, Any]) -> float:
        try:
            low = float(row["T_min"])
            high = float(row["T_max"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return 0.0
        if low <= temperature_K <= high:
            return 0.0
        return min(abs(temperature_K - low), abs(temperature_K - high))

    return min(row_records, key=distance)


def _hashimoto_liquid_row_provenance(
    gas_pack: Any,
    gas_channels: Sequence[tuple[str, tuple[str, float, float]]],
    temperature_K: float,
) -> tuple[dict[str, Any], ...]:
    rows: list[dict[str, Any]] = []
    for species, (parent, _parent_moles, _pO2_exponent) in gas_channels:
        gas_row = _hashimoto_table_row(
            gas_pack.gas_df, f"{species}(g)", temperature_K
        )
        gas_low = float(gas_row["T_min"])
        gas_high = float(gas_row["T_max"])
        liquid_record: dict[str, Any] | None = None
        if parent:
            liquid_name = f"{parent}(l)"
            liquid_row = _hashimoto_table_row(
                gas_pack.oxide_df, liquid_name, temperature_K
            )
            liquid_low = float(liquid_row["T_min"])
            liquid_high = float(liquid_row["T_max"])
            liquid_record = {
                "row": liquid_name,
                "source": str(liquid_row["Ref"]),
                "T_fit_K": [liquid_low, liquid_high],
                "extrapolated_below_floor": temperature_K < liquid_low,
            }
        rows.append(
            {
                "channel": species,
                "parent": parent or None,
                "openimcc_gas_row": f"{species}(g)",
                "gas_source": str(gas_row["Ref"]),
                "gas_T_interval": int(gas_row.get("T_interval", 1)),
                "gas_T_fit_K": [gas_low, gas_high],
                "gas_extrapolated": not gas_low <= temperature_K <= gas_high,
                "liquid_row": liquid_record,
            }
        )
    return tuple(rows)


def _hashimoto_geometry_areas(
    sample_mass_kg: float, preform_dimensions_mm: Mapping[str, float]
) -> dict[str, float]:
    density = _HASHIMOTO_DENSITY_KG_M3
    radius_m = (3.0 * sample_mass_kg / (4.0 * math.pi * density)) ** (1.0 / 3.0)
    diameter_mm = float(preform_dimensions_mm["diameter"])
    sphere_area_m2 = 4.0 * math.pi * radius_m**2
    disk_area_m2 = math.pi * (diameter_mm / 2_000.0) ** 2
    return {
        "sphere_constant": sphere_area_m2,
        "sphere_shrinking": sphere_area_m2,
        "disk_4mm_constant": disk_area_m2,
    }


def _hashimoto_project_oxide_wt_pct(inventory_mol: Mapping[str, float]) -> dict[str, float]:
    oxide_mass_kg = {
        oxide: float(amount) * _formula_terms(oxide)[1]
        for oxide, amount in inventory_mol.items()
    }
    total_mass_kg = math.fsum(oxide_mass_kg.values())
    if not math.isfinite(total_mass_kg) or total_mass_kg <= 0.0:
        raise ResidueInventoryRefusal("hashimoto_residue_mass_invalid")
    # This is the run-end liquid's bulk oxide inventory; the Hashimoto source
    # reports the same whole-spherule inventory after quenching, so score.py
    # carries the source-resolved Phase.L identity onto this prediction.
    return {
        oxide: mass_kg / total_mass_kg * 100.0
        for oxide, mass_kg in oxide_mass_kg.items()
    }


def _self_similar_area_m2(
    initial_area_m2: float, remaining_mass_kg: float, initial_mass_kg: float
) -> float:
    # Constant density and self-similar shape: A=k V^(2/3), V=m/rho,
    # hence A=A0*(m/m0)^(2/3). m/m0 is dimensionless and A is m2.
    # Equal masses give equal areas; a sphere with V=4*pi*r^3/3 has
    # k=(36*pi)^(1/3) and therefore A=4*pi*r^2. For R-11, Af/A0=0.876
    # implies mf/m0=0.876^1.5=0.820; test the printed endpoints against
    # the source area uncertainty before applying this shape premise.
    return initial_area_m2 * (
        max(0.0, remaining_mass_kg / initial_mass_kg) ** (2.0 / 3.0)
    )


def _hashimoto_integrate_geometry(
    initial_inventory_mol: Mapping[str, float],
    channels: Sequence[ResidueChannel],
    pressure_model: Callable[[Mapping[str, float], float], Mapping[str, float]],
    *,
    temperature_K: float,
    duration_s: float,
    steps: int,
    geometry_policy_id: str,
    initial_area_m2: float,
    initial_sample_mass_kg: float | None = None,
    background_pressure_Pa: float = 0.0,
    carrier_pressure_Pa: float | None = None,
    carrier_gas: str = "N2",
    gas_film_length_m: float | None = None,
    buffered_fO2_log: float | None = None,
    on_step: Callable[[Mapping[str, float], Sequence[ResidueChannel], float, float], None] | None = None,
    step_offset: int = 0,
    time_offset_s: float = 0.0,
) -> _HashimotoGeometryIntegration:
    inventory = {str(oxide): float(amount) for oxide, amount in initial_inventory_mol.items()}
    sample_total_mol = math.fsum(inventory.values())
    exhaustion_floor_mol = _component_exhaustion_floor_mol(sample_total_mol)
    initial_mass_kg = math.fsum(
        amount * _formula_terms(oxide)[1] for oxide, amount in inventory.items()
    )
    if initial_sample_mass_kg is not None:
        # Thermal segments retain the original printed A0/m0 reference.
        initial_mass_kg = initial_sample_mass_kg
    dt_s = duration_s / steps
    trajectory: list[ResidueTrajectoryPoint] = []
    pO2_steps: list[float] = []
    evaporated_mol: defaultdict[str, float] = defaultdict(float)
    # Each integrator call starts its reservoir exchange at zero. The running
    # total is this geometry run's exchange, same sign as _residue_atom_closure.
    buffer_oxygen_exchange_mol = 0.0
    exhausted_mol: dict[str, float] = {}
    exhaustion_notices: list[dict[str, float | int | str]] = []
    refusal: ResidueEngineNonconvergence | None = None
    elapsed_s = float(time_offset_s)
    pO2_balance_floor_steps = 0
    pO2_balance_floor_first_step: int | None = None
    pO2_balance_floor_time_s = 0.0
    pO2_balance_floor_pO2_bar: float | None = None

    def remove_exhausted(*, step_number: int, time_s: float, substep: int) -> None:
        for oxide, amount in tuple(inventory.items()):
            if (
                float(initial_inventory_mol.get(oxide, 0.0)) > 0.0
                and oxide not in exhausted_mol
                and amount < exhaustion_floor_mol
            ):
                exhausted_mol[oxide] = amount
                exhaustion_notices.append(
                    {
                        "reason": "component_exhausted",
                        "component": oxide,
                        "step": step_number,
                        "substep": substep,
                        "time_reached_s": time_s,
                        "remaining_moles": amount,
                        "exhaustion_floor_mol": exhaustion_floor_mol,
                    }
                )
                inventory[oxide] = 0.0

    def area_for_current_inventory() -> float:
        if geometry_policy_id != "sphere_shrinking":
            return initial_area_m2
        remaining_mass_kg = math.fsum(
            amount * _formula_terms(oxide)[1]
            for oxide, amount in inventory.items()
        )
        return _self_similar_area_m2(
            initial_area_m2, remaining_mass_kg, initial_mass_kg
        )

    def advance(duration: float, *, step_number: int, substep: int) -> None:
        nonlocal inventory
        nonlocal buffer_oxygen_exchange_mol
        nonlocal pO2_balance_floor_steps
        nonlocal pO2_balance_floor_first_step
        nonlocal pO2_balance_floor_time_s
        nonlocal pO2_balance_floor_pO2_bar
        remove_exhausted(
            step_number=step_number,
            time_s=elapsed_s,
            substep=substep,
        )
        active_channels = tuple(
            channel
            for channel in channels
            if channel.parent_oxide is None
            or channel.parent_oxide not in exhausted_mol
        )
        area_m2 = area_for_current_inventory()
        if getattr(pressure_model, "engine", None) == "openimcc":
            pressure_model._residue_step_context = {
                "step": step_number,
                "time_s": elapsed_s,
            }
        step = integrate_residue_inventory(
            inventory,
            active_channels,
            pressure_model,
            temperature_K=temperature_K,
            duration_s=duration,
            area_evolution_m2=(area_m2,),
            **(
                {"background_pressure_Pa": background_pressure_Pa}
                if background_pressure_Pa else {}
            ),
            **(
                {
                    "carrier_pressure_Pa": carrier_pressure_Pa,
                    "carrier_gas": carrier_gas,
                    "gas_film_length_m": gas_film_length_m,
                }
                if carrier_pressure_Pa is not None
                else {}
            ),
            **(
                {"buffered_fO2_log": buffered_fO2_log}
                if buffered_fO2_log is not None
                else {}
            ),
        )
        # Premise: each integrator call starts local time and evaporation at zero.
        # Algebra: run snapshot = prior run total + this interval's snapshot.
        # Units: s+s=s and mol+mol=mol. Limit: the first interval has zero prior total.
        for point in step.trajectory:
            point_evaporated = dict(evaporated_mol)
            for species, amount in point.evaporated_mol.items():
                point_evaporated[species] = (
                    point_evaporated.get(species, 0.0) + float(amount)
                )
            trajectory.append(
                replace(
                    point,
                    elapsed_s=elapsed_s + point.elapsed_s,
                    evaporated_mol=point_evaporated,
                    buffer_oxygen_exchange_mol=(
                        buffer_oxygen_exchange_mol
                        + float(point.buffer_oxygen_exchange_mol)
                    ),
                )
            )
        available_species = getattr(
            pressure_model, "engine_available_channels", None
        )
        if available_species is not None:
            active_channels = tuple(
                channel
                for channel in active_channels
                if channel.species in available_species
            )
        if on_step is not None:
            on_step(inventory, active_channels, area_m2, duration)
        inventory = dict(step.residue_mol)
        for species, amount in step.evaporated_mol.items():
            evaporated_mol[str(species)] += float(amount)
        buffer_oxygen_exchange_mol += float(step.buffer_oxygen_exchange_mol)
        if any(float(amount) > 0.0 for amount in step.evaporated_mol.values()):
            omission_state = getattr(
                pressure_model, "_residue_omission_trajectory", None
            )
            if isinstance(omission_state, _ResidueOmissionTrajectory):
                omission_state.has_flux = True
        pO2_steps.extend(
            float(value) for value in step.pO2_bar_by_step if value is not None
        )
        pO2_balance_floor_steps += step.pO2_balance_floor_steps
        pO2_balance_floor_time_s += step.pO2_balance_floor_time_s
        if (
            pO2_balance_floor_first_step is None
            and step.pO2_balance_floor_first_step is not None
        ):
            pO2_balance_floor_first_step = step_number
            pO2_balance_floor_pO2_bar = step.pO2_balance_floor_pO2_bar

    for local_step in range(1, steps + 1):
        step_number = step_offset + local_step
        if _residue_trajectory_is_truncated(pressure_model):
            break
        try:
            advance(dt_s, step_number=step_number, substep=0)
            if _residue_trajectory_is_truncated(pressure_model):
                break
            elapsed_s += dt_s
        except ResidueEngineNonconvergence as exc:
            # Retry the failed interval at half size, completing both halves
            # only if the engine converges at each refined composition.
            half_dt_s = dt_s / 2.0
            retry_failed = False
            for substep in (1, 2):
                try:
                    advance(half_dt_s, step_number=step_number, substep=substep)
                    if _residue_trajectory_is_truncated(pressure_model):
                        break
                    elapsed_s += half_dt_s
                except ResidueEngineNonconvergence as retry_exc:
                    exc = retry_exc
                    retry_failed = True
                    break
            if retry_failed:
                refusal = ResidueEngineNonconvergence(
                    exc.engine,
                    exc.detail,
                    composition_mol=inventory,
                    step=step_number,
                    time_reached_s=elapsed_s,
                    retry="one interval halving; refined substep still failed",
                    reason=exc.reason,
                )
                break

    remove_exhausted(
        step_number=step_number if steps else 0,
        time_s=elapsed_s,
        substep=0,
    )
    if trajectory and elapsed_s > 0.0:
        trajectory[-1] = replace(
            trajectory[-1],
            residue_mol=dict(inventory),
            evaporated_mol=dict(evaporated_mol),
            buffer_oxygen_exchange_mol=buffer_oxygen_exchange_mol,
        )
    final_atoms = _atom_totals(inventory, evaporated_mol)
    exhausted_atoms = _atom_totals(exhausted_mol, {})
    initial_atoms = _atom_totals(initial_inventory_mol, {})
    # Exhausted moles stay in the sample. Subtract them as their own term so
    # the sub-ulp residual is not cancelled by pre-adding into the final total.
    closure = _residue_atom_closure(
        initial_atoms,
        final_atoms,
        buffer_oxygen_exchange_mol,
        exhausted_atoms,
    )
    pO2_balance_floor = {
        "steps_at_floor": pO2_balance_floor_steps,
        "first_step": pO2_balance_floor_first_step,
        "fraction_of_time_at_floor": (
            pO2_balance_floor_time_s / elapsed_s if elapsed_s > 0.0 else 0.0
        ),
        "time_at_floor_s": pO2_balance_floor_time_s,
        "pO2_bar": pO2_balance_floor_pO2_bar,
    }
    return _HashimotoGeometryIntegration(
        composition_wt_pct=_hashimoto_project_oxide_wt_pct(inventory),
        trajectory=tuple(trajectory),
        pO2_steps=tuple(pO2_steps),
        exhaustion_notices=tuple(exhaustion_notices),
        refusal=refusal,
        atom_closure=closure,
        inventory_mol=dict(inventory),
        evaporated_mol=dict(evaporated_mol),
        pO2_balance_floor=pO2_balance_floor,
    )


def _hashimoto_run_setup(
    experiment: Mapping[str, Any],
    *,
    gas_pack: Any,
    catalog_rows: Sequence[tuple[str, Mapping[str, Any]]],
    alpha_specs: Mapping[str, Any],
    preform_dimensions_mm: Mapping[str, float],
    engine: str,
    engine_metadata: Mapping[str, str],
    reference_printed_wt_pct: Mapping[str, Any],
) -> _HashimotoRunSetup:
    """Build the shared per-run inputs used by cohort and refinement checks."""
    from simulator.battery.oxygen_balance import _OXYGEN_GAS_ALPHA_SOURCE
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _openimcc_gas_channels_and_omission_notices,
    )

    experiment_id = str(experiment["experiment_id"])
    temperature_K = _hashimoto_point_value(experiment["conditions"]["temperature_K"])
    duration_s = _hashimoto_point_value(
        experiment["thermal_schedule"]["total_duration_s"]
    )
    sample_mass_kg = _hashimoto_point_value(experiment["sample"]["mass_kg"])
    total_pressure_Pa = _hashimoto_point_value(
        experiment["pressure_environment"]["total_pressure_Pa"]
    )
    if not math.isclose(sample_mass_kg, 1.0e-4, rel_tol=0.0, abs_tol=1.0e-12):
        raise ResidueInventoryRefusal("hashimoto_printed_mass_changed", experiment_id)
    run_wt_pct = experiment["sample"]["printed_composition"]["state"]["value"]
    if dict(run_wt_pct) != dict(reference_printed_wt_pct):
        raise ResidueInventoryRefusal(
            "hashimoto_printed_composition_changed", experiment_id
        )
    initial_inventory_mol = {
        str(oxide): float(wt_pct) * sample_mass_kg / 100.0
        / _formula_terms(str(oxide))[1]
        for oxide, wt_pct in run_wt_pct.items()
    }
    gas_channels, channel_omissions = _openimcc_gas_channels_and_omission_notices(
        tuple(initial_inventory_mol), gas_pack
    )
    if channel_omissions:
        raise ResidueInventoryRefusal(
            "hashimoto_openimcc_channel_missing", str(channel_omissions)
        )
    if not gas_channels:
        raise ResidueInventoryRefusal("hashimoto_openimcc_channels_missing")

    steps = min(
        _HASHIMOTO_N_CAP,
        max(8, math.ceil(duration_s / float(_SECONDS_PER_MINUTE))),
    )
    geometry_areas = _hashimoto_geometry_areas(
        sample_mass_kg, preform_dimensions_mm
    )
    liquid_rows = _hashimoto_liquid_row_provenance(
        gas_pack, gas_channels, temperature_K
    )
    catalog_matches: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for species, (parent, _parent_moles, _pO2_exponent) in gas_channels:
        if not parent:
            continue
        matches = [
            (name, row)
            for name, row in catalog_rows
            if row.get("formula") == species
            and row.get("parent_oxide") == parent
        ]
        active_matches = [
            item for item in matches if item[1].get("flux_dormant") is not True
        ]
        if not matches:
            raise ResidueInventoryRefusal(
                "hashimoto_runtime_catalog_channel_missing",
                f"no catalog row for {species}/{parent}",
            )
        catalog_matches[species] = (active_matches or matches)[0]

    common_channels: list[ResidueChannel] = []
    common_alpha_records: list[dict[str, Any]] = []
    common_liquid_rows: list[dict[str, Any]] = []
    row_by_channel = {str(row["channel"]): dict(row) for row in liquid_rows}
    for species, (parent, _parent_moles, _pO2_exponent) in gas_channels:
        if not parent:
            alpha_source = (
                _OXYGEN_GAS_ALPHA_SOURCE
                if species in _OXYGEN_CHANNELS
                else "OpenIMCC gas channel with no parent oxide"
            )
            channel, record = _assumed_unity_alpha_channel(
                species, None, alpha_source
            )
            common_channels.append(channel)
            common_alpha_records.append(record)
            common_liquid_rows.append(row_by_channel[species])
            continue

        catalog_name, catalog_row = catalog_matches[species]
        if catalog_row.get("flux_dormant") is True:
            continue
        common_source = (
            f"declared alpha=1 sensitivity; {catalog_name} runtime catalog row "
            "is provenance only, not the common-unity alpha source"
        )
        channel, record = _assumed_unity_alpha_channel(
            species,
            parent,
            common_source,
            disclosure={
                "catalog_row": catalog_name,
                "author_ratio_assumption": "alpha_i/alpha_j=1",
            },
        )
        common_channels.append(channel)
        common_alpha_records.append(record)
        common_liquid_rows.append(row_by_channel[species])

    if not any(channel.parent_oxide for channel in common_channels):
        raise ResidueInventoryRefusal("hashimoto_common_unity_channels_missing")
    engine_floor_inversion_diagnostics: dict[str, dict[str, object]] = {}
    def pressure_model_factory(
        omission_trajectory: _ResidueOmissionTrajectory,
    ) -> Callable[..., Mapping[str, float]]:
        return _make_residue_pressure_model(
            engine,
            gas_channels,
            gas_pack,
            temperature_K=temperature_K,
            total_pressure_Pa=total_pressure_Pa,
            engine_metadata=engine_metadata,
            engine_flags=set(),
            missing_channels_reason="hashimoto_internal_analytical_channels_missing",
            caller="Hashimoto residue cohort",
            floor_inversion_diagnostics=(
                engine_floor_inversion_diagnostics
                if engine == "internal-analytical"
                else None
            ),
            omission_trajectory=omission_trajectory,
        )
    return _HashimotoRunSetup(
        experiment_id=experiment_id,
        temperature_K=temperature_K,
        duration_s=duration_s,
        sample_mass_kg=sample_mass_kg,
        total_pressure_Pa=total_pressure_Pa,
        starting_composition_wt_pct=run_wt_pct,
        initial_inventory_mol=initial_inventory_mol,
        steps=steps,
        geometry_areas=geometry_areas,
        gas_channels=tuple(gas_channels),
        liquid_rows=tuple(liquid_rows),
        common_channels=tuple(common_channels),
        common_alpha_records=tuple(common_alpha_records),
        common_liquid_rows=tuple(common_liquid_rows),
        catalog_matches=catalog_matches,
        alpha_specs=alpha_specs,
        pressure_model_factory=pressure_model_factory,
        engine_floor_inversion_diagnostics=engine_floor_inversion_diagnostics,
    )


def _residue_catalog_rows(
    legacy_catalog: Mapping[str, Any],
) -> list[tuple[str, Mapping[str, Any]]]:
    return [
        (str(name), row)
        for group in legacy_catalog.values()
        if isinstance(group, Mapping)
        for name, row in group.items()
        if isinstance(row, Mapping) and row.get("formula")
    ]


def _predict_hashimoto_residue_cohort(
    experiments: Sequence[Mapping[str, Any]],
    runtime_catalog: Mapping[str, Any],
    *,
    preform_dimensions_mm: Mapping[str, float],
    engine: str = "openimcc",
    selected_experiment_ids: frozenset[str] | None = None,
    _allow_partial_cohort_for_test: bool = False,
) -> tuple[_HashimotoResiduePrediction, ...]:
    """Produce both alpha arms and geometry bands, without reading residues."""
    if engine not in {"openimcc", "internal-analytical"}:
        raise ResidueInventoryRefusal("hashimoto_engine_unsupported", engine)
    experiment_ids = {
        str(experiment.get("experiment_id", "")) for experiment in experiments
    }
    if (
        not experiments
        or len(experiment_ids) != len(experiments)
        or (len(experiments) != 24 and not _allow_partial_cohort_for_test)
    ):
        raise ResidueInventoryRefusal(
            "hashimoto_cohort_invalid", "R2 requires 24 distinct physical runs"
        )
    if selected_experiment_ids is not None and (
        not selected_experiment_ids or not selected_experiment_ids <= experiment_ids
    ):
        raise ResidueInventoryRefusal(
            "hashimoto_experiment_selection_invalid",
            "selected runs must be a non-empty subset of the validated cohort",
        )
    try:
        import openimcc
        from openimcc import load_gas_datapack
        from openimcc.gas import _default_reactions
    except ImportError as exc:
        raise ResidueInventoryRefusal(
            "openimcc_not_importable", str(exc)
        ) from exc

    from simulator.melt_backend import openimcc_bridge
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view
    from simulator.evaporation import _load_evaporation_alpha_by_species
    from simulator.condensation import alpha_s

    gas_pack = load_gas_datapack()
    legacy_catalog = vapor_pressure_legacy_view(runtime_catalog)
    catalog_rows = _residue_catalog_rows(legacy_catalog)
    alpha_specs = _load_evaporation_alpha_by_species(legacy_catalog)
    first = experiments[0]
    printed_wt_pct = first["sample"]["printed_composition"]["state"]["value"]
    engine_binding_identity = (
        openimcc_bridge.engine_binding_identity(
            openimcc_bridge._load_pack(
                openimcc_bridge.DEFAULT_BACKEND_PACK_NAME
            ),
            gas_pack,
        )
        if engine == "openimcc"
        else None
    )
    melt_pack_identity: dict[str, str] = {}
    primary_alpha_arm, primary_geometry = _hashimoto_primary_policy()
    prediction_rows: list[_HashimotoResiduePrediction] = []

    for experiment in experiments:
        experiment_id = str(experiment["experiment_id"])
        if (
            selected_experiment_ids is not None
            and experiment_id not in selected_experiment_ids
        ):
            continue
        setup = _hashimoto_run_setup(
            experiment,
            gas_pack=gas_pack,
            catalog_rows=catalog_rows,
            alpha_specs=alpha_specs,
            preform_dimensions_mm=preform_dimensions_mm,
            engine=engine,
            engine_metadata=melt_pack_identity,
            reference_printed_wt_pct=printed_wt_pct,
        )
        temperature_K = setup.temperature_K
        duration_s = setup.duration_s
        sample_mass_kg = setup.sample_mass_kg
        total_pressure_Pa = setup.total_pressure_Pa
        run_wt_pct = setup.starting_composition_wt_pct
        run_initial_mol = setup.initial_inventory_mol
        initial_steps = setup.steps
        geometry_areas = setup.geometry_areas
        gas_channels = setup.gas_channels
        row_by_channel = {str(row["channel"]): dict(row) for row in setup.liquid_rows}
        common_channels = setup.common_channels
        common_alpha_records = setup.common_alpha_records
        pressure_model_factory = setup.pressure_model_factory
        engine_floor_inversion_diagnostics = setup.engine_floor_inversion_diagnostics
        runtime_channels: list[ResidueChannel] = []
        runtime_alpha_records: list[dict[str, Any]] = []
        runtime_omissions: list[dict[str, str]] = []
        active_liquid_rows: dict[str, list[dict[str, Any]]] = {
            "common": list(setup.common_liquid_rows),
            "runtime": [],
        }
        for species, (parent, _parent_moles, _pO2_exponent) in gas_channels:
            if not parent:
                channel, record = _assumed_unity_alpha_channel(
                    species, None, "assumed oxygen-gas alpha=1.0; not measured"
                )
                runtime_channels.append(channel)
                runtime_alpha_records.append(record)
                active_liquid_rows["runtime"].append(
                    row_by_channel[species]
                )
                continue

            catalog_name, catalog_row = setup.catalog_matches[species]
            if catalog_row.get("flux_dormant") is True:
                runtime_omissions.append(
                    {"channel": species, "reason": "flux_dormant_reporting_only"}
                )
                continue
            alpha_spec = setup.alpha_specs.get(catalog_name)
            if alpha_spec is None:
                runtime_omissions.append(
                    {"channel": species, "reason": "runtime_catalog_alpha_missing"}
                )
                continue
            alpha_context: dict[str, Any] = {"coefficient_spec": alpha_spec}
            try:
                runtime_alpha = float(alpha_s(catalog_name, temperature_K, alpha_context))
            except (TypeError, ValueError, ArithmeticError) as exc:
                runtime_omissions.append(
                    {
                        "channel": species,
                        "reason": f"runtime_catalog_alpha_invalid:{exc}",
                    }
                )
                continue
            raw_alpha = catalog_row.get("evaporation_alpha")
            source = (
                str(raw_alpha.get("source") or raw_alpha.get("cite") or "runtime catalog")
                if isinstance(raw_alpha, Mapping)
                else "runtime catalog"
            )
            runtime_channels.append(
                ResidueChannel(
                    species,
                    species,
                    parent,
                    runtime_alpha,
                    f"runtime catalog {catalog_name}: {source}; assumed outside Hashimoto system",
                )
            )
            runtime_alpha_records.append(
                {
                    "channel": species,
                    "catalog_row": catalog_name,
                    "alpha_value": runtime_alpha,
                    "alpha_source": source,
                    "alpha_assumed": True,
                    "alpha_assumed_runtime_catalog_system_mismatch": True,
                    "alpha_spec": dict(alpha_spec)
                    if isinstance(alpha_spec, Mapping)
                    else alpha_spec,
                    "alpha_evaluation": dict(
                        alpha_context.get("alpha_s_evaluation") or {}
                    ),
                }
            )
            active_liquid_rows["runtime"].append(
                row_by_channel[species]
            )

        if not any(channel.parent_oxide for channel in runtime_channels):
            raise ResidueInventoryRefusal("hashimoto_runtime_alpha_channels_missing")

        arm_channels = (
            ("alpha_common_unity_sensitivity", common_channels, common_alpha_records, "common"),
            ("alpha_runtime_catalog", runtime_channels, runtime_alpha_records, "runtime"),
        )
        for alpha_arm, channels, alpha_records, row_key in arm_channels:
            geometry_predictions: dict[str, dict[str, float]] = {}
            geometry_inventory_mol: dict[str, Mapping[str, float] | None] = {}
            geometry_trajectories: dict[str, tuple[ResidueTrajectoryPoint, ...]] = {}
            pO2_ranges: dict[str, list[float] | None] = {}
            pO2_balance_floor_by_geometry: dict[
                str, dict[str, float | int | None]
            ] = {}
            geometry_exhaustions: dict[str, tuple[dict[str, float | int | str], ...]] = {}
            geometry_refusals: dict[str, dict[str, object] | None] = {}
            geometry_atom_closure: dict[str, dict[str, float]] = {}
            refinement_steps_by_geometry: dict[str, tuple[int, ...]] = {}
            refinement_differences_by_geometry: dict[str, tuple[dict[str, float | int], ...]] = {}
            refinement_status_by_geometry: dict[str, str] = {}
            refinement_accepted_steps_by_geometry: dict[str, int] = {}
            accepted_trajectory_by_geometry: dict[
                str, _ResidueOmissionTrajectory
            ] = {}
            accepted_pressure_model_by_geometry: dict[str, Callable[..., Any]] = {}
            refinement_notices: list[dict[str, str]] = []
            for geometry in _HASHIMOTO_GEOMETRIES:
                steps = initial_steps
                tried_steps: list[int] = []
                level_differences: list[dict[str, float | int]] = []
                previous_values: dict[str, float] | None = None
                values: dict[str, float] = {}
                pO2_steps: tuple[float, ...] = ()
                exhaustions: tuple[dict[str, float | int | str], ...] = ()
                refusal: ResidueEngineNonconvergence | None = None
                atom_closure: dict[str, float] = {}
                pO2_balance_floor: dict[str, float | int | None] = {}
                trajectory: tuple[ResidueTrajectoryPoint, ...] = ()
                refinement_status = "unconverged_at_cap"
                while True:
                    pass_trajectory = _ResidueOmissionTrajectory()
                    pressure_model = pressure_model_factory(pass_trajectory)
                    integration_result = _hashimoto_integrate_geometry(
                        run_initial_mol,
                        channels,
                        pressure_model,
                        temperature_K=temperature_K,
                        duration_s=duration_s,
                        steps=steps,
                        geometry_policy_id=geometry,
                        initial_area_m2=geometry_areas[geometry],
                    )
                    accepted_trajectory_by_geometry[geometry] = pass_trajectory
                    accepted_pressure_model_by_geometry[geometry] = pressure_model
                    (
                        values,
                        pO2_steps,
                        exhaustions,
                        refusal,
                        atom_closure,
                        pO2_balance_floor,
                    ) = integration_result
                    integrated_inventory = getattr(
                        integration_result, "inventory_mol", None
                    )
                    trajectory = getattr(integration_result, "trajectory", ())
                    geometry_inventory_mol[geometry] = (
                        dict(integrated_inventory)
                        if isinstance(integrated_inventory, Mapping)
                        else None
                    )
                    tried_steps.append(steps)
                    if refusal is not None:
                        refinement_status = "engine_nonconvergence"
                        break
                    if previous_values is not None:
                        max_difference = max(
                            abs(values[oxide] - previous_values[oxide])
                            for oxide in run_initial_mol
                        )
                        level_differences.append(
                            {
                                "coarse_steps": tried_steps[-2],
                                "fine_steps": steps,
                                "max_abs_difference_wt_pct": max_difference,
                            }
                        )
                        if max_difference < _HASHIMOTO_REFINEMENT_TOLERANCE_WT_PCT:
                            refinement_status = "converged"
                            break
                    if steps >= _HASHIMOTO_N_CAP:
                        refinement_status = "unconverged_at_cap"
                        refinement_notices.append(
                            {
                                "reason": "residue_time_refinement_unconverged",
                                "geometry_policy_id": geometry,
                            }
                        )
                        break
                    previous_values = values
                    steps = min(_HASHIMOTO_N_CAP, 2 * steps)
                refinement_steps_by_geometry[geometry] = tuple(tried_steps)
                refinement_differences_by_geometry[geometry] = tuple(level_differences)
                refinement_status_by_geometry[geometry] = refinement_status
                refinement_accepted_steps_by_geometry[geometry] = tried_steps[-1]
                geometry_predictions[geometry] = values
                geometry_trajectories[geometry] = trajectory
                geometry_exhaustions[geometry] = exhaustions
                pO2_balance_floor_by_geometry[geometry] = pO2_balance_floor
                geometry_refusals[geometry] = (
                    {
                        **refusal.as_record(),
                        "geometry_policy_id": geometry,
                    }
                    if refusal is not None
                    else None
                )
                geometry_atom_closure[geometry] = atom_closure
                pO2_ranges[geometry] = (
                    [min(pO2_steps), max(pO2_steps)] if pO2_steps else None
                )
            primary_trajectory = accepted_trajectory_by_geometry[primary_geometry]
            primary_pressure_model = accepted_pressure_model_by_geometry[
                primary_geometry
            ]
            for notice in (
                *_residue_below_threshold_omission_notices(
                    primary_pressure_model
                ),
                *primary_trajectory.omission_notices,
            ):
                row = {
                    "reason": notice.reason,
                    "kind": str(notice.kind.value),
                    "origin": str(notice.origin),
                }
                if row not in refinement_notices:
                    refinement_notices.append(row)
            band = {
                oxide: (
                    min(values[oxide] for values in geometry_predictions.values()),
                    max(values[oxide] for values in geometry_predictions.values()),
                )
                for oxide in run_initial_mol
            }
            primary_area = geometry_areas[primary_geometry]
            geometry_provenance = {
                "sphere_constant": {
                    "area_m2_initial": geometry_areas["sphere_constant"],
                    "area_evolution": "constant equal-volume sphere area",
                    "flag": "area_assumed_sphere_constant",
                },
                "sphere_shrinking": {
                    "area_m2_initial": geometry_areas["sphere_shrinking"],
                    "area_evolution": "A(t)=A0*(remaining_oxide_mass/initial_mass)^(2/3), updated each step",
                    "flag": "area_assumed_sphere_shrinking",
                },
                "disk_4mm_constant": {
                    "area_m2_initial": geometry_areas["disk_4mm_constant"],
                    "area_evolution": "constant 4 mm diameter disk; hole not subtracted",
                    "flag": "area_assumed_disk_4mm_constant",
                },
            }
            extrapolated_liquids = [
                row
                for row in active_liquid_rows[row_key]
                if row.get("liquid_row")
                and row["liquid_row"].get("extrapolated_below_floor")
            ]
            engine_omitted_channels_by_parent_by_geometry = {
                geometry: {
                    parent: tuple(sorted(species))
                    for parent, species in trajectory.omitted_channels_by_parent.items()
                    if species
                }
                for geometry, trajectory in accepted_trajectory_by_geometry.items()
            }
            engine_omitted_first_by_channel_by_geometry = {
                geometry: {
                    species: dict(record)
                    for species, record in trajectory.first_by_channel.items()
                }
                for geometry, trajectory in accepted_trajectory_by_geometry.items()
            }
            engine_omitted_channels_by_parent = {
                parent: tuple(sorted(species))
                for parent, species in engine_omitted_channels_by_parent_by_geometry[
                    primary_geometry
                ].items()
            }
            primary_truncation = _residue_trajectory_truncation_record(
                accepted_trajectory_by_geometry[primary_geometry]
            )
            below_threshold_flux_notices_by_geometry = (
                _below_threshold_flux_notice_records_by_geometry(
                    accepted_trajectory_by_geometry,
                    exclude=(primary_geometry,),
                )
            )
            assumption_flags = {
                "alpha_assumed_unity_ratio_not_measured_alpha": (
                    alpha_arm == "alpha_common_unity_sensitivity"
                ),
                "alpha_assumed_common_unity_sensitivity": (
                    alpha_arm == "alpha_common_unity_sensitivity"
                ),
                "alpha_assumed_runtime_catalog_system_mismatch": (
                    alpha_arm == "alpha_runtime_catalog"
                ),
                "alpha_assumed_oxygen_gas_unity": True,
                "area_assumed_sphere_constant": True,
                "area_assumed_sphere_shrinking": True,
                "area_assumed_disk_4mm_constant": True,
                "density_fallback_2700_kg_m3": True,
                "oxygen_unbuffered_vacuum": True,
                "pressure_on_throw_ignored_for_bc": True,
                "schedule_held_at_printed_target_temperature": True,
                "unprinted_sample_throw_transient_omitted": True,
                "feo_melt_redox_stack2_pending": True,
                "d060_pending": True,
                "openimcc_liquid_row_extrapolated": bool(extrapolated_liquids),
            }
            provenance = {
                "experiment_id": experiment_id,
                "source_id": HASHIMOTO_SOURCE_ID,
                "run_locator": dict(experiment.get("locator") or {}),
                "schedule_source": _HASHIMOTO_SCHEDULE_SOURCE,
                "temperature_K": temperature_K,
                "duration_s": duration_s,
                "sample_mass_kg": sample_mass_kg,
                "starting_composition_wt_pct": dict(run_wt_pct),
                "starting_preform_mm": dict(preform_dimensions_mm),
                "initial_inventory_mol": dict(run_initial_mol),
                "sample_surface_area_status": "not_tabulated",
                "primary_geometry_policy_id": primary_geometry,
                "geometry_primary_argument": (
                    "A freely receding melt is represented as a fixed-density sphere, "
                    "so area scales with remaining melt mass^(2/3); the cold preform "
                    "and quenched spherule do not establish the molten area. This choice "
                    "was declared without using residue observations."
                ),
                "geometry_policies": geometry_provenance,
                "geometry_policy_id": primary_geometry,
                "area_m2_initial": primary_area,
                "area_evolution": geometry_provenance[primary_geometry]["area_evolution"],
                "density_kg_m3": _HASHIMOTO_DENSITY_KG_M3,
                "density_source": _HASHIMOTO_DENSITY_SOURCE,
                "alpha_arm": alpha_arm,
                "alpha_source": (
                    "declared_common_unity_sensitivity"
                    if alpha_arm == "alpha_common_unity_sensitivity"
                    else "runtime_catalog_alpha_values"
                ),
                "author_alpha_assumption": {
                    "extract_assumption": "assumed_unity_ratio_not_measured_alpha",
                    "assumed_ratio": "alpha_i/alpha_j=1",
                    "absolute_alpha_established": False,
                    "active_for_this_arm": alpha_arm == "alpha_common_unity_sensitivity",
                },
                "alpha_by_channel": tuple(alpha_records),
                "runtime_catalog_omissions": tuple(runtime_omissions)
                if alpha_arm == "alpha_runtime_catalog"
                else (),
                "oxygen_model": (
                    f"R1a engine-consistent alpha-weighted congruent vacuum oxygen balance ({engine})"
                ),
                "engine": engine,
                "oxygen_boundary": "unbuffered vacuum; fO2 control none",
                "total_pressure_Pa": total_pressure_Pa,
                "surface_pO2_bar_range_by_geometry": pO2_ranges,
                "surface_pO2_balance_floor": pO2_balance_floor_by_geometry[
                    primary_geometry
                ],
                "surface_pO2_balance_floor_by_geometry": (
                    pO2_balance_floor_by_geometry
                ),
                "engine_floor_inversion_diagnostics": tuple(
                    engine_floor_inversion_diagnostics.values()
                ),
                **(
                    {"engine_omitted_channels_by_parent": engine_omitted_channels_by_parent}
                    if engine_omitted_channels_by_parent
                    else {}
                ),
                **(
                    {
                        "engine_omitted_channels_by_parent_by_geometry": (
                            engine_omitted_channels_by_parent_by_geometry
                        ),
                        "engine_omitted_first_by_channel_by_geometry": (
                            engine_omitted_first_by_channel_by_geometry
                        ),
                        "engine_omitted_first_by_channel": (
                            engine_omitted_first_by_channel_by_geometry[
                                primary_geometry
                            ]
                        ),
                        "engine_notice_texts": tuple(sorted(
                            primary_trajectory.engine_notice_texts
                        )),
                        "engine_notice_texts_by_geometry": {
                            geometry: tuple(sorted(trajectory.engine_notice_texts))
                            for geometry, trajectory in accepted_trajectory_by_geometry.items()
                        },
                    }
                    if _residue_any_trajectory_omitted(
                        accepted_trajectory_by_geometry
                    )
                    else {}
                ),
                **(
                    {
                        "below_threshold_flux_notices_by_geometry": (
                            below_threshold_flux_notices_by_geometry
                        )
                    } if below_threshold_flux_notices_by_geometry else {}
                ),
                "liquid_rows_used": tuple(active_liquid_rows[row_key]),
                "d060_pending": True,
                "openimcc_version": str(getattr(openimcc, "__version__", "unknown")),
                "datapack_version": melt_pack_identity.get("datapack_version"),
                "openimcc_model_id": melt_pack_identity.get("model_id"),
                "pack_digest": {
                    "melt_datapack": melt_pack_identity.get("pack_digest", ""),
                },
                **(
                    {"engine_binding_identity": engine_binding_identity}
                    if engine_binding_identity is not None
                    else {}
                ),
                "openimcc_pin": openimcc_bridge.OPENIMCC_RECORDED_PIN,
                "integration": {
                    "steps": refinement_accepted_steps_by_geometry[primary_geometry],
                    "steps_tried_by_geometry": refinement_steps_by_geometry,
                    "max_difference_wt_pct_by_geometry": refinement_differences_by_geometry,
                    "accepted_steps_by_geometry": refinement_accepted_steps_by_geometry,
                    "refinement_status_by_geometry": refinement_status_by_geometry,
                    "refinement_status": refinement_status_by_geometry[primary_geometry],
                    "refinement_notices": tuple(refinement_notices),
                    "substep_duration_s": duration_s
                    / refinement_accepted_steps_by_geometry[primary_geometry],
                    "component_exhaustion_rule": (
                        "remaining component moles below sqrt(binary64 epsilon) "
                        "times initial sample oxide moles, floored at 16 ULPs; "
                        "the rounded remainder is retained in atom-closure accounting"
                    ),
                    "component_exhaustion_floor_mol": _component_exhaustion_floor_mol(
                        math.fsum(run_initial_mol.values())
                    ),
                    "engine_nonconvergence_retry": (
                        "retry the failed interval as two half steps; a second "
                        "failure stops this geometry run with a partial diagnostic"
                    ),
                },
                "notices": tuple(refinement_notices),
                "component_exhausted_by_geometry": geometry_exhaustions,
                "atom_closure_mol_by_geometry": geometry_atom_closure,
                "geometry_refusal_by_geometry": geometry_refusals,
                "run_refusal": geometry_refusals[primary_geometry] or next(
                    (refusal for refusal in geometry_refusals.values() if refusal),
                    None,
                ),
                "prediction_status": (
                    "partial_diagnostic"
                    if any(geometry_refusals.values())
                    else "complete"
                ),
                "trajectory_point_count": len(
                    geometry_trajectories[primary_geometry]
                ),
                "assumption_flags": assumption_flags,
                **(
                    {"trajectory_truncation": primary_truncation}
                    if primary_truncation is not None
                    else {}
                ),
            }
            if geometry_inventory_mol[primary_geometry] is not None:
                provenance["integrated_inventory_mol"] = dict(
                    geometry_inventory_mol[primary_geometry]
                )
            prediction_rows.append(
                _HashimotoResiduePrediction(
                    experiment_id=experiment_id,
                    alpha_arm=alpha_arm,
                    primary_geometry_policy_id=primary_geometry,
                    primary_oxide_wt_pct=dict(geometry_predictions[primary_geometry]),
                    geometry_oxide_wt_pct=geometry_predictions,
                    sensitivity_band_wt_pct=band,
                    initial_inventory_mol=dict(run_initial_mol),
                    primary_inventory_mol=(
                        None
                        if geometry_inventory_mol[primary_geometry] is None
                        else dict(geometry_inventory_mol[primary_geometry])
                    ),
                    trajectory=geometry_trajectories[primary_geometry],
                    provenance=provenance,
                )
            )

    # Keep the predeclared primary first; selection is independent of measured rows.
    prediction_rows.sort(
        key=lambda row: (
            row.alpha_arm != primary_alpha_arm,
            row.experiment_id,
        )
    )
    return tuple(prediction_rows)


_SOSSI_TRACE_PARENTS = {
    "Mn": "MnO",
    "Ti": "TiO2",
    "Gd": "Gd2O3",
    "La": "La2O3",
    "Sc": "Sc2O3",
    "V": "V2O3",
    "Yb": "Yb2O3",
    "Zr": "ZrO2",
}
# 0.10 is a chosen comparability cutoff, not a fitted value: about 3x the
# largest Sossi Table 1 assay RSD (3.4%, Sc), independent of model residuals.
_RESIDUE_INTERVAL_MAX_RELATIVE_WIDTH = 0.10
_SOSSI_GEOMETRIES = (
    "pt_loop_bead_sphere_constant",
    "pt_loop_bead_sphere_shrinking",
    "pt_loop_bead_disk_equivalent_volume",
)
_SOSSI_PRIMARY_GEOMETRY = _SOSSI_GEOMETRIES[0]
_SOSSI_DENSITY_SOURCE = (
    "labelled fallback 2700 kg/m3; density not printed by Sossi; "
    "used to derive the primary bead area and geometry-sensitivity areas"
)


def _sossi_initial_inventory(
    experiment: Mapping[str, Any], starting_trace_ppm: Mapping[str, float]
) -> tuple[dict[str, float], float, float]:
    """Build the 25 mg FCMAS host plus its measured elemental trace additions."""
    sample = experiment.get("sample")
    if not isinstance(sample, Mapping):
        raise ResidueInventoryRefusal("sossi_host_composition_missing")
    printed = sample.get("printed_composition")
    if not isinstance(printed, Mapping):
        raise ResidueInventoryRefusal("sossi_host_composition_missing")
    state = printed.get("state")
    wt_pct = state.get("value") if isinstance(state, Mapping) else None
    if not isinstance(wt_pct, Mapping) or not wt_pct:
        raise ResidueInventoryRefusal("sossi_host_composition_missing")
    mass_kg = _hashimoto_point_value(sample.get("mass_kg", {}))
    if not math.isclose(mass_kg, 25.0e-6, rel_tol=0.0, abs_tol=1.0e-12):
        raise ResidueInventoryRefusal("sossi_sample_mass_invalid")
    # Table 1 gives major oxides as wt% on the stated charge-mass basis. Keep
    # those printed fractions (their rounded total is 99.75%) rather than
    # renormalizing them; the separately reported elemental ppm is converted
    # to trace-oxide formula moles below. Thus oxide-assumption oxygen changes
    # the reconstructed bulk mass, while the elemental trace mass stays fixed.
    inventory = {
        str(oxide): mass_kg * float(value) / 100.0
        / _formula_terms(str(oxide))[1]
        for oxide, value in wt_pct.items()
    }
    for element, parent in _SOSSI_TRACE_PARENTS.items():
        ppm = float(starting_trace_ppm.get(element, math.nan))
        if not math.isfinite(ppm) or ppm <= 0.0:
            raise ResidueInventoryRefusal(
                "starting_component_ppm_missing", f"missing positive {element} starting ppm"
            )
        _, element_molar_mass = _formula_terms(element)
        parent_atoms, _ = _formula_terms(parent)
        atoms_per_formula = parent_atoms.get(element, 0.0)
        if atoms_per_formula <= 0.0:
            raise ResidueInventoryRefusal(
                "trace_oxide_element_missing", f"{parent} does not contain {element}"
            )
        # Source ppm is elemental mass / initial charge mass. Convert that
        # element mass to oxide moles by its stoichiometric count; the added
        # oxygen remains in the inventory used by the activity calculation.
        element_mass_kg = ppm * 1.0e-6 * mass_kg
        parent_moles = element_mass_kg / (element_molar_mass * atoms_per_formula)
        inventory[parent] = inventory.get(parent, 0.0) + parent_moles
    return inventory, mass_kg, math.fsum(
        amount * _formula_terms(oxide)[1] for oxide, amount in inventory.items()
    )


def _sossi_geometry_areas(sample_mass_kg: float) -> dict[str, float]:
    density_kg_m3 = _HASHIMOTO_DENSITY_KG_M3
    volume_m3 = sample_mass_kg / density_kg_m3
    radius_m = (3.0 * volume_m3 / (4.0 * math.pi)) ** (1.0 / 3.0)
    sphere_area = 4.0 * math.pi * radius_m**2
    # The comparison disk has the same bead volume and diameter as its height.
    disk_area = volume_m3 / (2.0 * radius_m)
    return {
        "pt_loop_bead_sphere_constant": sphere_area,
        "pt_loop_bead_sphere_shrinking": sphere_area,
        "pt_loop_bead_disk_equivalent_volume": disk_area,
    }


def _inventory_bulk_and_element_masses_kg(
    inventory_mol: Mapping[str, float],
    buffer_oxygen_exchange_mol: float,
    elements: Sequence[str],
) -> tuple[float, dict[str, float]]:
    """Return the integrated bulk mass and requested elemental masses."""
    total_mass_kg = math.fsum(
        float(amount) * _formula_terms(oxide)[1]
        for oxide, amount in inventory_mol.items()
    ) + min(0.0, buffer_oxygen_exchange_mol) * _formula_terms("O")[1]
    if not math.isfinite(total_mass_kg) or total_mass_kg <= 0.0:
        raise ResidueInventoryRefusal("sossi_residue_mass_invalid")
    element_mass_kg: dict[str, float] = {}
    for element in elements:
        element_moles = math.fsum(
            float(amount) * _formula_terms(oxide)[0].get(element, 0.0)
            for oxide, amount in inventory_mol.items()
        )
        element_mass_kg[element] = element_moles * _formula_terms(element)[1]
    return total_mass_kg, element_mass_kg


_FM_CONCENTRATION_BASES = frozenset({"mass_fraction", "mole_fraction_single_cation_oxide"})


def _printed_fm_definition(located_definition: object | None) -> tuple[str, Mapping[str, Any]]:
    state = getattr(located_definition, "state", None)
    value = getattr(state, "value", None) if getattr(state, "is_value", False) else None
    if not isinstance(value, Mapping):
        raise ResidueInventoryRefusal(
            "fo_definition_unprinted", "missing point_conditions.fm_definition"
        )
    definition = value.get("definition")
    quote = value.get("quote")
    page = value.get("page")
    # The generic point-condition migrator preserves numeric metadata as Decimal.
    if isinstance(page, Decimal) and page.is_finite() and page == page.to_integral_value():
        page = int(page)
    if (
        definition not in {"concentration_retention", "mass_retention"}
        or not isinstance(quote, str)
        or not quote.strip()
        or isinstance(page, bool)
        or not isinstance(page, int)
        or page <= 0
    ):
        raise ResidueInventoryRefusal(
            "fo_definition_unprinted",
            "fm_definition needs a named definition, printed quote, and page",
        )
    if (
        definition == "concentration_retention"
        and value.get("concentration_basis") not in _FM_CONCENTRATION_BASES
    ):
        raise ResidueInventoryRefusal(
            "fm_concentration_basis_unprinted_or_unknown",
            "fm_definition needs a printed concentration_basis",
        )
    return str(definition), value


def _require_element_retention_transport_inputs(inputs: Mapping[str, object]) -> None:
    def has_value(value: object) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, Mapping):
            return bool(value) and all(has_value(item) for item in value.values())
        if isinstance(value, (tuple, list)):
            return bool(value) and all(has_value(item) for item in value)
        kind = getattr(value, "kind", None)
        if getattr(kind, "value", kind) == "unavailable":
            return False
        state = getattr(value, "state", None)
        if state is None and hasattr(value, "is_value"):
            state = value
        if state is not None and hasattr(state, "is_value"):
            return bool(state.is_value) and has_value(state.value)
        return True

    labels = (
        ("duration", "duration_missing", "duration"),
        ("temperature", "temperature_missing", "T"),
        ("fO2", "fO2_missing", "fO2"),
        ("starting_composition", "starting_composition_missing", "starting composition"),
        ("sample_area_or_geometry", "sample_area_or_geometry_missing", "sample area/geometry"),
        ("gas_conditions", "gas_conditions_missing", "gas conditions"),
    )
    for key, reason, label in labels:
        value = inputs.get(key)
        if not has_value(value):
            raise ResidueInventoryRefusal(reason, f"missing {label}")


def _element_retention_ratio_from_inventories(
    initial_inventory_mol: Mapping[str, float],
    final_inventory_mol: Mapping[str, float],
    element: str,
    definition: str,
    *,
    concentration_basis: str | None = None,
    initial_oxygen_exchange_mol: float = 0.0,
    final_oxygen_exchange_mol: float = 0.0,
    initial_bulk_mass_adjustment_kg: float = 0.0,
    final_bulk_mass_adjustment_kg: float = 0.0,
) -> float:
    if definition not in {"concentration_retention", "mass_retention"}:
        raise ResidueInventoryRefusal("fo_definition_unprinted")
    if (
        definition == "concentration_retention"
        and concentration_basis not in _FM_CONCENTRATION_BASES
    ):
        raise ResidueInventoryRefusal("fm_concentration_basis_unprinted_or_unknown")
    if not any(
        float(amount) > 0.0 and _formula_terms(formula)[0].get(element, 0.0) > 0.0
        for formula, amount in initial_inventory_mol.items()
    ):
        raise ResidueInventoryRefusal(
            "element_unavailable", f"integrator does not carry {element}"
        )
    initial_bulk_mass_kg, initial_element_mass_kg = (
        _inventory_bulk_and_element_masses_kg(
            initial_inventory_mol, initial_oxygen_exchange_mol, (element,)
        )
    )
    final_bulk_mass_kg, final_element_mass_kg = (
        _inventory_bulk_and_element_masses_kg(
            final_inventory_mol, final_oxygen_exchange_mol, (element,)
        )
    )
    initial_bulk_mass_kg += initial_bulk_mass_adjustment_kg
    final_bulk_mass_kg += final_bulk_mass_adjustment_kg
    initial_element_mass = initial_element_mass_kg[element]
    final_element_mass = final_element_mass_kg[element]
    if initial_element_mass <= 0.0:
        raise ResidueInventoryRefusal(
            "starting_component_missing", f"no initial {element} in integrated inventory"
        )
    if final_element_mass < 0.0 or not math.isfinite(final_element_mass):
        raise ResidueInventoryRefusal(
            "element_inventory_invalid", f"invalid final {element} inventory"
        )
    mass_retention = final_element_mass / initial_element_mass
    if definition == "mass_retention":
        return mass_retention
    if concentration_basis == "mole_fraction_single_cation_oxide":
        # Norris 2016 Eq. 5.1 (physical p.232 / folio 202) prints
        # X_i = n_i / N, N = sum of single-cation oxide moles. Each oxide
        # contributes its non-oxygen atom count (Al2O3 -> 2 AlO1.5,
        # Na2O -> 2 NaO0.5); oxygen exchanged with the buffer adds no cations.
        # Thus FM = (n_i,f/n_i,0) / (N_f/N_0). The elemental molar mass
        # cancels in n_i,f/n_i,0, so mass_retention supplies that ratio.
        # Units: (mol/mol)/(mol/mol) is dimensionless. Sanity: FeO + MgO,
        # 1 + 1 -> 0.8 + 0.4, gives 0.8/(1.2/2) = 1.333333, whereas
        # mass fractions give 1.219053 (independently pinned in the test).
        cation_totals = [
            math.fsum(
                float(amount) * math.fsum(
                    count for atom, count in _formula_terms(oxide)[0].items()
                    if atom != "O"
                )
                for oxide, amount in inventory.items()
            )
            for inventory in (initial_inventory_mol, final_inventory_mol)
        ]
        if any(not math.isfinite(total) or total <= 0.0 for total in cation_totals):
            raise ResidueInventoryRefusal("residue_cation_inventory_invalid")
        return mass_retention / (cation_totals[1] / cation_totals[0])
    bulk_mass_factor = final_bulk_mass_kg / initial_bulk_mass_kg
    if not math.isfinite(bulk_mass_factor) or bulk_mass_factor <= 0.0:
        raise ResidueInventoryRefusal("residue_bulk_mass_invalid")
    return mass_retention / bulk_mass_factor


def _projected_element_retention_ratio(
    transport_inputs: Mapping[str, object],
    initial_inventory_mol: Mapping[str, float],
    final_inventory_mol: Mapping[str, float],
    element: str,
    definition: str,
    *,
    concentration_basis: str | None = None,
    initial_oxygen_exchange_mol: float = 0.0,
    final_oxygen_exchange_mol: float = 0.0,
    initial_bulk_mass_adjustment_kg: float = 0.0,
    final_bulk_mass_adjustment_kg: float = 0.0,
    nonpositive_detail: str,
) -> float:
    """Project one retention ratio through the shared gate and ratio owner.

    Hashimoto, Knudsen, Sossi and the residue route all call this. A computed
    non-positive ratio is residue_metric_domain, not an unsupported species.
    """

    _require_element_retention_transport_inputs(transport_inputs)
    value = _element_retention_ratio_from_inventories(
        initial_inventory_mol,
        final_inventory_mol,
        element,
        definition,
        concentration_basis=concentration_basis,
        initial_oxygen_exchange_mol=initial_oxygen_exchange_mol,
        final_oxygen_exchange_mol=final_oxygen_exchange_mol,
        initial_bulk_mass_adjustment_kg=initial_bulk_mass_adjustment_kg,
        final_bulk_mass_adjustment_kg=final_bulk_mass_adjustment_kg,
    )
    if not math.isfinite(value) or value <= 0.0:
        raise ResidueInventoryRefusal("residue_metric_domain", nonpositive_detail)
    return value


def _sossi_project_element_ppm(
    inventory_mol: Mapping[str, float],
    buffer_oxygen_exchange_mol: float,
    elements: Sequence[str],
) -> dict[str, float]:
    total_mass_kg, element_mass_kg = _inventory_bulk_and_element_masses_kg(
        inventory_mol, buffer_oxygen_exchange_mol, elements
    )
    return {
        element: element_mass_kg[element] / total_mass_kg * 1.0e6
        for element in elements
    }


def _residue_interval_record(
    point: float, lower: float, upper: float, *, unit: str
) -> dict[str, float | bool | str]:
    """Record a closed prediction interval and whether it can resolve a point."""
    values = (float(point), float(lower), float(upper))
    if any(not math.isfinite(value) for value in values):
        raise ResidueInventoryRefusal("residue_interval_invalid")
    point, lower, upper = values
    if lower < 0.0 or upper < lower or point < lower or point > upper:
        raise ResidueInventoryRefusal("residue_interval_invalid")
    width = upper - lower
    relative_width = width / max(abs(point), 1.0e-300)
    return {
        "point": point,
        "lower": lower,
        "upper": upper,
        "width": width,
        "relative_width": relative_width,
        "max_relative_width": _RESIDUE_INTERVAL_MAX_RELATIVE_WIDTH,
        "comparable": relative_width <= _RESIDUE_INTERVAL_MAX_RELATIVE_WIDTH,
        "unit": unit,
    }


def _predict_sossi_residue_cohort(
    experiments: Sequence[Mapping[str, Any]],
    runtime_catalog: Mapping[str, Any],
    *,
    starting_trace_ppm_by_experiment: Mapping[str, Mapping[str, float]],
    buffered_fO2_log_by_experiment: Mapping[str, float],
    engine: str,
    selected_experiment_ids: frozenset[str] | None = None,
) -> tuple[_SossiResiduePrediction, ...]:
    """Predict Sossi trace-element residues with the shared inventory integrator."""
    if engine not in {"openimcc", "internal-analytical"}:
        raise ResidueInventoryRefusal("sossi_engine_unsupported", engine)
    from simulator.battery.oxygen_balance import _OXYGEN_GAS_ALPHA_SOURCE
    from simulator.condensation import alpha_s
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _openimcc_gas_channels_and_omission_notices,
    )
    from simulator.evaporation import _load_evaporation_alpha_by_species
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    legacy_catalog = vapor_pressure_legacy_view(runtime_catalog)
    catalog_rows = _residue_catalog_rows(legacy_catalog)
    catalog_formulas = {name: str(row["formula"]) for name, row in catalog_rows}
    alpha_specs = _load_evaporation_alpha_by_species(legacy_catalog)
    experiment_ids = {
        str(experiment.get("experiment_id") or "") for experiment in experiments
    }
    if selected_experiment_ids is not None and (
        not selected_experiment_ids
        or "" in experiment_ids
        or not selected_experiment_ids <= experiment_ids
    ):
        raise ResidueInventoryRefusal(
            "sossi_experiment_selection_invalid",
            "selected runs must be a non-empty subset of the supplied experiments",
        )
    engine_binding_identity: dict[str, str] | None = None
    if engine == "openimcc":
        try:
            import openimcc
            from openimcc import load_gas_datapack
            from openimcc.kernel import ImccNonconvergenceError
            from simulator.melt_backend import openimcc_bridge
        except ImportError as exc:
            raise ResidueInventoryRefusal("openimcc_not_importable", str(exc)) from exc
        gas_pack = load_gas_datapack()
        engine_binding_identity = openimcc_bridge.engine_binding_identity(
            openimcc_bridge._load_pack(
                openimcc_bridge.DEFAULT_BACKEND_PACK_NAME
            ),
            gas_pack,
        )
        parent_oxides = set(_SOSSI_TRACE_PARENTS.values())
        for experiment in experiments:
            sample = experiment.get("sample")
            printed = sample.get("printed_composition") if isinstance(sample, Mapping) else None
            state = printed.get("state") if isinstance(printed, Mapping) else None
            host = state.get("value") if isinstance(state, Mapping) else None
            if isinstance(host, Mapping):
                parent_oxides.update(str(oxide) for oxide in host)
        raw_gas_channels, omissions = _openimcc_gas_channels_and_omission_notices(
            tuple(sorted(parent_oxides)), gas_pack
        )
        gas_channels = [
            (str(species), str(reaction[0]), float(reaction[1]), float(reaction[2]))
            for species, reaction in raw_gas_channels
            if str(reaction[0]) in parent_oxides
        ]
    else:
        gas_pack = None
        omissions = ()
        gas_channels = []

    prediction_rows: list[_SossiResiduePrediction] = []
    for experiment in experiments:
        experiment_id = str(experiment.get("experiment_id") or "")
        if not experiment_id:
            raise ResidueInventoryRefusal("sossi_experiment_id_missing")
        if (
            selected_experiment_ids is not None
            and experiment_id not in selected_experiment_ids
        ):
            continue
        schedule = experiment.get("thermal_schedule", {})
        setpoints = schedule.get("setpoints_and_holds", ())
        if not setpoints or not isinstance(setpoints[0], Mapping):
            raise ResidueInventoryRefusal("sossi_temperature_missing")
        temperature_K = _hashimoto_point_value(
            setpoints[0].get("temperature_K", {})
        )
        duration_s = _hashimoto_point_value(
            schedule.get("total_duration_s", {})
        )
        sample = experiment.get("sample") or {}
        total_pressure_Pa = _hashimoto_point_value(
            experiment.get("pressure_environment", {}).get("total_pressure_Pa", {})
        )
        inventory, sample_mass_kg, initial_melt_mass_kg = _sossi_initial_inventory(
            experiment, starting_trace_ppm_by_experiment.get(experiment_id, {})
        )
        try:
            buffered_logp = float(buffered_fO2_log_by_experiment[experiment_id])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ResidueInventoryRefusal("oxygen_condition_missing", experiment_id) from exc
        if not math.isfinite(buffered_logp) or buffered_logp > 0.0:
            raise ResidueInventoryRefusal("oxygen_condition_invalid", experiment_id)

        selected_channels: list[tuple[str, str, float, str]] = []
        for parent in inventory:
            available = [
                item for item in gas_channels if item[1] == parent
            ] if engine == "openimcc" else [
                (str(row.get("formula")), parent, 1.0, 0.0)
                for _name, row in catalog_rows
                if row.get("formula")
                and row.get("parent_oxide") == parent
                and row.get("flux_dormant") is not True
            ]
            for species, channel_parent, _reaction_n, _reaction_o2 in available:
                matches = [
                    (name, row)
                    for name, row in catalog_rows
                    if str(row.get("formula")) == species
                    and row.get("parent_oxide") == channel_parent
                    and row.get("flux_dormant") is not True
                ]
                if not matches:
                    continue
                catalog_name, catalog_row = matches[0]
                alpha_spec = alpha_specs.get(catalog_name)
                if alpha_spec is None:
                    continue
                alpha_context: dict[str, Any] = {"coefficient_spec": alpha_spec}
                try:
                    alpha = float(alpha_s(catalog_name, temperature_K, alpha_context))
                except (TypeError, ValueError, ArithmeticError):
                    continue
                raw_alpha = catalog_row.get("evaporation_alpha")
                source = (
                    str(raw_alpha.get("source") or raw_alpha.get("cite") or catalog_name)
                    if isinstance(raw_alpha, Mapping)
                    else catalog_name
                )
                selected_channels.append((species, parent, alpha, f"{catalog_name}: {source}"))
        # No-channel trace oxides remain in the activity composition and as
        # retained-at-initial terms. Their possible loss enters the interval,
        # not a zero flux or a whole-residue refusal.
        channels = tuple(
            ResidueChannel(species, species, parent, alpha, source)
            for species, parent, alpha, source in selected_channels
        )
        parents_by_species = {
            channel.species: channel.parent_oxide for channel in channels
        }
        missing_elements: list[str] = []
        pressure_cache: dict[tuple[tuple[str, float], ...], Mapping[str, float]] = {}
        pressure_notice_cache: dict[tuple[tuple[str, float], ...], tuple[str, ...]] = {}
        melt_pack_identity: dict[str, str] = {}
        melt_activity_input_policy: dict[str, Any] = {}
        melt_activity_extensions: dict[str, dict[str, Any]] = {}
        if engine == "openimcc":
            from simulator.diagnostic_helpers.binary_pot_battery import (
                _ENGINE_OUTER_TIMEOUT_S,
            )

            pO2_exponents = {
                species: (1.0 if species == "O2" else -reaction_o2 / reaction_parent)
                for species, _parent, reaction_parent, reaction_o2 in gas_channels
            }
            mno_channel_active = any(
                parent == "MnO"
                for _species, parent, _reaction_parent, _reaction_o2 in gas_channels
            )
            def pressure_model_factory(
                trajectory: _ResidueOmissionTrajectory,
            ) -> Callable[..., Mapping[str, float]]:
                def pressure_model(
                    composition: Mapping[str, float], log10_pO2_bar: float
                ) -> Mapping[str, float]:
                    key = tuple(sorted((str(k), float(v)) for k, v in composition.items()))
                    base = pressure_cache.get(key)
                    if base is None:
                        try:
                            activity_composition, activity_input_policy = (
                                openimcc_bridge._cleaned_melt_policy(composition)
                            )
                            melt_activity_input_policy.update(activity_input_policy)
                            timeout_s = _ENGINE_OUTER_TIMEOUT_S["openimcc"]
                            state = _cached_isolated_openimcc_state(
                                activity_composition,
                                temperature_K,
                                timeout_s=timeout_s,
                                allow_extrapolation=True,
                                allow_out_of_envelope=True,
                            )
                        except ImccNonconvergenceError as exc:
                            raise ResidueEngineNonconvergence("openimcc", str(exc)) from exc
                        except TimeoutError as exc:
                            raise ResidueEngineNonconvergence(
                                "openimcc",
                                f"Sossi residue cohort OpenIMCC timeout: {exc}",
                                reason="engine_timeout:openimcc:sossi_residue_cohort",
                            ) from exc
                        gas_parent_oxide_activities = dict(
                            state.parent_oxide_activities
                        )
                        gas_parent_oxides = tuple(state.parent_oxides)
                        if mno_channel_active:
                            from simulator.chemistry.melt_activity import (
                                melt_oxide_activity,
                            )

                            mno_activity = melt_oxide_activity(
                                "MnO", composition, temperature_K=temperature_K
                            )
                            if mno_activity is None:
                                raise ResidueInventoryRefusal(
                                    "melt_activity_unavailable",
                                    "OpenIMCC Mn gas channel needs a caller-supplied MnO activity",
                                )
                            mno_parent_activity = (
                                mno_activity.thermodynamic_parent_activity()
                            )
                            if (
                                not math.isfinite(mno_parent_activity)
                                or mno_parent_activity < 0.0
                            ):
                                raise ResidueInventoryRefusal(
                                    "melt_activity_invalid",
                                    f"MnO activity extension returned {mno_parent_activity!r}",
                                )
                            gas_parent_oxide_activities["MnO"] = mno_parent_activity
                            gas_parent_oxides += ("MnO",)
                            melt_activity_extensions.setdefault(
                                "MnO",
                                {
                                    "reason": (
                                        "MnO is outside the IMCC-SF04 melt-activity domain; "
                                        "the simulator constant-gamma extension supplies the "
                                        "activity required by the new Mn gas channel"
                                    ),
                                    "authority_level": mno_activity.evidence_tier,
                                    "certified_band_K": mno_activity.valid_range_K,
                                    "activity_provenance": mno_activity.provenance(),
                                },
                            )
                        gas_result = openimcc_bridge.evaluate_gas(
                            gas_parent_oxide_activities,
                            temperature_K,
                            1.0,
                            gas_pack,
                            parent_oxides=gas_parent_oxides,
                            allow_extrapolation=True,
                            gas_pack_selection=(
                                openimcc_bridge.DEFAULT_GAS_PACK_SELECTION
                            ),
                        )
                        state_notices = tuple(
                            str(notice)
                            for notice in getattr(state, "notices", ()) or ()
                        )
                        melt_pack_identity.update(
                            {
                                "model_id": str(state.pack_model_id),
                                "datapack_version": str(state.pack_version),
                                "pack_digest": str(state.pack_digest),
                                "openimcc_version": str(state.openimcc_version),
                            }
                        )
                        base = dict(gas_result)
                        pressure_cache[key] = base
                        pressure_notice_cache[key] = state_notices
                    state_notices = pressure_notice_cache.get(key, ())
                    trajectory.engine_notice_texts.update(state_notices)
                    pressures, omitted = _openimcc_residue_pressure_values(
                        base,
                        tuple(parents_by_species.items()),
                        pO2_exponents,
                        log10_pO2_bar,
                        engine_notices=state_notices,
                    )
                    trajectory.record_omissions(omitted, parents_by_species)
                    available = getattr(
                        pressure_model, "engine_available_channels", None
                    )
                    if available is None:
                        pressure_model.engine_available_channels = set(pressures)
                    return {
                        species: pressure
                        for species, pressure in pressures.items()
                        if species not in trajectory.omitted_channels
                    }

                pressure_model.engine = "openimcc"
                pressure_model.engine_available_channels = None
                pressure_model.engine_omitted_channels = trajectory.omitted_channels
                pressure_model.engine_omitted_channels_by_parent = (
                    trajectory.omitted_channels_by_parent
                )
                pressure_model.engine_notice_texts = trajectory.engine_notice_texts
                pressure_model.engine_omitted_first_by_channel = (
                    trajectory.first_by_channel
                )
                pressure_model.engine_omission_notices = trajectory.omission_notices
                pressure_model._residue_omission_trajectory = trajectory
                return pressure_model
        else:
            from simulator.diagnostic_helpers.binary_pot_battery import (
                PO2_COMMANDED,
                Po2Request,
                internal_analytical_residue_vapor_pressure,
                _new_internal_analytical_core,
            )

            def pressure_model_factory(
                trajectory: _ResidueOmissionTrajectory,
            ) -> Callable[..., Mapping[str, float]]:
                analytical_core = _new_internal_analytical_core()

                def pressure_model(
                    composition: Mapping[str, float], log10_pO2_bar: float
                ) -> Mapping[str, float]:
                    response = internal_analytical_residue_vapor_pressure(
                        core=analytical_core,
                        temperature_C=temperature_K - 273.15,
                        pressure_bar=total_pressure_Pa / PA_PER_BAR,
                        composition_kg=None,
                        composition_mol=composition,
                        fO2_log=log10_pO2_bar,
                        po2_request=Po2Request(
                            mode=PO2_COMMANDED,
                            po2_bar=10.0**log10_pO2_bar,
                        ),
                        include_diagnostic_shadows=False,
                    )
                    pressures = _residue_pressures_by_formula(
                        response.vapor_pressures_Pa, catalog_formulas
                    )
                    _translate_recorded_pressure_omissions(
                        pressures, response, set(parents_by_species),
                        trajectory.below_threshold_flux_omission_notices, {},
                        trajectory.noticed_pressure_omissions,
                        catalog_formulas=catalog_formulas, origin=_SOSSI_PRESSURE_ORIGIN,
                    )
                    return pressures

                pressure_model._residue_omission_trajectory = trajectory
                return pressure_model

        support_trajectory = _ResidueOmissionTrajectory()
        pressure_model = pressure_model_factory(support_trajectory)

        try:
            pressure_model._residue_step_context = {"step": 1, "time_s": 0.0}
            initial_pressures = pressure_model(inventory, buffered_logp)
            _record_openimcc_residue_omissions(pressure_model)
        except ResidueEngineNonconvergence as exc:
            prediction_rows.append(
                _SossiResiduePrediction(
                    experiment_id=experiment_id,
                    primary_element_ppm={},
                    geometry_element_ppm={},
                    sensitivity_band_ppm={},
                    channel_missing_elements=tuple(missing_elements),
                    provenance={
                        "source_id": _SOSSI_SOURCE_ID,
                        "experiment_id": experiment_id,
                        "engine": engine,
                        "run_refusal": {
                            **exc.as_record(),
                            "cohort": "sossi_residue_cohort",
                        },
                    },
                )
            )
            continue

        def omission_provenance(
            trajectory: _ResidueOmissionTrajectory,
        ) -> tuple[
            dict[str, tuple[str, ...]], str | None, dict[str, dict[str, object]]
        ]:
            grouped = {
                str(parent): tuple(sorted(species))
                for parent, species in trajectory.omitted_channels_by_parent.items()
                if parent is not None and species
            }
            first_omitted = {
                str(species): dict(record)
                for species, record in trajectory.first_by_channel.items()
            }
            notice = (
                _openimcc_residue_omission_reason(
                    tuple(trajectory.omitted_channels),
                    tuple(sorted(trajectory.engine_notice_texts)),
                    first_omitted,
                    engine=engine,
                )
                if trajectory.omitted_channels
                else None
            )
            return grouped, notice, first_omitted

        pressure_species = {
            species
            for species, pressure in initial_pressures.items()
            if math.isfinite(float(pressure)) and float(pressure) >= 0.0
        }
        if engine == "internal-analytical":
            missing = parents_by_species.keys() - pressure_species
            support_trajectory.record_omissions(missing, parents_by_species)
            for species in missing:
                support_trajectory.first_by_channel[species] = {"step": 1, "time_s": 0.0}
        # Configuration precedes the support probe, even for absent pressures.
        configured_parents = {channel.parent_oxide for channel in channels}
        channels = tuple(
            channel for channel in channels if channel.species in pressure_species
        )
        missing_parent_oxides = set(inventory) - configured_parents
        missing_elements = [
            element
            for element, parent in _SOSSI_TRACE_PARENTS.items()
            if parent in missing_parent_oxides
        ]
        tracked_elements = tuple(_SOSSI_TRACE_PARENTS)
        initial_melt_mass_kg = math.fsum(
            amount * _formula_terms(oxide)[1]
            for oxide, amount in inventory.items()
        )
        liquid_rows_used = (
            _hashimoto_liquid_row_provenance(
                gas_pack,
                tuple(
                    (channel.species, (str(channel.parent_oxide), 1.0, 0.0))
                    for channel in channels
                ),
                temperature_K,
            )
            if engine == "openimcc"
            else ()
        )

        areas = _sossi_geometry_areas(sample_mass_kg)
        steps = min(
            _HASHIMOTO_N_CAP,
            max(8, math.ceil(duration_s / float(_SECONDS_PER_MINUTE))),
        )
        geometry_predictions: dict[str, dict[str, float]] = {}
        geometry_inventory_mol: dict[str, dict[str, float]] = {}
        geometry_evaporated_mol: dict[str, dict[str, float]] = {}
        geometry_buffer_exchange: dict[str, float] = {}
        geometry_refinement: dict[str, dict[str, Any]] = {}
        accepted_trajectory_by_geometry: dict[
            str, _ResidueOmissionTrajectory
        ] = {}
        run_refusal: ResidueEngineNonconvergence | None = None
        for geometry in _SOSSI_GEOMETRIES:
            steps = min(
                _HASHIMOTO_N_CAP,
                max(8, math.ceil(duration_s / float(_SECONDS_PER_MINUTE))),
            )
            previous: dict[str, float] | None = None
            accepted: dict[str, float] = {}
            tried: list[int] = []
            differences: list[float] = []
            buffer_exchange = 0.0
            while True:
                # Each refinement inherits the support omissions independently.
                pass_trajectory = deepcopy(support_trajectory)
                pressure_model = pressure_model_factory(pass_trajectory)
                current_inventory = dict(inventory)
                evaporated_mol: defaultdict[str, float] = defaultdict(float)
                buffer_exchange = 0.0
                initial_total_mass = initial_melt_mass_kg
                dt = duration_s / steps
                for _step in range(steps if channels else 0):
                    current_mass = math.fsum(
                        amount * _formula_terms(oxide)[1]
                        for oxide, amount in current_inventory.items()
                    ) + min(0.0, buffer_exchange) * _formula_terms("O")[1]
                    if geometry == "pt_loop_bead_sphere_shrinking":
                        area = _self_similar_area_m2(
                            areas[geometry], current_mass, initial_total_mass
                        )
                    else:
                        area = areas[geometry]
                    try:
                        pressure_model._residue_step_context = {
                            "step": _step + 1,
                            "time_s": _step * dt,
                        }
                        step_result = integrate_residue_inventory(
                            current_inventory,
                            channels,
                            pressure_model,
                            temperature_K=temperature_K,
                            duration_s=dt,
                            area_evolution_m2=(area,),
                            buffered_fO2_log=buffered_logp,
                        )
                    except ResidueEngineNonconvergence as exc:
                        run_refusal = exc
                        break
                    current_inventory = dict(step_result.residue_mol)
                    buffer_exchange += step_result.buffer_oxygen_exchange_mol
                    for species, amount in getattr(
                        step_result, "evaporated_mol", {}
                    ).items():
                        evaporated_mol[str(species)] += float(amount)
                if run_refusal is not None:
                    break
                accepted = _sossi_project_element_ppm(
                    current_inventory, buffer_exchange, tracked_elements
                )
                if not channels:
                    break
                tried.append(steps)
                if previous is not None:
                    difference = max(
                        abs(math.log10(accepted[element] / previous[element]))
                        for element in tracked_elements
                        if accepted[element] > 0.0 and previous[element] > 0.0
                    )
                    differences.append(difference)
                    if difference < 0.05:
                        break
                if steps >= _HASHIMOTO_N_CAP:
                    break
                previous = accepted
                steps = min(_HASHIMOTO_N_CAP, steps * 2)
            if run_refusal is not None:
                break
            accepted_trajectory_by_geometry[geometry] = pass_trajectory
            geometry_predictions[geometry] = accepted
            geometry_inventory_mol[geometry] = dict(current_inventory)
            geometry_evaporated_mol[geometry] = dict(evaporated_mol)
            geometry_buffer_exchange[geometry] = buffer_exchange
            if not tried:
                continue
            geometry_refinement[geometry] = {
                "steps_tried": tried,
                "max_difference_dex": differences,
                "status": (
                    "converged"
                    if differences and differences[-1] < 0.05
                    else "unconverged_at_cap"
                ),
            }

        if run_refusal is not None:
            prediction_rows.append(
                _SossiResiduePrediction(
                    experiment_id=experiment_id,
                    primary_element_ppm={},
                    geometry_element_ppm=geometry_predictions,
                    sensitivity_band_ppm={},
                    channel_missing_elements=tuple(missing_elements),
                    provenance={
                        "source_id": _SOSSI_SOURCE_ID,
                        "experiment_id": experiment_id,
                        "engine": engine,
                        "run_refusal": {
                            **run_refusal.as_record(),
                            "cohort": "sossi_residue_cohort",
                        },
                    },
                )
            )
            continue

        omission_provenance_by_geometry = {
            geometry: omission_provenance(trajectory)
            for geometry, trajectory in accepted_trajectory_by_geometry.items()
        }
        (
            omitted_channels_by_parent,
            engine_omission_notice,
            engine_omitted_first_by_channel,
        ) = omission_provenance_by_geometry[_SOSSI_PRIMARY_GEOMETRY]
        primary_trajectory = accepted_trajectory_by_geometry[
            _SOSSI_PRIMARY_GEOMETRY
        ]
        primary_truncation = _residue_trajectory_truncation_record(
            primary_trajectory
        )
        below_threshold_flux_notices_by_geometry = (
            _below_threshold_flux_notice_records_by_geometry(
                accepted_trajectory_by_geometry
            )
        )
        bands = {
            element: (
                min(row[element] for row in geometry_predictions.values()),
                max(row[element] for row in geometry_predictions.values()),
            )
            for element in tracked_elements
        }
        primary_inventory = geometry_inventory_mol[_SOSSI_PRIMARY_GEOMETRY]
        primary_buffer_exchange = geometry_buffer_exchange[_SOSSI_PRIMARY_GEOMETRY]
        primary_mass_kg, primary_element_masses_kg = (
            _inventory_bulk_and_element_masses_kg(
                primary_inventory, primary_buffer_exchange, tracked_elements
            )
        )
        not_modelled_by_element: dict[str, dict[str, float | str]] = {}
        initial_moles = math.fsum(inventory.values())
        not_modelled_oxides = {
            oxide: {
                "initial_mol": inventory[oxide],
                "initial_mass_kg": inventory[oxide] * _formula_terms(oxide)[1],
                "initial_wt_pct": (
                    100.0
                    * inventory[oxide]
                    * _formula_terms(oxide)[1]
                    / initial_melt_mass_kg
                ),
                "initial_mol_pct": 100.0 * inventory[oxide] / initial_moles,
                "reason": "no_evaporation_channel_for_parent_oxide",
                "retention_default": "retained_at_initial_mass",
                "activity_effect": (
                    "second_order_response_to_unknown_retention_not_modelled"
                ),
            }
            for oxide in sorted(missing_parent_oxides)
            if inventory[oxide] > 0.0
        }
        not_modelled_mass_kg = math.fsum(
            float(row["initial_mass_kg"])
            for row in not_modelled_oxides.values()
        )
        for element in missing_elements:
            parent = _SOSSI_TRACE_PARENTS[element]
            element_mass_kg = (
                float(starting_trace_ppm_by_experiment[experiment_id][element])
                * 1.0e-6
                * sample_mass_kg
            )
            not_modelled_by_element[element] = {
                "oxide": parent,
                **not_modelled_oxides[parent],
                "initial_element_mass_kg": element_mass_kg,
            }
        modelled_mass_at_zero_retention_kg = primary_mass_kg - not_modelled_mass_kg
        if configured_parents and modelled_mass_at_zero_retention_kg <= 0.0:
            raise ResidueInventoryRefusal("sossi_residue_mass_invalid")
        element_ppm_intervals: dict[str, dict[str, float | bool | str]] = {}
        primary_element_ppm = dict(geometry_predictions[_SOSSI_PRIMARY_GEOMETRY])
        for element in tracked_elements:
            if _SOSSI_TRACE_PARENTS[element] in omitted_channels_by_parent:
                # A lower bound on total loss cannot certify a ppm interval.
                continue
            point = primary_element_ppm[element]
            if element in missing_elements:
                parent = _SOSSI_TRACE_PARENTS[element]
                parent_mass_kg = float(not_modelled_oxides[parent]["initial_mass_kg"])
                element_mass_kg = float(
                    not_modelled_by_element[element]["initial_element_mass_kg"]
                )
                upper = max(
                    point,
                    element_mass_kg / (modelled_mass_at_zero_retention_kg + parent_mass_kg)
                    * 1.0e6,
                )
                lower = 0.0
            else:
                element_mass_kg = primary_element_masses_kg[element]
                lower = point
                upper = element_mass_kg / modelled_mass_at_zero_retention_kg * 1.0e6
            interval = _residue_interval_record(
                point, min(lower, upper), max(lower, upper), unit="ppm"
            )
            if element in missing_elements:
                interval["comparable"] = False
            element_ppm_intervals[element] = interval
        trace_oxide_assumptions = {
            element: {
                "oxide": parent,
                "flag": "trace_oxide_valence_default",
                "basis": "source reports elemental ppm; oxide form is an inventory assumption",
            }
            for element, parent in _SOSSI_TRACE_PARENTS.items()
            if element not in {"Mn", "Ti"}
        }
        printed_composition = sample.get("printed_composition", {})
        prediction_rows.append(
            _SossiResiduePrediction(
                experiment_id=experiment_id,
                primary_element_ppm=dict(geometry_predictions[_SOSSI_PRIMARY_GEOMETRY]),
                geometry_element_ppm=geometry_predictions,
                sensitivity_band_ppm=bands,
                channel_missing_elements=tuple(missing_elements),
                provenance={
                    "source_id": _SOSSI_SOURCE_ID,
                    "experiment_id": experiment_id,
                    "engine": engine,
                    "sample_mass_kg": sample_mass_kg,
                    "total_pressure_Pa": total_pressure_Pa,
                    "temperature_K": temperature_K,
                    "duration_s": duration_s,
                    "buffered_fO2_log": buffered_logp,
                    "buffered_boundary": "printed log10 fO2; reservoir oxygen exchange included",
                    "buffer_oxygen_exchange_mol_by_geometry": geometry_buffer_exchange,
                    "host_composition_wt_pct": dict(
                        printed_composition.get("state", {}).get("value", {})
                    ),
                    "host_composition_source": printed_composition.get("locator"),
                    "apparatus_source": (experiment.get("apparatus") or {}).get(
                        "cell_material_and_liner", {}
                    ).get("locator"),
                    "geometry_model_note": (
                        "Pt wire-loop bead from the printed apparatus; spherical bead, "
                        "shrinking sphere, and equal-volume disk are declared sensitivity assumptions"
                    ),
                    "starting_trace_ppm": dict(
                        starting_trace_ppm_by_experiment.get(experiment_id, {})
                    ),
                    "starting_trace_basis": "Table 1 measured elemental ppm by mass applied to the printed 25 mg charge basis",
                    "geometry_policy_id": _SOSSI_PRIMARY_GEOMETRY,
                    "geometry_areas_m2": areas,
                    "integrated_inventory_mol": primary_inventory,
                    "initial_inventory_mol": dict(inventory),
                    "evaporated_inventory_mol": geometry_evaporated_mol[
                        _SOSSI_PRIMARY_GEOMETRY
                    ],
                    "area_m2_initial_by_geometry": areas,
                    "area_evolution_by_geometry": {
                        _SOSSI_GEOMETRIES[0]: "constant sphere area",
                        _SOSSI_GEOMETRIES[1]: "sphere area scales with remaining mass to 2/3",
                        _SOSSI_GEOMETRIES[2]: "constant equal-volume disk area",
                    },
                    "density_kg_m3": _HASHIMOTO_DENSITY_KG_M3,
                    "density_source": _SOSSI_DENSITY_SOURCE,
                    "alpha_arm": "alpha_runtime_catalog",
                    "alpha_by_channel": [
                        {
                            "species": channel.species,
                            "parent_oxide": channel.parent_oxide,
                            "alpha_value": channel.alpha,
                            "alpha_assumed": True,
                            "alpha_source": channel.alpha_source,
                        }
                        for channel in channels
                    ],
                    "geometry_sensitivity_band_ppm": bands,
                    "integration": geometry_refinement,
                    "gas_channel_omissions": omissions,
                    "channel_missing_elements": tuple(missing_elements),
                    "not_modelled": not_modelled_by_element,
                    "not_modelled_oxides": not_modelled_oxides,
                    "not_modelled_initial_mass_kg": not_modelled_mass_kg,
                    "not_modelled_initial_wt_pct": (
                        100.0 * not_modelled_mass_kg / initial_melt_mass_kg
                    ),
                    "not_modelled_initial_mol_pct": (
                        100.0
                        * math.fsum(
                            inventory[oxide]
                            for oxide in missing_parent_oxides
                        )
                        / initial_moles
                    ),
                    "element_ppm_intervals": element_ppm_intervals,
                    "trace_oxide_assumptions": trace_oxide_assumptions,
                    **(
                        {"trajectory_truncation": primary_truncation}
                        if primary_truncation is not None
                        else {}
                    ),
                    **(
                        {
                            "engine_omitted_channels_by_parent": omitted_channels_by_parent,
                            "engine_omitted_first_by_channel": engine_omitted_first_by_channel,
                            "engine_notice_texts": tuple(sorted(
                                primary_trajectory.engine_notice_texts
                            )),
                            "engine_omitted_channels_by_parent_by_geometry": {
                                geometry: detail[0]
                                for geometry, detail in omission_provenance_by_geometry.items()
                            },
                            "engine_omitted_first_by_channel_by_geometry": {
                                geometry: detail[2]
                                for geometry, detail in omission_provenance_by_geometry.items()
                            },
                            "engine_notice_texts_by_geometry": {
                                geometry: tuple(sorted(trajectory.engine_notice_texts))
                                for geometry, trajectory in accepted_trajectory_by_geometry.items()
                            },
                        }
                        if _residue_any_trajectory_omitted(
                            accepted_trajectory_by_geometry
                        )
                        else {}
                    ),
                    **(
                        {
                            "below_threshold_flux_notices_by_geometry": (
                                below_threshold_flux_notices_by_geometry
                            )
                        } if below_threshold_flux_notices_by_geometry else {}
                    ),
                    **(
                        {"engine_omission_notice": engine_omission_notice}
                        if engine_omission_notice is not None
                        else {}
                    ),
                    **(
                        {"engine_binding_identity": engine_binding_identity}
                        if engine_binding_identity is not None
                        else {}
                    ),
                    "liquid_rows_used": liquid_rows_used,
                    "melt_pack_identity": dict(melt_pack_identity),
                    **(
                        {"melt_activity_input_policy": dict(melt_activity_input_policy)}
                        if melt_activity_input_policy
                        else {}
                    ),
                    **(
                        {"melt_activity_extensions": dict(melt_activity_extensions)}
                        if melt_activity_extensions
                        else {}
                    ),
                    "assumption_flags": {
                        "pt_wire_loop_bead_geometry_assumed": True,
                        "density_fallback_2700_kg_m3": True,
                        "bc_open_furnace_langmuir_limit_diagnostic": True,
                    },
                },
            )
        )
    return tuple(prediction_rows)


# OpenIMCC can be called on a charge that also carries Cr2O3 and MnO.
# Those two are the only oxides held out of the activity call. Na2O, K2O,
# Rb2O and Fe2O3 are not held: alkalis are the evaporating species, and
# positive Fe2O3 is the kernel's ferric refusal. Do not fold Fe2O3 onto FeO.
#
# Derivation, Neuman fused-bead cation fractions at 2073.15 K and IW-1,
# catalog liquid-oxide Antoine, Raoultian activity:
#   Na 4.2e5 Pa, K 6.8e5 Pa, Cr 7.0e-3 Pa, Mn 0.15 Pa.
#   Fe metal psat at a_Fe=1 is 127 Pa and is an upper bound, not the melt
#   pressure. Cr is about 8 orders below Na; Mn is about 6 orders below Na
#   and about 3 orders below that Fe ceiling. At 1600 K, inside the Na fit
#   band 1405-1600 K, Cr is 2.6e-7 Pa against Na 2.4e4 Pa. A gamma_NaO0.5
#   of 1e-3 still leaves Na about 3 orders above Mn. The 10 s residue assay
#   does not separately prove conservation. The vapor-pressure ratio does.
#   Rb has no analytical vapor-pressure row. OpenIMCC has gas stoichiometry
#   for Rb but no Rb2O activity, so a positive Rb2O stays on the charge and
#   the engine refuses. A missing NaO, KO or Rb channel is not set to 0.
#   Not openimcc_bridge._OPENIMCC_CRMN_RELAXED_OXIDES: that set only exempts
#   the same names from the cleaned-melt 1 wt% drop gate. This path keeps
#   the mass and does not call that projection.
_NEGLIGIBLE_OPENIMCC_SPECTATORS = frozenset({"Cr2O3", "MnO"})
RESIDUE_SPECTATOR_FLAG_PREFIX = "residue_spectator:"


def _certified_openimcc_parent_oxides() -> frozenset[str]:
    from simulator.melt_backend.openimcc_bridge import OPENIMCC_PARENT_OXIDES

    return frozenset(OPENIMCC_PARENT_OXIDES)


def _certified_openimcc_parent_band() -> str:
    return ",".join(sorted(_certified_openimcc_parent_oxides()))


def _partition_openimcc_residue_composition(
    composition: Mapping[str, float],
) -> tuple[Mapping[str, float], dict[str, float]]:
    """Hold Cr2O3 and MnO when they are the only oxides outside the basis.

    Premise: the IMCC-SF04 parent basis is the certified composition domain.
    The kernel raises on any other component, and the activity basis must
    match the parent-mole sum, so a held oxide cannot be diluted inside the
    call. Cr2O3 and MnO at the printed Neuman weights have catalog partial
    pressures orders of magnitude below Na, K and Fe, so holding them does
    not invent a zero for a major flux. Any other positive oxide outside
    the basis, including Rb2O and Fe2O3, is returned on the original mapping
    so the engine's own refusal still fires.

    Effect on the other components: the activity call sees
    x_i = n_i / sum(n_domain), larger than the true melt fraction by
    1 / (1 - x_spectator). Reported residue wt% still divides by the total
    mass, so the held mass is kept and not renormalised away.

    Limiting case: no non-parent key returns the same composition object.
    A non-positive extra key is omitted and the engine composition equals
    the in-domain charge, with no flag. x_spectator -> 0 recovers that call.
    """

    certified = _certified_openimcc_parent_oxides()
    has_extra = False
    spectators: dict[str, float] = {}
    for oxide, amount in composition.items():
        name = str(oxide)
        if name in certified:
            continue
        has_extra = True
        if float(amount) > 0.0:
            if name not in _NEGLIGIBLE_OPENIMCC_SPECTATORS:
                return composition, {}
            spectators[name] = float(amount)
    if not has_extra:
        return composition, {}
    domain = {
        str(oxide): amount
        for oxide, amount in composition.items()
        if str(oxide) in certified and float(amount) > 0.0
    }
    return domain, spectators


def _format_residue_spectator_flag(
    spectator_wt_pct: Mapping[str, float],
) -> str:
    amounts = ",".join(
        f"{oxide}={float(spectator_wt_pct[oxide]):.6g} wt%"
        for oxide in sorted(spectator_wt_pct)
    )
    return (
        f"{RESIDUE_SPECTATOR_FLAG_PREFIX} authority=extrapolated; "
        f"certified_band={_certified_openimcc_parent_band()}; "
        f"spectators={amounts}; "
        "evaporation_negligible_next_to=Na,K,Fe; "
        "held in the residue mass because the oxide is outside the "
        "IMCC-SF04 parent basis and its catalog partial pressure at the "
        "printed weight percent is orders of magnitude below Na, K and Fe; "
        "the analytical catalog still has a gas channel, so this is not a "
        "missing-channel zero; "
        "activity mole fractions use only the parent-basis sum, so each "
        "in-domain x_i exceeds the true melt fraction by 1/(1-x_spectator); "
        "x_spectator->0 recovers the in-domain call; "
        "spectator mass stays in the residue and is not renormalised away"
    )


def _residue_spectator_flag(
    composition: Mapping[str, float],
    spectators: Mapping[str, float],
    gas_channels: Sequence[tuple[str, Sequence[Any]]],
) -> str:
    # The channel list stays in the signature so the caller passes the
    # selected gases. The flag does not re-decide which of them evaporate.
    del gas_channels
    projected = _hashimoto_project_oxide_wt_pct(
        {
            str(oxide): float(amount)
            for oxide, amount in composition.items()
            if float(amount) > 0.0
        }
    )
    spectator_wt = {
        oxide: projected[oxide]
        for oxide in sorted(spectators)
        if oxide in projected
    }
    return _format_residue_spectator_flag(spectator_wt)


def residue_extension_notice_fields(flag: str) -> tuple[str, str] | None:
    """Return (certified_band, authority token) for a residue spectator flag.

    The scorer translates these two tokens into a notice. It does not decide
    which oxide is held.
    """

    if not flag.startswith(RESIDUE_SPECTATOR_FLAG_PREFIX):
        return None
    band = ""
    authority = ""
    for part in flag.split(";"):
        piece = part.strip()
        if piece.startswith(RESIDUE_SPECTATOR_FLAG_PREFIX):
            piece = piece.split(":", 1)[1].strip()
        if piece.startswith("certified_band="):
            band = piece.split("=", 1)[1].strip()
        elif piece.startswith("authority="):
            authority = piece.split("=", 1)[1].strip()
    if not band or not authority:
        return None
    return band, authority
