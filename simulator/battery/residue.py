"""Mol-native Langmuir and Knudsen inventory integration for residues."""

from __future__ import annotations

import atexit
import json
import math
import multiprocessing
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from multiprocessing.util import Finalize
from pathlib import Path
from typing import Any, NamedTuple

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
    StatedDefault, Value, nominal_pressure_pa,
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
_TACHIBANA_BALANCE_PRECISION_RELATION = (
    "tachibana_2002_balance_precision_mass_loss_fraction_uncertainty"
)
_TACHIBANA_BALANCE_PRECISION_PARAMETER = "microbalance_precision_mg"
_OXYGEN_CHANNELS = frozenset({"O", "O2"})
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
class _DurationResolution:
    seconds: float | None
    source: str
    endpoint_low_s: float | None = None
    endpoint_high_s: float | None = None
    flag: str | None = None
    locator: object | None = None
    stated_default: StatedDefault | None = None

    def __iter__(self):
        # Keep the helper's established ``seconds, source`` unpacking contract.
        yield self.seconds
        yield self.source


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
    # Printed total-pressure interval. The point above is the geometric
    # mean. Both endpoints stay so the caller can price the band.
    pressure_endpoint_low_Pa: float | None = None
    pressure_endpoint_high_Pa: float | None = None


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
    pressure_model: Any
    engine_floor_inversion_diagnostics: dict[str, dict[str, object]]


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
    if require_oxygen_channels and not _OXYGEN_CHANNELS.intersection(seen):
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
) -> dict[str, float]:
    """Run the authoritative HKL provider at the solved channel pressures."""
    parent_channels = [term for term in terms if term.parent_moles_per_product > 0.0]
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
                    float(pressures_Pa.get(term.source.species, 0.0)), background_pressure_Pa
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
        rates.update((diagnostic.get("below_threshold_evaporation_flux") or {}).get("fluxes_kg_hr") or {})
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
    terms = _channel_terms(
        channels, require_oxygen_channels=buffered_logp is None
    )
    term_by_species = {term.source.species: term for term in terms}
    dt_s = duration / len(areas)
    evaporated: defaultdict[str, float] = defaultdict(float)
    trajectory: list[ResidueTrajectoryPoint] = []
    elapsed_s = 0.0
    pO2_steps: list[float | None] = []
    bracket_boundary_steps: list[OxygenBalanceBracketBoundary | None] = []
    buffer_oxygen_exchange_mol = 0.0

    def capture_step() -> None:
        nonlocal elapsed_s
        # Premise: each area sample advances one equal-duration interval.
        # Algebra: elapsed = elapsed + duration / number_of_intervals.
        # Unit check: s + s = s. Limiting case: one interval ends at duration.
        elapsed_s += dt_s
        trajectory.append(
            ResidueTrajectoryPoint(
                elapsed_s=elapsed_s,
                temperature_K=temperature,
                residue_mol=dict(inventory),
                evaporated_mol=dict(evaporated),
                buffer_oxygen_exchange_mol=buffer_oxygen_exchange_mol,
            )
        )

    # Supplied channels define the supported pressure bundle. Root metadata
    # uses formula atom counts, matching R1a's (nO_gas - nO_parent) balance.
    for area_m2 in areas:
        active_parent_terms = [
            term
            for term in terms
            if term.parent_moles_per_product > 0.0
            and term.source.alpha > 0.0
            and inventory.get(term.source.parent_oxide or "", 0.0) > 0.0
        ]
        if not active_parent_terms:
            pO2_steps.append(None)
            bracket_boundary_steps.append(None)
            capture_step()
            continue

        def pressure_at(log10_pO2_bar: float) -> Mapping[str, float]:
            engine_inventory = {
                species: amount
                for species, amount in inventory.items()
                if amount > 0.0
            }
            return pressure_model(engine_inventory, float(log10_pO2_bar))

        def accepted_pressure_evaluation(log10_pO2_bar: float) -> None:
            accepted_callback = getattr(
                pressure_model, "_on_accepted_evaluation", None
            )
            if callable(accepted_callback):
                accepted_callback(float(log10_pO2_bar))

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
                # No positive parent pressure is the zero-flux limit, not a
                # fabricated zero oxygen root. Other missing roots remain typed.
                low_pressure = pressure_at(-15.0)
                if not any(
                    float(low_pressure.get(term.source.species, 0.0) or 0.0) > 0.0
                    for term in active_parent_terms
                ):
                    pO2_steps.append(None)
                    bracket_boundary_steps.append(None)
                    capture_step()
                    continue
                raise ResidueInventoryRefusal(
                    "residue_oxygen_balance_failed", str(exc)
                ) from exc
            pO2_steps.append(balance.pO2_bar)
            bracket_boundary_steps.append(balance.bracket_boundary)
            pressures = balance.pressures_Pa
        else:
            pressures = pressure_at(buffered_logp)
            for term in terms:
                if term.source.species not in pressures:
                    raise ResidueInventoryRefusal(
                        "channel_missing", f"no buffered pressure for {term.source.species}"
                    )
                pressure = float(pressures[term.source.species])
                if not math.isfinite(pressure) or pressure < 0.0:
                    raise ResidueInventoryRefusal(
                        "residue_buffered_pressure_invalid",
                        f"invalid pressure for {term.source.species!r}",
                    )
            pO2_steps.append(10.0**buffered_logp)
            bracket_boundary_steps.append(None)

        requested_rates_kg_s = _finite_step_fluxes(
            terms,
            inventory,
            temperature_K=temperature,
            area_m2=area_m2,
            pressures_Pa=pressures,
            background_pressure_Pa=background_pressure_Pa,
            carrier_pressure_Pa=carrier_pressure_Pa,
            carrier_gas=carrier_gas,
            gas_film_length_m=gas_film_length_m,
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
    return ResidueInventoryResult(
        residue_mol=dict(inventory),
        evaporated_mol=dict(evaporated),
        trajectory=tuple(trajectory),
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
    snapshots: Mapping[float, "KnudsenResidueSnapshot"] | None = None


@dataclass(frozen=True)
class KnudsenResidueSnapshot:
    residue_mol: Mapping[str, float]
    evaporated_mol: Mapping[str, float]
    retained_oxygen_atoms_mol: float
    atom_closure_mol: Mapping[str, float]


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
    capture_mass_loss_fractions: Sequence[float] = (),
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
    # Hertz-Knudsen-Langmuir flux is J_i = alpha_i * P_i,eq / sqrt(2*pi*M_i*R*T).
    # Orifice effusion has the same P_i/sqrt(M_i) weighting: the shared
    # sqrt(2*pi*R*T), Clausing factor and orifice area cancel once the
    # integral is taken in cumulative mass-loss fraction. Only the relative
    # alpha_i, P_i and M_i set the composition path. alpha=1 leaves the
    # pressure bits unchanged (1.0 * x == x for finite x).
    if not near_saturated:
        raise ResidueInventoryRefusal("knudsen_near_saturation_invalid")
    try:
        target = float(measured_mass_loss_fraction)
    except (TypeError, ValueError) as exc:
        raise ResidueInventoryRefusal("measured_mass_loss_fraction_missing_or_invalid") from exc
    if not math.isfinite(target) or not 0.0 <= target < 1.0:
        raise ResidueInventoryRefusal("measured_mass_loss_fraction_missing_or_invalid")
    try:
        capture_targets = tuple(sorted({float(value) for value in capture_mass_loss_fractions}))
    except (TypeError, ValueError) as exc:
        raise ResidueInventoryRefusal(
            "measured_mass_loss_fraction_missing_or_invalid"
        ) from exc
    if any(
        not math.isfinite(value) or value < 0.0 or value > target
        for value in capture_targets
    ):
        raise ResidueInventoryRefusal(
            "measured_mass_loss_fraction_missing_or_invalid"
        )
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
    terms = _channel_terms(channels)
    if any(
        not math.isfinite(float(term.source.alpha))
        or not 0.0 < float(term.source.alpha) <= 1.0
        for term in terms
    ):
        raise ResidueInventoryRefusal("knudsen_equilibrium_channels_required")
    from scipy.integrate import solve_ivp
    from simulator.chemistry.langmuir_knudsen import (
        knudsen_effusion_relative_weight,
    )

    parents = tuple(inventory)
    gases = tuple(term.source.species for term in terms)
    oxygen_index = len(parents)
    gas_offset = oxygen_index + 1
    state = [inventory[k] for k in parents] + [initial_atoms.get("O", 0.0)] + [0.0] * len(gases)
    pO2_steps: list[float] = []
    snapshots: dict[float, KnudsenResidueSnapshot] = {}
    xi = 0.0
    previous_endpoint, previous_temperature = 0.0, path[0][1]
    # Segmented captures carry error across stops. The tighter tolerances
    # performed well empirically on this corpus, without a proven error bound.
    # The UY comparison has six disputed high-loss MnO rows and 53 low-loss
    # row-specific misses under the same 10x ladder-versus-strict criterion.
    absolute_tolerance = (1e-13 if capture_targets else 1e-12) * math.fsum(inventory.values())

    def snapshot_from_state(amounts) -> KnudsenResidueSnapshot:
        snapshot_inventory = dict(zip(parents, amounts[:oxygen_index]))
        snapshot_oxygen = float(amounts[oxygen_index])
        snapshot_evaporated = dict(zip(gases, amounts[gas_offset:]))
        snapshot_atoms = _atom_totals(snapshot_inventory, snapshot_evaporated)
        snapshot_atoms["O"] = snapshot_oxygen + _atom_totals(
            {}, snapshot_evaporated
        ).get("O", 0.0)
        return KnudsenResidueSnapshot(
            dict(snapshot_inventory),
            dict(snapshot_evaporated),
            snapshot_oxygen,
            _residue_atom_closure(initial_atoms, snapshot_atoms),
        )

    if 0.0 in capture_targets:
        snapshots[0.0] = snapshot_from_state(state)
    for (endpoint, temperature), logp in zip(path, source_fO2_log_by_interval):
        if logp is not None and (not math.isfinite(logp) or logp > 0.0):
            raise ResidueInventoryRefusal("oxygen_condition_invalid")
        stop = min(target, endpoint)

        def derivative(extent, amounts):
            # Adaptive solver trial stages may cross an exhaustion event. Only
            # nonnegative, active inventories enter the shared pressure path.
            current = {k: max(0.0, float(v)) for k, v in zip(parents, amounts)}
            active = {k: v for k, v in current.items() if v > 0.0}
            current_temperature = temperature
            if linear_temperature:
                fraction = (extent - previous_endpoint) / (endpoint - previous_endpoint)
                current_temperature = previous_temperature + fraction * (temperature - previous_temperature)

            def pressure_at(p):
                return pressure_model(active, p, current_temperature)

            if logp is None:
                try:
                    balance = _residue_oxygen_balance(terms, current, pressure_at, current_temperature)
                except ResidueInventoryRefusal:
                    raise
                except ValueError as exc:
                    raise ResidueInventoryRefusal("residue_oxygen_balance_failed", str(exc)) from exc
                pressures = balance.pressures_Pa
                pO2_steps.append(balance.pO2_bar)
            else:
                pressures = pressure_at(logp)
                pO2_steps.append(10.0**logp)
            rates = {}
            for term in terms:
                species = term.source.species
                if not term.is_active(current):
                    rates[species] = 0.0
                    continue
                if species not in pressures:
                    raise ResidueInventoryRefusal("channel_missing", species)
                pressure = float(pressures[species])
                if not math.isfinite(pressure) or pressure < 0.0:
                    raise ResidueInventoryRefusal("residue_pressure_invalid", species)
                rates[species] = knudsen_effusion_relative_weight(
                    pressure, term.molar_mass_kg_mol, term.source.alpha,
                )
            denominator = math.fsum(term.molar_mass_kg_mol * rates[term.source.species] for term in terms)
            if not math.isfinite(denominator) or denominator <= 0.0:
                raise ResidueInventoryRefusal("knudsen_extent_unreachable")
            products = {k: m0 * q / denominator for k, q in rates.items()}
            parent_draw: defaultdict[str, float] = defaultdict(float)
            oxygen_draw = 0.0
            for term in terms:
                rate = products[term.source.species]
                if term.source.parent_oxide is not None:
                    parent_draw[term.source.parent_oxide] += rate * term.parent_moles_per_product
                oxygen_draw += rate * term.atom_counts.get("O", 0.0)
            if amounts[oxygen_index] == 0.0 and oxygen_draw > 0.0:
                raise ResidueInventoryRefusal("knudsen_near_saturation_oxygen_exhausted", "oxygen absent from the weighed charge")
            return ([-parent_draw[k] for k in parents] + [-oxygen_draw]
                    + [products[k] for k in gases])

        capture_stops = tuple(
            capture_target
            for capture_target in capture_targets
            if xi < capture_target < stop
        )
        segment_stops = (*capture_stops, stop)
        for segment_stop in segment_stops:
            while xi < segment_stop:
                event_indices = [i for i, k in enumerate(parents)
                                 if state[i] > 0.0 and any(term.source.parent_oxide == k for term in terms)]
                if state[oxygen_index] > 0.0:
                    event_indices.append(oxygen_index)
                events = []
                for index in event_indices:
                    def exhausted(extent, amounts, index=index):
                        return amounts[index]
                    exhausted.terminal = True
                    exhausted.direction = -1
                    events.append(exhausted)
                solution = solve_ivp(
                    derivative, (xi, segment_stop), state, method="DOP853", events=events,
                    rtol=1e-9 if capture_targets else 1e-8,
                    atol=absolute_tolerance,
                )
                if not solution.success:
                    raise ResidueInventoryRefusal("knudsen_extent_nonconvergence", solution.message)
                state = [float(v) for v in solution.y[:, -1]]
                xi = float(solution.t[-1])
                for index, hits in zip(event_indices, solution.t_events):
                    if len(hits):
                        if index == oxygen_index and xi < segment_stop:
                            raise ResidueInventoryRefusal(
                                "knudsen_near_saturation_oxygen_exhausted",
                                "source-conditioned effusion requires more oxygen than the weighed charge contains",
                            )
                        state[index] = 0.0
                if any(v < -absolute_tolerance for v in state):
                    raise ResidueInventoryRefusal("knudsen_inventory_negative")
                state = [max(0.0, v) for v in state]
            if segment_stop in capture_targets:
                snapshots[segment_stop] = snapshot_from_state(state)
                capture = getattr(pressure_model, "on_capture", None)
                if capture is not None:
                    capture(segment_stop, snapshots[segment_stop])
        previous_endpoint, previous_temperature = endpoint, temperature
        if xi >= target:
            break
    final = snapshot_from_state(state)
    if set(snapshots) != set(capture_targets):
        raise ResidueInventoryRefusal(
            "printed_temperature_path_missing_or_invalid",
            "trajectory did not reach every requested loss coordinate",
        )
    return KnudsenResidueResult(
        final.residue_mol,
        final.evaporated_mol,
        final.retained_oxygen_atoms_mol,
        final.atom_closure_mol,
        tuple(pO2_steps),
        snapshots or None,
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


def _translate_recorded_pressure_omissions(
    pressures: dict[str, float],
    response: object,
    required: set[str],
    notices: list[Any],
    records_out: dict[str, dict[str, Any]],
    noticed: set[str],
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
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _OxygenBalanceRefusal,
        _gas_formula_for_oxygen_balance,
    )

    for key, record in omissions.items():
        proof = _omission_proof(record)
        if proof is None or not isinstance(record, Mapping):
            continue
        if str(record.get("species")) != str(key):
            continue
        try:
            formula = _gas_formula_for_oxygen_balance(key)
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
                origin="Knudsen residue pressure adapter",
            )
        )


def _append_omission_notices(notices: list[Any], callbacks: Mapping[Any, Any]) -> None:
    for callback in callbacks.values():
        for notice in getattr(callback, "below_threshold_omission_notices", ()):
            if notice not in notices:
                notices.append(notice)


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
    refused_components: frozenset[str] | None = None,
) -> Callable[[Mapping[str, float], float], Mapping[str, float]]:
    """Build the engine pressure closure shared by the residue cohorts."""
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
            _carried_ferric_fold_notice,
        )
        from simulator.melt_backend import openimcc_bridge
        from simulator.melt_backend.openimcc_bridge import (
            ISOLATED_OPENIMCC_CACHEABLE_ERRORS,
        )

        pressure_state_cache: dict[
            tuple[tuple[str, float], ...], Mapping[str, float]
        ] = {}
        # Frozen on the first out-of-domain inventory so later steps, whose
        # in-domain moles have moved, do not mint a second wt% flag.
        frozen_spectator_flag: list[str] = []
        frozen_omission_flag: list[str] = []
        frozen_ferric_fold_notices: list[dict[str, object]] = []
        # None means this closure has not asked the pinned engine yet.
        # A frozenset, including an empty one, is that engine's answer.
        known_refusal: list[frozenset[str] | None] = [refused_components]

        def pressure_model(
            inventory: Mapping[str, float], log10_pO2_bar: float
        ) -> Mapping[str, float]:
            key = tuple(
                sorted((str(oxide), float(amount)) for oxide, amount in inventory.items())
            )
            base_pressure_bar = pressure_state_cache.get(key)
            if base_pressure_bar is None:
                current_composition = {
                    oxide: amount for oxide, amount in key if amount > 0.0
                }
                # Vacuum free evaporation, 2000 °C, total P ~1e-3 Pa.
                # Holzheid IW (feo_iw_log10_fO2_bar) at 2273.15 K is
                # -5.989 log10(fO2/bar). pO2 cannot exceed the total, so
                # log10(fO2/bar) <= -8, which is IW-2.01. Kress91
                # (kress91_fe3_over_sigma_fe, Ulyanov charge, that T and
                # 1e-8 bar) gives Fe3+/ΣFe = 1.50e-2 at the ceiling and
                # 2.50e-3 at 1e-4 of the total. 2000 °C is the REF-053
                # confirmed extrapolation band, not the 1200–1630 °C
                # calibration band. Equilibrium ferric iron is negligible
                # next to the printed Fe3+/ΣFe of the charge, so the melt
                # is ferrous at t=0+. fold_ferric_to_feot owns the mole
                # fold. Do not retype it.
                #
                # predict_knudsen_residue_composition folds the OpenIMCC
                # inventory with this same owner before integration. This
                # call stays so a bypass of that inventory fold still
                # refuses raw Fe2O3. Fe2O3 -> 2 FeO + 1/2 O2 releases
                # M(O)/M(Fe2O3) = 15.999/159.687 = 0.10019 of the Fe2O3
                # mass. That released mass is the inventory difference.
                # It is counted inside the printed loss: the integrator
                # sees xi = (x - o) / (1 - o), and the returned anchor
                # stays the printed loss. Scored FeO is FeOt, total iron
                # as FeO, which is how Ulyanov prints residue iron.
                # Yakovlev prints residue iron as Fe2O3 only, total Fe as
                # Fe2O3. Compare that paper on its own basis by dividing
                # FeOt by the fold owner's weight factor. Its series-wide
                # duration is a range; the duration owner supplies the
                # geometric-mean point and endpoint band without assigning
                # a duration to either temperature row.
                # Its 15.35 wt% Fe2O3 would release 1.538 wt% oxygen, and
                # there is no anchor to credit.
                folded_composition, fold_notices = (
                    openimcc_bridge.fold_ferric_to_feot(current_composition)
                )
                if fold_notices and not frozen_ferric_fold_notices:
                    frozen_ferric_fold_notices.extend(
                        _carried_ferric_fold_notice(row) for row in fold_notices
                    )
                # Same object when every positive oxide is in the parent basis,
                # so an in-domain charge keeps today's cache key and floats.
                # The fold runs first. A ferrous charge is still that object.
                # A raw Fe2O3 left by a bypass of the fold is still the blocker.
                if known_refusal[0] is None:
                    known_refusal[0] = _pinned_openimcc_refused_components(
                        folded_composition, temperature_K=temperature_K
                    )
                engine_composition, spectators, omitted = (
                    _partition_openimcc_residue_composition(
                        folded_composition, refused=known_refusal[0]
                    )
                )
                if omitted:
                    # The starting omitted wt% is the disclosed fraction.
                    # Freeze it before the call so a later ferric refusal
                    # still carries it. Do not mint a second flag after
                    # the supported moles have moved.
                    if not frozen_omission_flag:
                        frozen_omission_flag.append(
                            _unsupported_component_omitted_flag(
                                current_composition, omitted
                            )
                        )
                    engine_flags.add(frozen_omission_flag[0])
                if not engine_composition and (spectators or omitted):
                    raise ResidueInventoryRefusal(
                        "initial_composition_invalid",
                        "no oxide inside the IMCC-SF04 parent basis",
                    )
                if spectators:
                    if not frozen_spectator_flag:
                        frozen_spectator_flag.append(
                            _residue_spectator_flag(
                                current_composition, spectators, gas_channels
                            )
                        )
                    engine_flags.add(frozen_spectator_flag[0])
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
                except IsolatedOpenImccWorkerError as exc:
                    # Names the pinned engine refused are already out of
                    # this call. Ferric iron is folded onto FeOt before the
                    # partition. A bypass of that fold, an unknown component,
                    # or a refusal that names nothing in this composition
                    # is outside the call. The bridge already names that
                    # refusal. Leaving the worker error uncaught aborts the
                    # whole score instead of the row.
                    code = ISOLATED_OPENIMCC_CACHEABLE_ERRORS.get(exc.error_name)
                    if code is None:
                        raise
                    raise ResidueInventoryRefusal(code, exc.detail) from exc
                except TimeoutError as exc:
                    raise ResidueEngineNonconvergence(
                        "openimcc",
                        f"{caller} OpenIMCC timeout: {exc}",
                        reason=f"engine_timeout:openimcc:{caller.lower().replace(' ', '_')}",
                    ) from exc
                engine_flags.update(str(flag) for flag in state.flags)
                if state.extrapolated:
                    engine_flags.add("openimcc_extrapolated")
                engine_metadata.update(
                    {
                        "model_id": state.pack_model_id,
                        "datapack_version": state.pack_version,
                        "pack_digest": state.pack_digest,
                        "openimcc_version": state.openimcc_version,
                    }
                )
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
                pressure_state_cache[key] = base_pressure_bar
            pO2_bar = 10.0**float(log10_pO2_bar)
            return {
                str(species): (
                    float(base_pressure_bar.get(species, 0.0))
                    * pO2_bar ** pressure_exponents[str(species)]
                    * PA_PER_BAR
                )
                for species, _reaction in gas_channels
            }

        pressure_model.ferric_fold_notices = frozen_ferric_fold_notices
        return pressure_model

    if engine == "internal-analytical":
        from simulator.diagnostic_helpers.binary_pot_battery import (
            PO2_COMMANDED,
            Po2Request,
            _InternalAnalyticalInputRefusal,
            _OxygenBalanceRefusal,
            _gas_formula_for_oxygen_balance,
            internal_analytical_residue_vapor_pressure,
            _new_internal_analytical_core,
        )
        from simulator.chemistry.offgas_fo2 import OffgasFO2Unavailable, _oxygen_atom_partial_pressure_bar
        from simulator.vapour_rail.nasa_cea import NasaCeaError

        analytical_core = _new_internal_analytical_core()
        accepted_diagnostics_by_logp: dict[
            float, tuple[dict[str, object], ...]
        ] = {}

        def accept_pressure_diagnostics(log10_pO2_bar: float) -> None:
            if floor_inversion_diagnostics is None:
                return
            for diagnostic in accepted_diagnostics_by_logp.get(log10_pO2_bar, ()):
                floor_inversion_diagnostics.setdefault(
                    str(diagnostic["species"]), diagnostic
                )

        omission_notices: list[Any] = []
        omission_records: dict[str, dict[str, Any]] = {}
        noticed_omissions: set[str] = set()
        frozen_internal_omission_flag: list[str] = []
        def pressure_model(
            inventory: Mapping[str, float], log10_pO2_bar: float
        ) -> Mapping[str, float]:
            from simulator.battery.composition import partition_engine_components

            engine_inventory, omitted = partition_engine_components(
                inventory,
                engine_components=tuple(analytical_core.species_formula_registry),
            )
            if omitted:
                if not frozen_internal_omission_flag:
                    frozen_internal_omission_flag.append(
                        _unsupported_component_omitted_flag(
                            inventory, dict(omitted)
                        )
                    )
                engine_flags.add(frozen_internal_omission_flag[0])
            if not engine_inventory:
                raise ResidueInventoryRefusal(
                    "initial_composition_invalid",
                    "no oxide inside the internal-analytical formula registry",
                )
            try:
                response = internal_analytical_residue_vapor_pressure(
                    core=analytical_core,
                    temperature_C=temperature_K - 273.15,
                    pressure_bar=total_pressure_Pa / PA_PER_BAR,
                    composition_kg=None,
                    composition_mol={name: float(mol) for name, mol in engine_inventory},
                    fO2_log=log10_pO2_bar,
                    po2_request=Po2Request(
                        mode=PO2_COMMANDED,
                        po2_bar=10.0**float(log10_pO2_bar),
                    ),
                    include_diagnostic_shadows=False,
                )
            except _InternalAnalyticalInputRefusal as exc:
                raise ResidueInventoryRefusal(exc.code, str(exc)) from exc
            pressures: dict[str, float] = {}
            for channel, pressure in response.vapor_pressures_Pa.items():
                try:
                    formula = _gas_formula_for_oxygen_balance(channel)
                except _OxygenBalanceRefusal as exc:
                    raise ResidueInventoryRefusal(exc.reason_code, str(exc)) from exc
                if formula in pressures:
                    raise ResidueInventoryRefusal("residue_pressure_channels_ambiguous", formula)
                pressures[formula] = float(pressure)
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

        if floor_inversion_diagnostics is not None:
            pressure_model._on_accepted_evaluation = accept_pressure_diagnostics
        pressure_model.below_threshold_omission_notices = omission_notices
        pressure_model.below_threshold_omission_records = omission_records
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


def _geometric_mean_duration_s(low_s: Decimal, high_s: Decimal) -> Decimal:
    """Choose the midpoint on a multiplicative (log-time) range.

    A geometric midpoint gives equal multiplicative distance to both ends of
    a scale-spanning printed duration range. With other inputs fixed, Langmuir
    integration advances each species inventory monotonically downward with
    elapsed time and total mass loss monotonically upward, so duration endpoint
    bands are exact for those quantities. A normalized oxide wt% can be
    nonmonotone as species evaporate at different rates, so its two-endpoint
    band is not guaranteed to bound an interior extremum.
    """

    if (
        low_s <= 0
        or high_s <= 0
        or not low_s.is_finite()
        or not high_s.is_finite()
    ):
        raise ValueError("geometric mean requires two positive finite durations")
    return (low_s * high_s).sqrt()


def _duration_interval_seconds(
    located: object | None,
    *,
    scale_to_seconds: Decimal = Decimal(1),
) -> tuple[Decimal, Decimal] | None:
    state = getattr(located, "state", None)
    if state is None or not getattr(state, "is_value", False):
        return None
    value = getattr(state, "value", None)
    if not isinstance(value, Value) or value.kind is not ValueKind.INTERVAL:
        return None
    low = value.interval_low
    high = value.interval_high
    if low is None or high is None:
        raise ResidueInventoryRefusal(
            "duration_not_stated", "printed duration interval lacks endpoints"
        )
    low_s = low * scale_to_seconds
    high_s = high * scale_to_seconds
    if (
        not low_s.is_finite()
        or not high_s.is_finite()
        or low_s <= 0
        or high_s <= 0
        or high_s < low_s
    ):
        raise ResidueInventoryRefusal(
            "duration_not_stated",
            "printed duration interval must be positive and ordered",
        )
    return low_s, high_s


def _duration_seconds_with_source(
    experiment: object | None, observation: object | None
) -> _DurationResolution:
    """Resolve a located duration point or the midpoint and endpoints of a range."""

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

    def resolve_interval(
        field: str,
        located: object,
        interval: tuple[Decimal, Decimal],
    ) -> _DurationResolution:
        low_s, high_s = interval
        mean_s = _geometric_mean_duration_s(low_s, high_s)
        source = source_label(field, located)
        locator = getattr(located, "locator", None)
        locator_span = ", ".join(
            f"{name}={value}"
            for name in ("source_path", "page", "published_page", "line_range")
            if (value := getattr(locator, name, None)) is not None
        )
        flag = (
            "duration_default_from_printed_range: "
            f"low_s={low_s}; high_s={high_s}; geometric_mean_s={mean_s}; "
            "basis=midpoint of log duration; "
            f"pin={source}; locator={locator_span or 'unlocated'}"
        )
        return _DurationResolution(
            float(mean_s), source, float(low_s), float(high_s), flag,
            locator,
            StatedDefault(
                axis="duration_s",
                assumed_value=str(mean_s),
                original_reason="duration_not_stated",
                basis="midpoint of log duration",
            ),
        )

    schedule = getattr(experiment, "thermal_schedule", None)
    experiment_duration = (
        None if schedule is None else getattr(schedule, "total_duration_s", None)
    )
    experiment_duration_s = _located_point(experiment_duration)
    if experiment_duration_s is not None:
        markova_schedule = _markova_mass_loss_schedule_for_experiment(experiment)
        if markova_schedule is not None:
            return _DurationResolution(
                experiment_duration_s,
                source_label(
                    "scoring_preset.markova_1984_step_schedule",
                    getattr(markova_schedule[0], "method", None),
                ),
                locator=getattr(experiment_duration, "locator", None),
            )
        return _DurationResolution(
            experiment_duration_s,
            source_label("experiment.thermal_schedule.total_duration_s", experiment_duration),
            locator=getattr(experiment_duration, "locator", None),
        )
    interval_candidates: list[tuple[str, object, Decimal]] = []
    if experiment_duration is not None:
        interval_candidates.append((
            "experiment.thermal_schedule.total_duration_s",
            experiment_duration,
            Decimal(1),
        ))

    # An unknown located duration_s/duration_h keeps its label when no
    # later clock is a positive number. A later printed zero is the same
    # absence and must not rename the Zhang zero-duration pin.
    fallback: _DurationResolution | None = None
    point_conditions = getattr(observation, "point_conditions", None)
    if isinstance(point_conditions, Mapping):
        # Zhang's printed Time min. is stored as seconds in the extract:
        # 1 min × 60 s/min = 60 s (for example, 15 min = 900 s).
        for field in ("duration_s", "duration_h"):
            located = point_conditions.get(field)
            if located is None or getattr(located, "locator", None) is None:
                continue
            duration = _printed_finite_number(located)
            scale_to_seconds = (
                Decimal(str(_SECONDS_PER_HOUR))
                if field == "duration_h"
                else Decimal(1)
            )
            interval_candidates.append((
                f"point_conditions.{field}", located, scale_to_seconds
            ))
            note = getattr(getattr(located, "locator", None), "note", None)
            label = source_label(f"point_conditions.{field}", located)
            if field == "duration_h" and isinstance(note, str) and (
                "each printed temperature step" in note
            ):
                # Markova's 15 min is one step in a cumulative series, not a
                # whole-run hold; the paper does not print the step count/total.
                if fallback is None:
                    fallback = _DurationResolution(
                        None, label, locator=getattr(located, "locator", None)
                    )
                continue
            if field == "duration_h" and duration is not None:
                # 1 h × 3600 s/h = 3600 s; reuse the battery's seconds-per-hour constant.
                duration *= _SECONDS_PER_HOUR
            if duration is None:
                if fallback is None:
                    fallback = _DurationResolution(
                        None, label, locator=getattr(located, "locator", None)
                    )
                continue
            return _DurationResolution(
                duration, label, locator=getattr(located, "locator", None)
            )

        for field in ("time_min", "duration_min"):
            located = point_conditions.get(field)
            if located is None or getattr(located, "locator", None) is None:
                continue
            interval_candidates.append((
                f"point_conditions.{field}", located, Decimal(60)
            ))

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
    if later is None and observation is not None:
        later = admit_later(_v1_minute_duration(observation))
    if later is not None:
        return _DurationResolution(later[0], later[1])
    for field, located, scale_to_seconds in interval_candidates:
        interval = _duration_interval_seconds(
            located, scale_to_seconds=scale_to_seconds
        )
        if interval is not None:
            return resolve_interval(field, located, interval)
    if fallback is not None:
        return fallback
    return _DurationResolution(None, "no located experiment or row duration")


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


def _mass_loss_transport(
    decision: _MassLossMethodDecision,
    experiment: object,
    observation: object,
    source: Mapping[str, Any],
    *,
    sample_mass_kg: float,
    area_default: Mapping[str, object] | None,
) -> tuple[float | None, str | None]:
    """Resolve the length and density disclosure together for scoring and integration."""
    if (
        decision.regime == "gas_film"
        and decision.carrier_pressure_Pa is not None
        and decision.carrier_pressure_Pa > 0.0
    ):
        return _mass_loss_gas_film_length_m(
            experiment, observation, source,
            sample_mass_kg=sample_mass_kg, area_default=area_default,
        )
    return None, None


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
    selected_pressures = {}
    inventory_caps = {}
    for term, channel in zip(terms, oxygen_channels):
        if (term.source.parent_oxide is None or not channel.active
                or (channel.species not in unsourced and not include_sourced)):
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
    )) for term in terms)
    rates = _finite_step_fluxes(
        bound_terms, inventory, temperature_K=temperature_K, area_m2=area_m2,
        pressures_Pa=selected_pressures, include_below_threshold=True,
        carrier_pressure_Pa=carrier_pressure_Pa,
        carrier_gas=carrier_gas,
        gas_film_length_m=gas_film_length_m,
    )
    bounds = {
        term.source.species: rates.get(term.source.species, 0.0)
        * duration_s * term.oxide_per_product_kg
        for term in terms if term.source.species in selected_pressures
    }
    bounds.update(inventory_caps)
    return bounds, {"pO2_low_bar": low, "pO2_high_bar": high,
                    "inventory_capped_channels": sorted(inventory_caps)}

_LOSS_INDEXED_ROUTES = (
    "knudsen",
    "vacuum_free_evaporation",
    "refuse",
    "not_loss_indexed",
)
_MASS_LOSS_ID_TOKEN = "::mass_loss_fraction"
_NON_VACUUM_GAS_FILM = "loss_indexed_non_vacuum_gas_film"


@dataclass(frozen=True)
class LossIndexedResidueDecision:
    """One loss-indexed route. Callers switch on ``route`` and do not re-decide."""

    route: str
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.route not in _LOSS_INDEXED_ROUTES:
            raise ValueError(f"unknown loss-indexed route {self.route!r}")


@dataclass(frozen=True)
class _LossIndexedExtent:
    path: list[tuple[float, float]]
    target: float
    anchors: dict[float, tuple[float, object]]
    figure_read: bool
    anchor_uncertainty: dict[str, object] | None


def _loss_sibling_key(observation_id: str) -> str:
    """Drop the migrator's mass-loss token so a single-oxide child matches.

    The residue id is ``{series}::T=…:h=…``. The sibling loss id inserts
    ``::mass_loss_fraction`` before that suffix. Stripping the token once
    recovers the residue id when the row hash is the same. Multi-oxide
    hashes differ; those series stay on the temperature path.
    """

    if _MASS_LOSS_ID_TOKEN in observation_id:
        return observation_id.replace(_MASS_LOSS_ID_TOKEN, "", 1)
    return observation_id


def _row_is_figure_read(row: object) -> bool:
    from simulator.battery.enums import EvidenceClass

    evidence = getattr(getattr(row, "evidence", None), "class_", None)
    if evidence is None or not getattr(evidence, "is_value", False):
        return False
    return evidence.value in {
        EvidenceClass.FIGURE_ONLY,
        EvidenceClass.AUTHOR_ESTIMATE,
    }


def _anchor_uncertainty_record(row: object) -> dict[str, object] | None:
    uncertainty = getattr(row, "uncertainty", None)
    kind = getattr(uncertainty, "kind", None)
    if kind is None or getattr(kind, "value", kind) == "none":
        return None
    value = getattr(uncertainty, "value", None)
    return {
        "kind": getattr(kind, "value", str(kind)),
        "verbatim": getattr(uncertainty, "verbatim", None),
        "value": None if value is None else str(value),
        "basis": getattr(uncertainty, "basis", None),
    }


def _anchor_candidates(reference, rows, evidence_values: frozenset) -> list[tuple[float, float, object]]:
    """Admitted loss points for one evidence set. Validate loss only on the selected path."""

    from simulator.battery.enums import AdmissionStatus, Quantity, ValueKind
    from simulator.battery.identity import quantity_token

    found: list[tuple[float, float, object]] = []
    for row in rows:
        if (
            row.experiment_id != reference.experiment_id
            or row.source_id != reference.source_id
            or quantity_token(row.identity) is not Quantity.MASS_LOSS_FRACTION
            or row.engine is not None
            or row.admission.status is not AdmissionStatus.ADMITTED
            or row.locator is None
            or not row.evidence.class_.is_value
            or row.evidence.class_.value not in evidence_values
            or row.value.kind is not ValueKind.POINT
            or row.value.point is None
        ):
            continue
        temperature = row.identity.temperature_K
        if temperature is None or not temperature.is_value:
            continue
        t, x = float(temperature.value), float(row.value.point)
        if not math.isfinite(t) or t <= 0.0:
            raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")
        found.append((t, x, row))
    return found


def _validate_printed_loss(loss: float) -> None:
    # Zero describes the start. Only positive targets require integration.
    if not 0.0 <= loss < 1.0:
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")


def _extent_from_temperature_map(reference, rows, candidates, *, figure_read: bool) -> _LossIndexedExtent:
    """Temperature-keyed path. Two losses at one T stay ambiguous.

    This is the Markova path. A single-temperature series does not use it.
    """

    from simulator.battery.enums import AdmissionStatus, Quantity
    from simulator.battery.identity import quantity_token

    anchors: dict[float, tuple[float, object]] = {}
    for t, x, row in candidates:
        _validate_printed_loss(x)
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
        and row.engine is None
        and row.admission.status is AdmissionStatus.ADMITTED
        and row.identity.temperature_K is not None
        and row.identity.temperature_K.is_value
        and 0.0 < float(row.identity.temperature_K.value) <= target_temperature
        and float(row.identity.temperature_K.value) not in anchors
        for row in rows
    ):
        raise ResidueInventoryRefusal(
            "printed_temperature_path_missing_or_invalid",
            "a printed temperature has no measured mass-loss coordinate",
        )
    path = [(x, t) for t, (x, row) in sorted(anchors.items()) if t <= target_temperature]
    target = anchors[target_temperature][0]
    if not path or any(b[0] <= a[0] for a, b in zip(path, path[1:])):
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")
    target_row = anchors[target_temperature][1]
    is_figure = figure_read or _row_is_figure_read(target_row)
    return _LossIndexedExtent(
        path,
        target,
        anchors,
        is_figure,
        _anchor_uncertainty_record(target_row) if is_figure else None,
    )


def _isothermal_loss_extent(reference, rows, pool: list[tuple[float, float, object]]) -> _LossIndexedExtent:
    """One step from zero to this row's own sibling loss.

    A series at one temperature cannot key the loss by temperature: every
    row would share the first loss, or two losses would be called ambiguous.
    """

    from simulator.battery.enums import AdmissionStatus, Quantity
    from simulator.battery.identity import quantity_token

    temperature = reference.identity.temperature_K
    if temperature is None or not temperature.is_value:
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")
    target_temperature = float(temperature.value)
    if not math.isfinite(target_temperature) or target_temperature <= 0.0:
        raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid")
    at_temperature = [item for item in pool if item[0] == target_temperature]
    if not at_temperature:
        raise ResidueInventoryRefusal("measured_mass_loss_fraction_missing_or_invalid")
    if any(
        row.experiment_id == reference.experiment_id
        and row.source_id == reference.source_id
        and quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and row.engine is None
        and row.admission.status is AdmissionStatus.ADMITTED
        and row.identity.temperature_K is not None
        and row.identity.temperature_K.is_value
        and 0.0 < float(row.identity.temperature_K.value) <= target_temperature
        and float(row.identity.temperature_K.value) != target_temperature
        for row in rows
    ):
        raise ResidueInventoryRefusal(
            "printed_temperature_path_missing_or_invalid",
            "a printed temperature has no measured mass-loss coordinate",
        )
    key = _loss_sibling_key(str(reference.observation_id))
    matched = [
        item for item in at_temperature
        if _loss_sibling_key(str(item[2].observation_id)) == key
    ]
    if len(matched) > 1:
        if len({item[1] for item in matched}) != 1:
            raise ResidueInventoryRefusal("measured_mass_loss_fraction_ambiguous")
        chosen = matched[0]
    elif len(matched) == 1:
        chosen = matched[0]
    elif len(at_temperature) == 1:
        chosen = at_temperature[0]
    else:
        raise ResidueInventoryRefusal("measured_mass_loss_fraction_ambiguous")
    t, x, row = chosen
    _validate_printed_loss(x)
    is_figure = _row_is_figure_read(row)
    return _LossIndexedExtent(
        [(x, t)],
        x,
        {t: (x, row)},
        is_figure,
        _anchor_uncertainty_record(row) if is_figure else None,
    )


def _select_loss_indexed_extent(reference, rows) -> _LossIndexedExtent:
    """Measured multi-T stays temperature-keyed. One T uses the row's own loss."""

    from simulator.battery.enums import MEASURED_EVIDENCE, EvidenceClass

    rows = tuple(rows)
    measured = _anchor_candidates(reference, rows, MEASURED_EVIDENCE)
    measured_temperatures = {t for t, _x, _row in measured}
    if len(measured_temperatures) > 1:
        return _extent_from_temperature_map(
            reference, rows, measured, figure_read=False,
        )
    figure_evidence = frozenset({
        EvidenceClass.FIGURE_ONLY,
        EvidenceClass.AUTHOR_ESTIMATE,
    })
    figure = _anchor_candidates(reference, rows, figure_evidence)
    pool = [*measured, *figure]
    temperatures = {t for t, _x, _row in pool}
    if len(temperatures) > 1 and measured_temperatures:
        return _extent_from_temperature_map(
            reference, rows, measured, figure_read=False,
        )
    if len(temperatures) > 1:
        return _extent_from_temperature_map(
            reference, rows, pool, figure_read=True,
        )
    if len(temperatures) == 1:
        return _isothermal_loss_extent(reference, rows, pool)
    raise ResidueInventoryRefusal("measured_mass_loss_fraction_missing_or_invalid")


def _isothermal_loss_series_targets(reference, observations) -> tuple[float, ...]:
    """Loss coordinates that share one printed temperature and source condition."""

    from simulator.battery.enums import MEASURED_EVIDENCE, EvidenceClass

    temperature = getattr(getattr(reference.identity, "temperature_K", None), "value", None)
    if temperature is None or not getattr(
        getattr(reference.identity, "temperature_K", None), "is_value", False
    ):
        return ()
    target_temperature = float(temperature)
    measured = _anchor_candidates(reference, observations, MEASURED_EVIDENCE)
    figure = _anchor_candidates(
        reference,
        observations,
        frozenset({EvidenceClass.FIGURE_ONLY, EvidenceClass.AUTHOR_ESTIMATE}),
    )
    anchors = [*measured, *figure]
    if not anchors or {item[0] for item in anchors} != {target_temperature}:
        return ()
    for row in observations:
        if (
            row.experiment_id != reference.experiment_id
            or row.source_id != reference.source_id
        ):
            continue
        identity_pressure = getattr(row.identity, "fO2_Pa", None)
        if _located_point(identity_pressure) is not None:
            return ()
        conditions = getattr(row, "point_conditions", None)
        if not isinstance(conditions, Mapping):
            continue
        if any(
            _located_point(value) is not None
            for name, value in conditions.items()
            if any(token in str(name).lower() for token in ("fo2", "oxygen", "pressure"))
        ):
            return ()
    targets = tuple(sorted({x for _t, x, _row in anchors if 0.0 < x < 1.0}))
    return targets if len(targets) > 1 else ()


def _loss_indexed_pressure_class(experiment, observation) -> str:
    """``vacuum``, ``non_vacuum``, or ``unstated`` from the first printed total.

    The ceiling is the existing 1 Pa vacuum threshold. A point or an upper
    bound at or below that ceiling is vacuum. Anything that can sit above
    it is a gas film. An unstated total is not a printed high pressure.
    """

    from simulator.battery.waypoints import (
        _VACUUM_PRESSURE_THRESHOLD_PA,
        _positive_range,
        _printed_total_pressure_evidence_pa,
    )

    evidence = _printed_total_pressure_evidence_pa(
        getattr(observation, "identity", None), experiment, observation,
        include_intervals=True,
    )
    if not evidence:
        return "unstated"
    low, high = _positive_range(evidence[0][2])
    threshold = _VACUUM_PRESSURE_THRESHOLD_PA
    if high is not None and high <= threshold and (low is None or low >= 0):
        return "vacuum"
    return "non_vacuum"


def _vacuum_campaign(experiment, observation) -> bool:
    """Free evaporation whose printed context is a vacuum campaign.

    The vacuum test is ``_experiment_regime_path``: vacuum_chamber_pyrolysis
    is vacuum and quench_equilibration is ambient. TGA and solar-furnace
    rows stay on their gas-film clock. With no printed regime, a vacuum
    method or a printed vacuum mass-loss study still qualifies.
    """

    from simulator.battery.enums import MethodToken

    method_state = getattr(experiment, "method", None)
    method = (
        method_state.value
        if method_state is not None and getattr(method_state, "is_value", False)
        else None
    )
    if method in {
        MethodToken.TGA,
        MethodToken.SOLAR_FURNACE_PYROLYSIS,
        MethodToken.KNUDSEN_EFFUSION,
    }:
        return False
    klass, _row = _experiment_regime_path(experiment)
    if klass == "vacuum":
        return True
    if klass is not None:
        return False
    if method is MethodToken.VACUUM_CHAMBER_PYROLYSIS:
        return True
    if method is MethodToken.LANGMUIR_FREE_EVAPORATION or method is None:
        return _mass_loss_vacuum_printed(experiment, observation)
    return False


def loss_indexed_residue_decision(
    experiment,
    observation,
    observations,
) -> LossIndexedResidueDecision:
    """Choose the loss-indexed route. Callers do not re-test the method.

    Knudsen effusion keeps its orifice path. A vacuum campaign with a
    printed loss uses the same integrator: the absolute rate cancels.
    A vacuum campaign with no printed loss stays on the time-indexed
    clock, including when the printed total can sit above 1 Pa: there
    is no anchor to refuse. An anchored campaign whose printed total
    can exceed that ceiling is refused, because gas-film diffusion
    changes the relative rates. Nagahara 1996 prints residue versus
    time and no mass loss, so it has no anchor and stays on that clock.
    """

    from simulator.battery.enums import MEASURED_EVIDENCE, EvidenceClass, MethodToken

    method_state = getattr(experiment, "method", None) if experiment is not None else None
    method = (
        method_state.value
        if method_state is not None and getattr(method_state, "is_value", False)
        else None
    )
    if method is MethodToken.KNUDSEN_EFFUSION:
        return LossIndexedResidueDecision("knudsen")
    if experiment is None or observation is None:
        return LossIndexedResidueDecision("not_loss_indexed")
    if not _vacuum_campaign(experiment, observation):
        return LossIndexedResidueDecision("not_loss_indexed")
    figure_evidence = frozenset({
        EvidenceClass.FIGURE_ONLY,
        EvidenceClass.AUTHOR_ESTIMATE,
    })
    try:
        has_anchor = bool(
            _anchor_candidates(observation, observations, MEASURED_EVIDENCE)
            or _anchor_candidates(observation, observations, figure_evidence)
        )
    except ResidueInventoryRefusal:
        has_anchor = True
    if not has_anchor:
        return LossIndexedResidueDecision("not_loss_indexed")
    if _loss_indexed_pressure_class(experiment, observation) == "non_vacuum":
        return LossIndexedResidueDecision("refuse", _NON_VACUUM_GAS_FILM)
    return LossIndexedResidueDecision("vacuum_free_evaporation")


def _vacuum_evaporation_channels(
    gas_channels,
    experiment,
    source_document,
    temperature_K: float,
) -> tuple[tuple[ResidueChannel, ...], bool]:
    """Same alpha owner as the Langmuir route. Unsourced species stay at 1."""

    sourced: Mapping[str, Mapping[str, Any]] = {}
    if isinstance(source_document, Mapping) and source_document:
        sourced = _mass_loss_sourced_alphas(
            experiment, source_document, float(temperature_K),
        )
    channels: list[ResidueChannel] = []
    defaulted = False
    for species, (parent, _stoich, _charge) in gas_channels:
        fit = sourced.get(str(species))
        if fit is not None:
            channels.append(ResidueChannel(
                str(species),
                str(species),
                parent,
                float(fit["alpha"]),
                f"sourced evaporation coefficient {fit['source_observation_id']}",
            ))
            continue
        channel, _record = _assumed_unity_alpha_channel(
            str(species),
            parent,
            "evaporation_coefficient_default_applied",
        )
        channels.append(channel)
        defaulted = True
    return tuple(channels), defaulted


def _vacuum_loss_indexed_total_pressure(experiment, observation) -> tuple[float, str | None]:
    """Printed point, interval or upper bound, else the existing unstated vacuum default."""

    from simulator.battery.waypoints import (
        _printed_total_pressure_evidence_pa,
        _printed_total_pressure_upper_bound_pa,
    )

    evidence = _printed_total_pressure_evidence_pa(
        getattr(observation, "identity", None), experiment, observation,
        include_intervals=True,
    )
    if evidence:
        resolved_range = _printed_pressure_range(evidence[0][2])
        if resolved_range is not None:
            point, _, _, flag = resolved_range
            return point, flag
        ceiling = _printed_total_pressure_upper_bound_pa(evidence[0][2])
        if ceiling is not None:
            return float(ceiling), None
    pressure, flag = _unstated_residue_pressure(
        regime="free_molecular",
        assumption=None,
        experiment=experiment,
        observation=observation,
    )
    return pressure, flag


def _without_unpriced_analytical_channels(
    engine: str,
    gas_channels: Sequence[tuple[Any, ...]],
    gas_pack: object,
    inventory: Mapping[str, float],
    log10_pO2: float | None,
    temperature_K: float,
    total_pressure_Pa: float,
    caller: str,
    omission_flags: set[str] | None = None,
) -> tuple[tuple[Any, ...], tuple[str, ...]]:
    """Drop channels the shared pressure owner cannot price.

    `_make_residue_pressure_model` refuses a missing channel. It does not
    treat that absence as zero flux. NaO, KO and the phosphorus gases are
    in the OpenIMCC list and absent from the analytical catalog, and one
    of them would otherwise refuse the whole residue. Those names leave
    the relative-rate sum. The parent oxide is drawn only by channels the
    engine priced.

    This is not the S/P2O5 component omission. That owner removes those
    names from the activity call. This one keeps the parent and drops
    unpriced gas names. There is no shared rule to unify.
    """

    channels = tuple(gas_channels)
    if not channels:
        return channels, ()
    # Private set: this probe must not publish the engine's other flags.
    # An unsupported-component flag is the exception. The pressure model
    # records it before a ferric refusal, and that refusal used to drop
    # the flag with this set.
    probe_flags: set[str] = set()
    model = _make_residue_pressure_model(
        engine,
        channels,
        gas_pack,
        temperature_K=temperature_K,
        total_pressure_Pa=total_pressure_Pa,
        engine_metadata={},
        engine_flags=probe_flags,
        missing_channels_reason="residue_pressure_channels_missing",
        caller=caller,
    )
    outcome = (channels, ())
    try:
        model(inventory, -10.0 if log10_pO2 is None else float(log10_pO2))
    except ResidueInventoryRefusal as exc:
        if exc.reason != "residue_pressure_channels_missing":
            raise
        missing = tuple(
            part.strip() for part in str(exc.detail or "").split(",") if part.strip()
        )
        missing_set = set(missing)
        kept = tuple(
            channel for channel in channels if str(channel[0]) not in missing_set
        )
        if not missing or not kept or len(kept) == len(channels):
            raise
        outcome = (kept, missing)
    finally:
        if omission_flags is not None:
            for flag in probe_flags:
                if str(flag).startswith("unsupported_component_omitted"):
                    omission_flags.add(flag)
    return outcome


def predict_knudsen_residue_composition(
    engine: str, reference, experiment, observations, bench=None,
    *,
    source_document: Mapping[str, Any] | None = None,
    trajectory_cache: dict[tuple[object, ...], object] | None = None,
) -> dict[str, object]:
    """Predict a residue at its own printed loss, never at its measured composition."""
    from dataclasses import replace

    from simulator.battery.enums import NoticeKind, Quantity, RegimeClass
    from simulator.battery.records import Notice, StatedDefault
    from simulator.battery.source_oxygen import (
        SourceOxygenCondition, SourceOxygenFallback, _printed_source_oxygen_at_point, resolve_source_oxygen,
        source_oxygen_closure_notice,
    )
    from simulator.battery.validity import effusion_regime_unverified

    if engine not in {"openimcc", "internal-analytical"}:
        raise ResidueInventoryRefusal("engine_capability_unsupported", engine)
    rows = tuple(observations)
    if source_document is None and getattr(reference, "source_id", None):
        from simulator.battery.score import _literature_extract

        source_document = _literature_extract(str(reference.source_id))
    decision = loss_indexed_residue_decision(experiment, reference, rows)
    if decision.route == "not_loss_indexed":
        raise ResidueInventoryRefusal("knudsen_near_saturation_invalid")
    if decision.route == "refuse":
        raise ResidueInventoryRefusal(decision.reason or _NON_VACUUM_GAS_FILM)
    environment = experiment.pressure_environment
    regime = environment.regime
    if decision.route == "knudsen":
        # Reuse the gas-pressure regime owner's printed Kn and p/d routes.
        # Absence remains the labelled Knudsen-method assumption; contradictory
        # numeric evidence is a refusal, not a reason to assume saturation.
        # Vacuum free evaporation does not run the orifice saturation check.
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
    # Loss-indexed: J_i scales with area and with 1/sqrt(M), and dn_i = m0*q_i/D*dxi,
    # so the absolute rate, the charge mass and the duration cancel. xi is the
    # printed loss. This route does not call _resolved_mass_kg or the duration
    # reader. The moles below are a unit charge (weight percent over molar mass);
    # a 1 mg charge and a 1 g charge give the same composition.
    initial = {oxide: weight / 100.0 / _formula_terms(oxide)[1] for oxide, weight in wt_pct.items()}
    extent = _select_loss_indexed_extent(reference, rows)
    path = extent.path
    target = extent.target
    series_targets = (
        _isothermal_loss_series_targets(reference, rows)
        if trajectory_cache is not None
        else ()
    )
    if target == 0.0:
        # No evaporation has been printed. The residue is the start, and
        # the integrator is not called: its path domain stays 0 < x < 1.
        return {
            "composition_wt_pct": {
                str(oxide): float(weight) for oxide, weight in wt_pct.items()
            },
            "measured_mass_loss_fraction": target,
            "temperature_path": path,
            "notices": (),
        }
    anchors = extent.anchors
    target_temperature = path[-1][1]
    if decision.route == "knudsen":
        schedule = experiment.thermal_schedule
        if schedule is None or schedule.method is None or not schedule.method.state.is_value:
            raise ResidueInventoryRefusal("printed_temperature_path_missing_or_invalid", "thermal_schedule.method")

    if decision.route == "knudsen":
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
    else:
        # The melt is taken as homogeneous. A millimetre-scale droplet can
        # be diffusion-limited at the surface. That gradient is not modelled.
        notices = [Notice(
            kind=NoticeKind.ENGINE_MODEL_CAVEAT,
            affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
            reason=(
                "melt_well_mixed_assumed: the integrator treats the melt as "
                "homogeneous; a mm-scale droplet can be diffusion-limited at "
                "the surface; that gradient is not modelled"
            ),
            origin="loss-indexed free evaporation",
        )]
        schedule = getattr(experiment, "thermal_schedule", None)
        schedule_method = getattr(schedule, "method", None)
        if (
            schedule is None
            or schedule_method is None
            or not getattr(getattr(schedule_method, "state", None), "is_value", False)
        ):
            notices.append(Notice(
                kind=NoticeKind.STATED_DEFAULT,
                affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                reason=(
                    "thermal_schedule.method absent; the printed row temperature "
                    "is the loss-indexed hold"
                ),
                origin="loss-indexed free evaporation",
                stated_default=StatedDefault(
                    axis="thermal_schedule.method",
                    assumed_value="printed row temperature is the loss-indexed hold",
                    original_reason="thermal_schedule.method absent",
                    basis=(
                        "loss-indexed integration uses the printed row "
                        "temperature, not a ramp"
                    ),
                ),
            ))
    if extent.figure_read:
        uncertainty = extent.anchor_uncertainty or {}
        detail = "anchor_from_figure_read"
        if uncertainty.get("value") is not None:
            detail += (
                f"; read_uncertainty={uncertainty.get('verbatim')}; "
                f"value={uncertainty.get('value')}; basis={uncertainty.get('basis')}"
            )
        notices.append(Notice(
            kind=NoticeKind.FIGURE_ONLY,
            affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
            reason=detail,
            origin="loss-indexed free evaporation",
        ))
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
    if extent.figure_read:
        provenance["anchor_from_figure_read"] = True
        if extent.anchor_uncertainty is not None:
            provenance["anchor_uncertainty"] = dict(extent.anchor_uncertainty)
    pressure_callbacks: dict[float, Callable[..., Mapping[str, float]]] = {}
    flags: set[str] = set()
    metadata: dict[str, str] = {}

    def attach_solver_notices(destination):
        _append_omission_notices(destination, pressure_callbacks)
        _attach_unsupported_component_notices(destination, flags)
        _attach_ferric_fold_notices(destination, pressure_callbacks)

    # Printed path and target stay on the returned row. OpenIMCC may pass
    # a credited copy to the integrator after the ferric oxygen release.
    integrator_path: Sequence[tuple[float, float]] = path
    integrator_target = target
    integrator_series_targets = series_targets
    try:
        if engine == "openimcc":
            # The analytical omission is a different rule. Do not fold it.
            # Equilibrium ferric iron at the run pO2 is a few percent of
            # total Fe, against 0.56 in the Ulyanov charge, so the weighed
            # Fe2O3 is ferrous at t=0+. fold_ferric_to_feot owns the mole
            # fold. The released oxygen is the mass this fold removes.
            # Scored FeO is FeOt: total iron as FeO.
            from types import SimpleNamespace

            from simulator.diagnostic_helpers.binary_pot_battery import (
                _carried_ferric_fold_notice,
            )
            from simulator.melt_backend import openimcc_bridge

            folded, fold_rows = openimcc_bridge.fold_ferric_to_feot(initial)
            if fold_rows:
                weighed = math.fsum(
                    float(amount) * _formula_terms(str(oxide))[1]
                    for oxide, amount in initial.items()
                )
                folded_mass = math.fsum(
                    float(amount) * _formula_terms(str(oxide))[1]
                    for oxide, amount in folded.items()
                )
                released = weighed - folded_mass
                initial = folded
                _attach_ferric_fold_notices(
                    notices,
                    {
                        0.0: SimpleNamespace(
                            ferric_fold_notices=[
                                _carried_ferric_fold_notice(row)
                                for row in fold_rows
                            ]
                        )
                    },
                )
                if weighed > 0.0 and released > 0.0:
                    oxygen_fraction = released / weighed

                    def credit(printed_loss: float) -> float:
                        return (printed_loss - oxygen_fraction) / (
                            1.0 - oxygen_fraction
                        )

                    credited_target = credit(float(target))
                    credited_path = tuple(
                        (credit(float(loss)), temperature)
                        for loss, temperature in path
                    )
                    credited_series_targets = tuple(
                        credited for loss in series_targets
                        if 0.0 < (credited := credit(float(loss))) < 1.0
                    )
                    if (
                        not math.isfinite(oxygen_fraction)
                        or oxygen_fraction >= 1.0
                        or not math.isfinite(credited_target)
                        or not 0.0 < credited_target < 1.0
                        or any(
                            not math.isfinite(loss) or not 0.0 < loss < 1.0
                            for loss, _temperature in credited_path
                        )
                    ):
                        raise ResidueInventoryRefusal(
                            "measured_mass_loss_fraction_missing_or_invalid",
                            "ferric oxygen release meets or exceeds the printed loss",
                        )
                    integrator_path = credited_path
                    integrator_target = credited_target
                    integrator_series_targets = credited_series_targets
                    oxygen_wt_pct = oxygen_fraction * 100.0
                    reason = (
                        f"ferric oxygen release {oxygen_wt_pct:.4g} wt% "
                        "counted inside the printed loss; scored FeO is FeOt "
                        "(total iron as FeO)"
                    )
                    notices.append(
                        Notice(
                            kind=NoticeKind.ENGINE_MODEL_CAVEAT,
                            affected_quantities=(
                                Quantity.RESIDUE_COMPONENT_COMPOSITION,
                            ),
                            reason=reason,
                            origin="openimcc residue composition",
                        )
                    )
        try:
            from openimcc import load_gas_datapack
        except ImportError as exc:
            raise ResidueInventoryRefusal("openimcc_not_importable", str(exc)) from exc
        from simulator.diagnostic_helpers.binary_pot_battery import _openimcc_gas_channels_and_omission_notices

        gas_pack = load_gas_datapack()
        # A parent the pinned engine refuses is not an activity. Leaving
        # it in selects its gases, and a missing activity is then a zero
        # pressure. The moles stay in `initial`. The analytical engine is
        # not filtered: its unpriced-channel drop is a different rule.
        refused_components = (
            _pinned_openimcc_refused_components(
                initial, temperature_K=target_temperature
            )
            if engine == "openimcc"
            else None
        )
        gas_channels, omissions = _openimcc_gas_channels_and_omission_notices(
            _openimcc_channel_parents(engine, initial, refused_components),
            gas_pack,
        )
        if omissions:
            raise ResidueInventoryRefusal("residue_gas_channel_missing", str(omissions))
        if decision.route == "vacuum_free_evaporation":
            total_pressure_Pa, pressure_flag = _vacuum_loss_indexed_total_pressure(
                experiment, reference,
            )
            if pressure_flag:
                flags.add(pressure_flag)
                notices.append(Notice(
                    kind=NoticeKind.PRESSURE_PROVENANCE_UNKNOWN,
                    affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                    reason=pressure_flag,
                    origin="loss-indexed free evaporation",
                ))
            pressure_caller = "loss-indexed free evaporation"
            probe_log = next((value for value in source_logs if value is not None), None)
            gas_channels, omitted_channels = _without_unpriced_analytical_channels(
                engine,
                gas_channels,
                gas_pack,
                initial,
                probe_log,
                target_temperature,
                total_pressure_Pa,
                pressure_caller,
                omission_flags=flags,
            )
            if omitted_channels:
                notices.append(Notice(
                    kind=NoticeKind.INPUT_OMITTED,
                    affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                    reason=(
                        "analytical_catalog_channel_omitted: "
                        + ", ".join(omitted_channels)
                        + "; not entered as zero pressure; the parent oxide is "
                        "drawn only by channels the engine priced"
                    ),
                    origin="loss-indexed free evaporation",
                ))
            channels, alpha_defaulted = _vacuum_evaporation_channels(
                gas_channels, experiment, source_document, target_temperature,
            )
            if alpha_defaulted:
                notices.append(Notice(
                    kind=NoticeKind.STATED_DEFAULT,
                    affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                    reason="evaporation_coefficient_default_applied",
                    origin="loss-indexed free evaporation",
                    stated_default=StatedDefault(
                        axis="evaporation_coefficient",
                        assumed_value="1",
                        original_reason=(
                            "evaporation coefficient not printed for every gas species"
                        ),
                        basis="unity alpha from the Langmuir coefficient owner",
                    ),
                ))
        else:
            channels = tuple(ResidueChannel(str(s), str(s), parent, 1.0,
                            "near-saturated molecular effusion; common orifice factor cancels")
                             for s, (parent, _, _) in gas_channels)
            total_pressure_Pa = _located_point(environment.total_pressure_Pa) or 0.0
            pressure_caller = "Knudsen residue prediction"

        def pressure_model(inventory, logp, temperature_K):
            if temperature_K not in pressure_callbacks:
                pressure_callbacks[temperature_K] = _make_residue_pressure_model(
                    engine, gas_channels, gas_pack, temperature_K=temperature_K,
                    total_pressure_Pa=total_pressure_Pa,
                    engine_metadata=metadata, engine_flags=flags,
                    missing_channels_reason="residue_pressure_channels_missing",
                    caller=pressure_caller,
                    refused_components=refused_components,
                )
            return pressure_callbacks[temperature_K](inventory, logp)

        kwargs = dict(
            temperature_path=integrator_path,
            measured_mass_loss_fraction=integrator_target,
            near_saturated=True,
            source_fO2_log_by_interval=source_logs,
        )
        primary = None
        if integrator_series_targets:
            series_path = ((max(integrator_series_targets), target_temperature),)
            series_logs = (source_logs[0],)
            channel_signature = tuple(
                (
                    channel.species,
                    channel.formula,
                    channel.parent_oxide,
                    float(channel.alpha),
                    channel.alpha_source,
                )
                for channel in channels
            )
            trajectory_key = (
                "loss-indexed-series",
                str(engine),
                decision.route,
                str(reference.source_id),
                str(reference.experiment_id),
                tuple(sorted((str(name), float(amount)) for name, amount in initial.items())),
                channel_signature,
                float(total_pressure_Pa),
                series_path,
                series_logs,
                tuple(integrator_series_targets),
            )
            # This per-score cache key carries every input to the ODE on this
            # isothermal path: engine, folded start, channels/alphas, pressure,
            # temperature, oxygen potential, and requested loss coordinates.
            initial_flags = flags.copy()
            outcomes = trajectory_cache.get(trajectory_key)
            if outcomes is None:
                outcomes = {}

                def capture(loss, snapshot):
                    # Freeze only solver disclosures. Anchor, oxygen and input
                    # notices are built afresh for each row, even on a hit.
                    prefix = []
                    attach_solver_notices(prefix)
                    outcomes[loss] = (snapshot, tuple(prefix), flags - initial_flags, metadata.copy())

                pressure_model.on_capture = capture
                try:
                    integrate_knudsen_residue_inventory(
                        initial, channels, pressure_model,
                        temperature_path=series_path,
                        measured_mass_loss_fraction=max(integrator_series_targets),
                        near_saturated=True,
                        source_fO2_log_by_interval=series_logs,
                        capture_mass_loss_fractions=integrator_series_targets,
                    )
                except (ResidueInventoryRefusal, ResidueEngineNonconvergence):
                    # A failed segment says nothing about uncaptured rows.
                    # Price each of those on its own path below.
                    flags = initial_flags
                    metadata = {}
                pressure_callbacks.clear()
                trajectory_cache[trajectory_key] = outcomes
            if integrator_target in outcomes:
                primary, prefix, solver_flags, metadata = outcomes[integrator_target]
                flags = initial_flags | solver_flags
                notices.extend(notice for notice in prefix if notice not in notices)
        if primary is None:
            primary = integrate_knudsen_residue_inventory(
                initial, channels, pressure_model, **kwargs
            )
        composition = _compared_residue_wt_pct(primary.residue_mol)
        if len({temperature for _loss, temperature in integrator_path}) == 1:
            linear_composition = composition
            diagnostic = {
                "composition_wt_pct": dict(linear_composition),
                "difference_from_step_hold_wt_pct": {
                    name: 0.0 for name in composition
                },
            }
        else:
            try:
                linear = integrate_knudsen_residue_inventory(
                    initial,
                    channels,
                    pressure_model,
                    **kwargs,
                    linear_temperature=True,
                )
                linear_composition = _compared_residue_wt_pct(
                    linear.residue_mol
                )
                diagnostic = {
                    "composition_wt_pct": linear_composition,
                    "difference_from_step_hold_wt_pct": {
                        name: linear_composition[name] - value
                        for name, value in composition.items()
                    },
                }
            except (ResidueInventoryRefusal, ResidueEngineNonconvergence) as exc:
                diagnostic = {"refusal": getattr(exc, "reason", str(exc))}
        attach_solver_notices(notices)
        formula_oxygen_atoms_mol = math.fsum(
            amount * _formula_terms(oxide)[0].get("O", 0.0)
            for oxide, amount in primary.residue_mol.items()
        )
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
            "engine_flags": tuple(sorted(flags)), "engine_metadata": dict(metadata),
            **(
                {
                    "anchor_from_figure_read": True,
                    **(
                        {"anchor_uncertainty": dict(extent.anchor_uncertainty)}
                        if extent.anchor_uncertainty is not None
                        else {}
                    ),
                }
                if extent.figure_read
                else {}
            ),
        }
    except (ResidueInventoryRefusal, ResidueEngineNonconvergence) as exc:
        attach_solver_notices(notices)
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


def _pressure_default_basis(experiment: object, observation: object | None) -> str:
    """Quote the printed pressure note the default is standing in for."""

    located = getattr(
        getattr(experiment, "pressure_environment", None),
        "total_pressure_Pa",
        None,
    )
    parts: list[str] = []
    reason = getattr(getattr(located, "state", None), "reason", None)
    note = getattr(getattr(located, "locator", None), "note", None)
    if isinstance(reason, str) and reason.strip():
        parts.append(f"state.reason={reason.strip()}")
    if isinstance(note, str) and note.strip():
        parts.append(f"locator.note={note.strip()}")
    if observation is not None:
        point = getattr(observation, "point_conditions", None)
        row = point.get("total_pressure_Pa") if isinstance(point, Mapping) else None
        row_note = getattr(getattr(row, "locator", None), "note", None)
        if isinstance(row_note, str) and row_note.strip():
            parts.append(f"row.locator.note={row_note.strip()}")
    text = "; ".join(parts) if parts else "no printed total-pressure point or bound"
    if len(text) > 240:
        text = text[:237] + "..."
    return text


class _ExperimentRegimePressure(NamedTuple):
    """Pressure class for one printed experiment regime.

    ``klass`` is ``vacuum``, ``ambient-atmosphere``, or ``flowing-gas``.
    ``gas`` is set only for flowing-gas. A flowing gas with no stated
    pressure is ~1 atm of that gas, not a vacuum and not a silent air fill.
    """

    klass: str
    gas: str | None = None


# Census of experiment-level ``regime:`` (the key beside ``method`` on an
# ``experiments[]`` item, not pressure_environment.regime and not a table
# or metadata regime). Procedural count of data/literature/extracts/,
# 1094 yaml files, 4333 experiments, 114 with a string regime:
#   vacuum_chamber_pyrolysis   14
#   quench_equilibration      100
# No current experiment regime is a flowing gas. The class is still a row
# kind so a later flowing-gas regime states its gas instead of falling
# through to ambient without a name.
_EXPERIMENT_REGIME_PRESSURE: dict[str, _ExperimentRegimePressure] = {
    # The token is the vacuum-chamber method. Unstated total pressure uses
    # the free-molecular default already used for that method, 1e-6 bar.
    # Nagahara 1996 prints this regime and no pressure; 0.1 Pa, not 101325 Pa.
    "vacuum_chamber_pyrolysis": _ExperimentRegimePressure("vacuum"),
    # A quench equilibration is not a vacuum chamber and names no carrier.
    # Rows that also print a pressure point keep that point. An unstated
    # total is 1 atm, which is already what this method token does, because
    # it is not a vacuum method.
    "quench_equilibration": _ExperimentRegimePressure("ambient-atmosphere"),
}


def _experiment_regime_path(
    experiment: object,
) -> tuple[str | None, _ExperimentRegimePressure | None]:
    """Pressure class of the printed experiment regime.

    None means the extract did not declare a regime, so the method regime
    still chooses. ``unmapped`` is a declared string with no table row.
    """

    printed = _printed_experiment_regime(experiment)
    if printed is None:
        return None, None
    row = _EXPERIMENT_REGIME_PRESSURE.get(printed)
    if row is None:
        return "unmapped", None
    return row.klass, row


def _printed_experiment_regime(experiment: object) -> str | None:
    """Experiment-level regime string, or None when the extract omitted it."""

    raw = getattr(experiment, "regime", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _geometric_mean_pressure_pa(low_pa: Decimal, high_pa: Decimal) -> Decimal:
    """Midpoint of log total pressure.

    Premise: a printed pressure interval that spans orders of magnitude is
    a range on log P, not a uniform draw on P. Hertz-Knudsen flux is linear
    in the partial-pressure difference, and continuum diffusivity goes as
    1/P, so log D = const - log P. The midpoint of the log rate is the
    midpoint of log P.
    Algebra: P_geo = sqrt(P_low * P_high). The arithmetic mean sits on the
    high end of a log-spanning range and is not that midpoint.
    Units: Pa in, Pa out.
    Sanity: 2e-5 Torr to 8e-5 Torr has geometric mean 4e-5 Torr.
    0.001 Pa to 0.01 Pa is sqrt(1e-5) Pa.
    """

    if (
        low_pa <= 0
        or high_pa <= 0
        or not low_pa.is_finite()
        or not high_pa.is_finite()
    ):
        raise ValueError("geometric mean requires two positive finite pressures")
    return (low_pa * high_pa).sqrt()


def _pressure_interval_pa(pressure_value: object) -> tuple[Decimal, Decimal] | None:
    """Positive printed total-pressure interval, low then high, in Pa.

    A value that is not an interval returns None, and the regime default
    may then fill an unstated total. An interval that is missing an end,
    not two finite pressures, non-positive, or inverted (high < low) is
    invalid input. It raises ``pressure_interval_invalid``. The ends are
    not reordered, and this is not ``total_pressure_not_stated``.
    """

    if getattr(getattr(pressure_value, "kind", None), "value", None) != "interval":
        return None
    low = getattr(pressure_value, "interval_low", None)
    high = getattr(pressure_value, "interval_high", None)
    try:
        low_pa = None if low is None else Decimal(low)
        high_pa = None if high is None else Decimal(high)
    except (ArithmeticError, TypeError, ValueError):
        low_pa = None
        high_pa = None
    if (
        low_pa is None
        or high_pa is None
        or not low_pa.is_finite()
        or not high_pa.is_finite()
        or low_pa <= 0
        or high_pa <= 0
        or high_pa < low_pa
    ):
        raise ResidueInventoryRefusal(
            "pressure_interval_invalid",
            "printed total-pressure interval is non-positive, inverted, "
            "or not two pressures",
        )
    return low_pa, high_pa


def _printed_pressure_range(
    pressure_value: object,
) -> tuple[float, float, float, str] | None:
    # A printed interval is a log-spanning range. The point is the geometric
    # mean; both endpoints stay on the decision for the prediction band.
    # That mean wins over the regime default, including 0.1 Pa for
    # vacuum_chamber_pyrolysis. A non-positive or inverted interval is
    # invalid input (pressure_interval_invalid), not an unstated total.
    interval = _pressure_interval_pa(pressure_value)
    if interval is None:
        return None
    low_pa, high_pa = interval
    mean_pa = _geometric_mean_pressure_pa(low_pa, high_pa)
    total_pressure_Pa = float(mean_pa)
    pressure_low = float(low_pa)
    pressure_high = float(high_pa)
    range_flag = (
        "pressure_default_from_printed_range: "
        f"low_Pa={low_pa}; high_Pa={high_pa}; "
        f"geometric_mean_Pa={mean_pa}; "
        "basis=midpoint of log pressure; "
        "stated_default_total_pressure: geometric_mean of the printed interval"
    )
    return total_pressure_Pa, pressure_low, pressure_high, range_flag


def _vacuum_pressure_default_pa() -> float:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _DEFAULT_PRESSURE_BAR,
    )

    # 1e-6 bar * PA_PER_BAR (1e5 Pa/bar) = 0.1 Pa. Same constant the
    # congruent scorer already uses. Not a new vacuum literal.
    return float(_DEFAULT_PRESSURE_BAR) * PA_PER_BAR


def _unstated_residue_pressure(
    *,
    regime: str,
    assumption: str | None,
    experiment: object,
    observation: object | None,
) -> tuple[float, str]:
    """Stated total pressure when the source printed neither a point nor a bound.

    Premise: d-460. An unstated total pressure is not a missing engine input.
    The printed experiment regime chooses the default. The table is
    ``_EXPERIMENT_REGIME_PRESSURE``: vacuum is the existing 1e-6 bar
    free-molecular default, ambient-atmosphere is 101325 Pa, and a
    flowing gas with no stated pressure is ~1 atm of that gas. With no
    printed regime, explicit Langmuir, a vacuum-chamber method, or printed
    vacuum / pump / Knudsen / in-vacuo text still uses 1e-6 bar, and every
    other unstated total uses 101325 Pa. A regime string that is not in
    the table is predicted at 101325 Pa with ``pressure_regime_unmapped``,
    not with the silent ambient flag.
    Relation: this number is P_total for the integrator. The species
    far-field owner is not this function and is not set to P_total.
    Units: 1e-6 bar * 1e5 Pa/bar = 0.1 Pa. 1 atm = 101325 Pa.
    Limit: a printed point or upper bound is not passed here. A printed
    interval is the geometric mean, owned by the caller, not by this fill.
    Sanity: Nagahara prints ``vacuum_chamber_pyrolysis`` and no pressure,
    so this returns 0.1 Pa, not 101325 Pa.
    """

    printed = _printed_experiment_regime(experiment)
    row = (
        _EXPERIMENT_REGIME_PRESSURE.get(printed)
        if printed is not None
        else None
    )
    basis = _pressure_default_basis(experiment, observation)
    if printed is not None and row is None:
        pressure = float(ATM_PA_DECIMAL)
        flag = (
            "pressure_regime_unmapped: "
            f"regime={printed}; predicted={pressure:.0f} Pa; "
            "reason=experiment regime has no pressure-class row; "
            f"quote={basis}; "
            + _stated_default_total_pressure_flag(pressure)
        )
        return pressure, flag
    if row is not None and row.klass == "vacuum":
        pressure = _vacuum_pressure_default_pa()
        flag = (
            "pressure_default_applied: reason=total_pressure_not_stated; "
            f"default={pressure:.17g} Pa; "
            f"experiment_regime={printed}; basis={basis}; "
            "stated_default_total_pressure: default=1e-6 bar"
        )
        return pressure, flag
    if row is not None and row.klass == "flowing-gas":
        pressure = float(ATM_PA_DECIMAL)
        gas = row.gas or "unspecified"
        flag = (
            "pressure_default_applied: reason=total_pressure_not_stated; "
            f"default={pressure:.0f} Pa (1 atm of {gas}); "
            f"experiment_regime={printed}; "
            "basis=printed flowing gas with no stated pressure is ~1 atm "
            f"of {gas}; quote={basis}; "
            + _stated_default_total_pressure_flag(pressure)
        )
        return pressure, flag
    if row is not None and row.klass == "ambient-atmosphere":
        pressure = float(ATM_PA_DECIMAL)
        flag = (
            "mass_loss_total_pressure_assumption: "
            "source total pressure is unstated; "
            f"default={pressure:.0f} Pa (1 atm); "
            f"experiment_regime={printed}; "
            "basis=printed ambient-atmosphere regime; "
            f"quote={basis}; "
            + _stated_default_total_pressure_flag(pressure)
        )
        return pressure, flag

    vacuum = regime == "free_molecular" or (
        regime == "legacy_free_molecular"
        and (
            assumption is None
            or _mass_loss_vacuum_printed(experiment, observation)
        )
    )
    if vacuum:
        pressure = _vacuum_pressure_default_pa()
        flag = (
            "pressure_default_applied: reason=total_pressure_not_stated; "
            f"default={pressure:.17g} Pa; basis={basis}; "
            "stated_default_total_pressure: default=1e-6 bar"
        )
        return pressure, flag
    pressure = float(ATM_PA_DECIMAL)
    flag = (
        "mass_loss_total_pressure_assumption: "
        "source total pressure is unstated; "
        f"default={pressure:.0f} Pa (1 atm); "
        "basis=printed purge gas or DP-010 ambient-air condition; "
        f"quote={basis}; "
        + _stated_default_total_pressure_flag(pressure)
    )
    return pressure, flag


def _stated_default_total_pressure_flag(pressure_pa: float) -> str:
    """Name the pressure actually used, keeping the typed flag on the owner path."""

    return f"stated_default_total_pressure: default={pressure_pa:.0f} Pa"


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
    regime_path, regime_row = _experiment_regime_path(experiment)
    if (
        regime_path == "flowing-gas"
        and gas_text is None
        and regime_row is not None
        and regime_row.gas
    ):
        # No stated pressure on a named flowing gas is ~1 atm of that gas.
        gas_text = regime_row.gas
    hydrogen_ambient = str(gas_text or "").strip().casefold() in {
        "h2", "hydrogen",
    } or any(
        getattr(component, "species", None) == "H2"
        for component in sweep_components
    )
    assumption = None
    if method is None:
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
    pressure_low = pressure_high = range_flag = None
    resolved_range = _printed_pressure_range(pressure_value)
    if resolved_range is not None:
        total_pressure_Pa, pressure_low, pressure_high, range_flag = resolved_range

    hydrogen_partial_pressure = getattr(sweep_gas, "partial_pressure_Pa", None)
    hydrogen_pressure = None
    hydrogen_pressure_text = "not_located"
    if getattr(hydrogen_partial_pressure, "is_value", False):
        raw_hydrogen_pressure = getattr(hydrogen_partial_pressure, "value", None)
        try:
            located_hydrogen_pressure = float(raw_hydrogen_pressure)
        except (TypeError, ValueError, OverflowError):
            pass
        else:
            if math.isfinite(located_hydrogen_pressure):
                hydrogen_pressure = located_hydrogen_pressure
                hydrogen_pressure_text = f"{raw_hydrogen_pressure} Pa"

    hydrogen_pressure_as_total_flag = None
    if hydrogen_ambient and total_pressure_Pa is None:
        if hydrogen_pressure is not None and hydrogen_pressure > 0.0:
            total_pressure_Pa = hydrogen_pressure
            from simulator.battery.waypoints import _VACUUM_PRESSURE_THRESHOLD_PA

            if total_pressure_Pa <= float(_VACUUM_PRESSURE_THRESHOLD_PA):
                regime = "free_molecular"
            hydrogen_pressure_as_total_flag = (
                "mass_loss_method_assumption: "
                "hydrogen_pressure_used_as_total_pressure; "
                f"pH2={hydrogen_pressure:.17g} Pa; "
                f"P_total={total_pressure_Pa:.17g} Pa; "
                "basis=published_page=715, section=2.2, H2 flowed under "
                "continuous evacuation with no other carrier gas printed; "
                "separate total pressure unreported"
            )

    def stated_pressure(
        flags: tuple[str, ...],
    ) -> tuple[float | None, str | None, tuple[str, ...]]:
        # A located interval already stored the geometric mean. Do not
        # replace it with the regime default (0.1 Pa on vacuum).
        if total_pressure_Pa is not None:
            return total_pressure_Pa, None, flags
        pressure, flag = _unstated_residue_pressure(
            regime=regime,
            assumption=assumption,
            experiment=experiment,
            observation=observation,
        )
        return pressure, flag, (*flags, flag)

    def finish(**kwargs: object) -> _MassLossMethodDecision:
        flags = tuple(kwargs.pop("flags", ()) or ())
        if hydrogen_pressure_as_total_flag is not None:
            flags = (*flags, hydrogen_pressure_as_total_flag)
        if hydrogen_ambient:
            flags = (
                *flags,
                "mass_loss_method_assumption: "
                "hydrogen_reduction_not_modelled: "
                f"pH2={hydrogen_pressure_text}; authority=extrapolated; "
                "evaporation-only model likely underpredicts F",
            )
        observation_provenance = getattr(observation, "provenance", None)
        if (
            isinstance(observation_provenance, Mapping)
            and observation_provenance.get("reaction_class")
            == "silicothermic_reduction"
        ):
            flags = (
                *flags,
                "mass_loss_method_assumption: "
                "silicothermic_reduction_not_modelled: MgO + ferrosilicon "
                "reduction is outside the oxide evaporation model; numeric "
                "output uses the MgO-only evaporation extension",
            )
        if range_flag is not None and range_flag not in flags:
            flags = (*flags, range_flag)
        return _MassLossMethodDecision(
            pressure_endpoint_low_Pa=pressure_low,
            pressure_endpoint_high_Pa=pressure_high,
            flags=flags,
            **kwargs,
        )

    # A printed vacuum regime uses the vacuum-chamber return even when the
    # method token is unknown. A printed ambient, flowing-gas, or unmapped
    # regime does not take the method's vacuum return. With no printed
    # regime, the method regime decides, as before.
    printed_vacuum = regime_path == "vacuum"
    printed_blocks_vacuum = regime_path in {
        "ambient-atmosphere",
        "flowing-gas",
        "unmapped",
    }
    if printed_vacuum or (
        not printed_blocks_vacuum and regime == "free_molecular"
    ):
        filled_pressure, pressure_assumption, vacuum_flags = stated_pressure((
            "mass_loss_far_field_species_backpressure_zero_open_purge: "
            "default=0 Pa; basis=open vacuum sink",
        ))
        basis_regime = (
            _printed_experiment_regime(experiment) or "vacuum_chamber_pyrolysis"
        )
        return finish(
            method=method_value,
            regime="free_molecular",
            assumption=(
                "mass_loss_method_assumption: "
                "method_bridge_vacuum_chamber_as_langmuir; "
                f"basis={basis_regime}; free-molecular limit"
            ),
            total_pressure_Pa=filled_pressure,
            pressure_is_bound=pressure_is_bound,
            species_backpressure_Pa=0.0,
            carrier_pressure_Pa=0.0,
            pressure_assumption=pressure_assumption,
            flags=vacuum_flags,
        )
    # Premise: a defaulted Langmuir method is not a printed vacuum. Oxygen
    # potential is the printed fO2, or DP-010 ambient air
    # (pO2 = 0.21 * P_total) when fO2 is absent and vacuum is not printed.
    # Relation: that fO2 is the block below; P_far stays 0 Pa rather than
    # P_total. Units: 0.21 * 101325 Pa = 21278.25 Pa = 0.2127825 bar,
    # log10(pO2/bar) = log10(0.2127825). Limit: an explicit Langmuir method,
    # or any row whose printed record is vacuum, returns here and keeps the
    # congruent oxygen preset. An unstated total on that return is the
    # flagged 1e-6 bar default, not an unset pressure.
    if (
        not printed_blocks_vacuum
        and regime == "legacy_free_molecular"
        and (
            assumption is None
            or _mass_loss_vacuum_printed(experiment, observation)
        )
    ):
        vacuum_flags = (
            (
                "mass_loss_far_field_species_backpressure_zero_open_sweep: "
                "ambient=H2; default=0 Pa; basis=unreacted carrier-gas sink",
            )
            if hydrogen_ambient
            else ()
        )
        filled_pressure, pressure_assumption, vacuum_flags = stated_pressure(
            vacuum_flags
        )
        return finish(
            method=method_value,
            regime=regime,
            assumption=assumption,
            total_pressure_Pa=filled_pressure,
            pressure_is_bound=pressure_is_bound,
            species_backpressure_Pa=0.0 if hydrogen_ambient else None,
            pressure_assumption=pressure_assumption,
            flags=vacuum_flags,
        )

    source_pressure = total_pressure_Pa
    pressure_assumption = None
    # A named flowing gas is a gas film at ~1 atm of that gas. Leaving the
    # method's legacy Langmuir return here would keep an air redox default
    # and drop the carrier.
    if regime_path == "flowing-gas":
        regime = "gas_film"
    if source_pressure is None:
        source_pressure, pressure_assumption = _unstated_residue_pressure(
            regime=regime,
            assumption=assumption,
            experiment=experiment,
            observation=observation,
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
    if pressure_assumption is not None:
        flags.append(pressure_assumption)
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

    if (
        air_transport
        and not hydrogen_ambient
        and source_pressure > 0.0
        and buffered_fO2_log is None
    ):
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
        if (
            buffered_fO2_log is None
            and source_pressure > 0.0
            and not hydrogen_ambient
        ):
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
        return finish(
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

    if regime_path == "flowing-gas":
        gas_name = (
            regime_row.gas
            if regime_row is not None and regime_row.gas
            else carrier_gas
        )
        assumption = (
            "mass_loss_method_assumption: "
            f"printed_flowing_gas={gas_name}; "
            "no stated pressure means ~1 atm of that gas; "
            "open-surface gas-film bridge through the existing Langmuir integrator"
        )
    else:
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
    return finish(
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
    duration = _duration_seconds_with_source(experiment, observation)
    duration_s = duration.seconds
    duration_source = duration.source
    locator = duration.locator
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
    if duration.flag is not None:
        provenance["duration_flag"] = duration.flag
        provenance["duration_endpoints_s"] = [
            duration.endpoint_low_s,
            duration.endpoint_high_s,
        ]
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
    duration, duration_source, duration_provenance = (
        _mass_loss_duration_provenance(experiment, observation)
    )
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
    duration_flag = duration_provenance.get("duration_flag")
    if isinstance(duration_flag, str) and duration_flag:
        flags.add(duration_flag)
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


def _mass_loss_fraction_uncertainty_from_independent_weighings(
    mass_loss_fraction: float,
    initial_mass_mg: float,
    precision_mg: float,
) -> float:
    """Propagate independent before/after balance precision into F."""
    if (
        not all(math.isfinite(value) for value in (
            mass_loss_fraction, initial_mass_mg, precision_mg
        ))
        or not 0.0 <= mass_loss_fraction <= 1.0
        or initial_mass_mg <= 0.0
        or precision_mg <= 0.0
    ):
        raise ResidueInventoryRefusal("bulk_mass_loss_uncertainty_invalid")
    # Premise: F=(m0-m1)/m0 and m0, m1 are independent weighings with equal σ.
    # The partials are ∂F/∂m1=-1/m0 and ∂F/∂m0=m1/m0²=(1-F)/m0, so
    # σ_F=(σ/m0)*sqrt(1+(1-F)²). Unit check: σ and m0 are both mass, making
    # σ_F dimensionless. At F=0 this limits to sqrt(2)*σ/m0.
    precision_ratio = precision_mg / initial_mass_mg
    return precision_ratio * math.sqrt(
        1.0 + (1.0 - mass_loss_fraction) ** 2
    )


def _tachibana_mass_loss_fraction_uncertainty(
    observation: object | None,
    *,
    sample_mass_kg: float,
) -> tuple[float, str] | None:
    uncertainty = getattr(observation, "uncertainty", None)
    derivation = getattr(uncertainty, "derivation", None)
    if getattr(derivation, "relation", None) != _TACHIBANA_BALANCE_PRECISION_RELATION:
        return None

    parameters = dict(getattr(derivation, "parameters", ()))
    precision = parameters.get(_TACHIBANA_BALANCE_PRECISION_PARAMETER)
    precision_state = getattr(precision, "state", None)
    precision_value = (
        getattr(precision_state, "value", None)
        if getattr(precision_state, "is_value", False)
        else None
    )
    precision_locator = getattr(precision, "locator", None)
    conditions = getattr(observation, "point_conditions", None)
    mass = conditions.get("sample_mass_g") if isinstance(conditions, Mapping) else None
    mass_state = getattr(mass, "state", None)
    initial_mass_g = (
        getattr(mass_state, "value", None)
        if getattr(mass_state, "is_value", False)
        else None
    )
    value = getattr(observation, "value", None)
    mass_loss_fraction = getattr(value, "point", None)
    if (
        precision_value is None
        or precision_locator is None
        or initial_mass_g is None
        or getattr(mass, "locator", None) is None
        or mass_loss_fraction is None
    ):
        raise ResidueInventoryRefusal(
            "bulk_mass_loss_uncertainty_not_numeric",
            "derived Tachibana precision requires located precision, W0, and F",
        )

    try:
        precision_mg = float(precision_value)
        initial_mass_mg = float(initial_mass_g) * 1000.0
        row_mass_kg = float(initial_mass_g) / 1000.0
        observed_fraction = float(mass_loss_fraction)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ResidueInventoryRefusal(
            "bulk_mass_loss_uncertainty_not_numeric",
            "derived Tachibana precision inputs are not numeric",
        ) from exc
    if not math.isclose(row_mass_kg, sample_mass_kg, rel_tol=1e-12, abs_tol=0.0):
        raise ResidueInventoryRefusal(
            "bulk_mass_loss_uncertainty_initial_mass_conflict",
            "predictor mass differs from the located Table 3 W0",
        )
    sigma_F = _mass_loss_fraction_uncertainty_from_independent_weighings(
        observed_fraction,
        initial_mass_mg,
        precision_mg,
    )
    flag = (
        "mass_loss_uncertainty_derived_from_printed_instrument_precision: "
        f"sigma_F={sigma_F:.12g} dimensionless; precision={precision_mg:g} mg; "
        f"m0={initial_mass_mg:g} mg; locator={precision_locator!r}"
    )
    return sigma_F, flag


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
    duration_flag = provenance.get("duration_flag")
    if isinstance(duration_flag, str) and duration_flag:
        flags.add(duration_flag)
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
        # The method owner fills an unstated total (0.1 Pa vacuum, 101325 Pa
        # ambient) before this point. This remains the backstop for a decision
        # that still arrived unset: only the vacuum regimes may take the
        # scorer's 1e-6 bar default. A non-vacuum decision must not.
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

    gas_film_length_m, gas_film_length_assumption = _mass_loss_transport(
        method_decision, experiment, observation, source_document or {},
        sample_mass_kg=sample_mass_kg, area_default=area_default,
    )
    if gas_film_length_m is not None:
        provenance["gas_film_length_assumption"] = gas_film_length_assumption

    initial_inventory_mol, remainder_assumption = _mass_loss_initial_inventory_mol(
        wt_pct, sample_mass_kg, observation=observation
    )
    if remainder_assumption is not None:
        flags.add(remainder_assumption)
    ferric_fold_mass_loss_kg = 0.0
    if engine == "openimcc":
        from simulator.melt_backend import openimcc_bridge

        initial_mass_kg = math.fsum(
            amount * _formula_terms(oxide)[1]
            for oxide, amount in initial_inventory_mol.items()
        )
        initial_inventory_mol, ferric_fold_notices = (
            openimcc_bridge.fold_ferric_to_feot(initial_inventory_mol)
        )
        if ferric_fold_notices:
            folded_mass_kg = math.fsum(
                amount * _formula_terms(oxide)[1]
                for oxide, amount in initial_inventory_mol.items()
            )
            ferric_fold_mass_loss_kg = initial_mass_kg - folded_mass_kg
            flags.update(
                "openimcc_ferric_fold:" + json.dumps(notice, sort_keys=True)
                for notice in ferric_fold_notices
            )
    try:
        from openimcc import load_gas_datapack
    except ImportError as exc:
        raise ResidueInventoryRefusal("openimcc_not_importable", str(exc)) from exc
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _openimcc_gas_channels_and_omission_notices,
    )

    gas_pack = load_gas_datapack()
    refused_components = (
        _pinned_openimcc_refused_components(
            initial_inventory_mol, temperature_K=float(temperature_K)
        )
        if engine == "openimcc"
        else None
    )
    gas_channels, omissions = _openimcc_gas_channels_and_omission_notices(
        _openimcc_channel_parents(
            engine, initial_inventory_mol, refused_components
        ),
        gas_pack,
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
    # Parents the pinned engine refused are omitted from the activity
    # call. They are not a missing-channel uncertainty retained inside
    # that call. An empty answer withholds nothing.
    withheld = refused_components if engine == "openimcc" else frozenset()
    not_modelled = {
        oxide: amount * _formula_terms(oxide)[1]
        for oxide, amount in initial_inventory_mol.items()
        if (
            amount > 0.0
            and oxide not in modelled_parents
            and str(oxide) not in withheld
        )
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
    # The shared callback names residue composition for Knudsen and Hashimoto.
    # This path keeps those notices and retargets only the mass-loss quantity.
    omission_notices: list[Any] = []
    omission_records: dict[str, list[dict[str, Any]]] = {}
    frozen_openimcc_projection_flag: list[str] = []

    def retain_omissions(pressure_model: object) -> None:
        from simulator.battery.enums import Quantity

        for notice in getattr(pressure_model, "below_threshold_omission_notices", ()) or ():
            adapted = replace(
                notice, affected_quantities=(Quantity.MASS_LOSS_FRACTION,)
            )
            if adapted not in omission_notices:
                omission_notices.append(adapted)
        for formula, record in (
            getattr(pressure_model, "below_threshold_omission_records", {}) or {}
        ).items():
            bucket = omission_records.setdefault(str(formula), [])
            copied = dict(record)
            if copied not in bucket:
                bucket.append(copied)

    def omission_payload() -> str | None:
        if not omission_notices and not omission_records:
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
                "records": omission_records,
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
            refused_components=refused_components,
        )
        omission_source = pressure_model
        if engine == "openimcc":
            from simulator.battery.composition import partition_engine_components

            parent_basis = tuple(sorted(_certified_openimcc_parent_oxides()))
            spectator_basis = tuple(sorted(_NEGLIGIBLE_OPENIMCC_SPECTATORS))
            base_pressure_model = pressure_model
            omission_source = base_pressure_model

            def pressure_model(
                inventory: Mapping[str, float], log10_pO2_bar: float
            ) -> Mapping[str, float]:
                engine_inventory, excluded = (
                    partition_engine_components(
                        inventory,
                        engine_components=parent_basis,
                        retain_components=spectator_basis,
                    )
                )
                excluded_positive = {
                    str(name): float(amount)
                    for name, amount in excluded
                    if float(amount) > 0.0
                }
                if excluded_positive:
                    if not frozen_openimcc_projection_flag:
                        frozen_openimcc_projection_flag.append(
                            _unsupported_component_omitted_flag(
                                initial_inventory_mol, excluded_positive
                            )
                        )
                    flags.add(frozen_openimcc_projection_flag[0])
                return base_pressure_model(dict(engine_inventory), log10_pO2_bar)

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
            inventory_capped_channels.update(corners["inventory_capped_channels"])
            target = preheat_bounds_by_channel
            for species, amount in bounds.items():
                target[species] += amount
            corner_records.append(corners)

        try:
            result = _hashimoto_integrate_geometry(
                inventory, channels, pressure_model, temperature_K=at_K,
                duration_s=seconds,
                steps=min(
                    _HASHIMOTO_N_CAP,
                    max(1, math.ceil(seconds / float(_SECONDS_PER_MINUTE))),
                ),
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
            terms = _channel_terms(channels)
            parent_loss = {
                term.source.species: result.evaporated_mol.get(term.source.species, 0.0)
                * term.parent_moles_per_product * _formula_terms(term.source.parent_oxide)[1]
                for term in terms if term.source.parent_oxide is not None
            }
            if capture_assumed_alpha_loss:
                for species in assumed_alpha_species:
                    assumed_alpha_loss_by_channel[species] += parent_loss.get(species, 0.0)
            return result.inventory_mol, math.fsum(parent_loss.values())
        finally:
            retain_omissions(omission_source)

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
        documented_loss_kg = ferric_fold_mass_loss_kg
        joint_loss_kg = ferric_fold_mass_loss_kg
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
                trajectory.append({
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
        if preheat_unavailable is not None:
            preheat_bound_kg = sample_mass_kg
        point_loss_kg = documented_loss_kg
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
            tachibana_uncertainty = _tachibana_mass_loss_fraction_uncertainty(
                observation,
                sample_mass_kg=sample_mass_kg,
            )
            if tachibana_uncertainty is not None:
                uncertainty_fraction, uncertainty_flag = tachibana_uncertainty
                uncertainty_kg = uncertainty_fraction * sample_mass_kg
                flags.add(uncertainty_flag)
            else:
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
            "corner_steps": len(corner_records),
            "corner_ordering_verified": all(c["pO2_low_bar"] <= c["pO2_high_bar"] for c in corner_records),
            "pO2_corner_ranges_bar": {
                name: [min(c[name] for c in corner_records), max(c[name] for c in corner_records)]
                for name in ("pO2_low_bar", "pO2_high_bar")
            } if corner_records else {},
            "inventory_capped_channels": sorted(inventory_capped_channels),
            "inventory_bound_kg_by_parent": inventory_bounds_by_parent,
        }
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
            lower = point_loss_kg / sample_mass_kg
            upper = min(1.0, lower + (preheat_bound_kg + unsupported_mass) / sample_mass_kg)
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
            for point in trajectory:
                lo = point["mass_loss_fraction"]
                hi = min(1.0, lo + (preheat_bound_kg + unsupported_mass) / sample_mass_kg)
                point["mass_loss_fraction_bounds"] = (lo, hi)
                point["residue_yield_fraction_bounds"] = (1.0 - hi, 1.0 - lo)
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
    wt_pct: Mapping[str, float],
    sample_mass_kg: float,
    *,
    observation: object | None = None,
) -> tuple[dict[str, float], str | None]:
    """Map printed charge wt% to moles without dropping known source remainder."""
    total_wt_pct = math.fsum(wt_pct.values())
    if (
        not math.isfinite(total_wt_pct)
        or total_wt_pct <= 0.0
        or any(not math.isfinite(value) or value < 0.0 for value in wt_pct.values())
    ):
        raise ResidueInventoryRefusal("initial_composition_invalid")
    normalization_wt_pct = total_wt_pct
    remainder_assumption = None
    if (
        getattr(observation, "source_id", None)
        == "toguri-1961-mgo-silicon-reduction"
    ):
        if set(wt_pct) != {"MgO", "Si"} or not math.isclose(
            total_wt_pct, 99.406, rel_tol=0.0, abs_tol=1e-9
        ):
            raise ResidueInventoryRefusal(
                "initial_composition_invalid",
                "Toguri charge must retain MgO 82 wt% plus derived Si 17.406 wt%",
            )
        # The uncharacterized ferrosilicon balance is Fe-bearing. A pure-Fe
        # sanity check at 1500 C gives p_Fe≈2e-5 atm versus p_Mg≈13 atm
        # (about six orders lower), so its nonvolatility shifts loss by far
        # less than the ±0.5 percentage-point digitizer read uncertainty.
        remainder_mass_fraction = (100.0 - total_wt_pct) / 100.0
        normalization_wt_pct = 100.0
        remainder_assumption = (
            "mass_loss_method_assumption: "
            "uncharacterized_remainder_treated_nonvolatile; "
            f"mass_fraction={remainder_mass_fraction:.5f}; "
            "the remainder stays in the full printed-charge mass-loss denominator"
        )
    # Premise: printed oxide mass percentages may miss 100 by source rounding.
    # Normalize by Σw except for Toguri's explicit 0.594 wt% nonvolatile
    # remainder, where the printed 100 wt% charge remains the denominator.
    # The units are kg * 1 / (kg mol^-1) = mol; the R-11 regression checks
    # Σ(n_i M_i)=m0 for the ordinary closed-charge path.
    return (
        {
            oxide: sample_mass_kg * (amount / normalization_wt_pct)
            / _formula_terms(oxide)[1]
            for oxide, amount in wt_pct.items()
        },
        remainder_assumption,
    )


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


def _compared_residue_wt_pct(
    inventory_mol: Mapping[str, float],
) -> dict[str, float]:
    """Residue wt% on the analysed total, omitted mass included.

    The OpenIMCC call drops the components the pinned engine refused,
    and the pack normalises the remaining moles, so that call is the
    supported subset. Observed wt%
    are not renormalised onto that subset. A printed residue row is one
    oxide over the analysed residue. The omitted mass stays in this
    inventory with no vapor channel, so the denominator is that same
    analysed total. Dividing by only the supported mass would raise every
    supported oxide by 1/(1 - w_omitted) and would not match the printed
    row. A single-oxide row does not carry the siblings a re-closure
    would need.
    """

    return _hashimoto_project_oxide_wt_pct(inventory_mol)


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
    elapsed_s = 0.0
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
        if on_step is not None:
            on_step(inventory, active_channels, area_m2, duration)
        inventory = dict(step.residue_mol)
        for species, amount in step.evaporated_mol.items():
            evaporated_mol[str(species)] += float(amount)
        buffer_oxygen_exchange_mol += float(step.buffer_oxygen_exchange_mol)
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

    for step_number in range(1, steps + 1):
        try:
            advance(dt_s, step_number=step_number, substep=0)
            elapsed_s += dt_s
        except ResidueEngineNonconvergence as exc:
            # Retry the failed interval at half size, completing both halves
            # only if the engine converges at each refined composition.
            half_dt_s = dt_s / 2.0
            retry_failed = False
            for substep in (1, 2):
                try:
                    advance(half_dt_s, step_number=step_number, substep=substep)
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
    refused_components = (
        _pinned_openimcc_refused_components(
            initial_inventory_mol, temperature_K=temperature_K
        )
        if engine == "openimcc"
        else None
    )
    gas_channels, channel_omissions = _openimcc_gas_channels_and_omission_notices(
        _openimcc_channel_parents(
            engine, initial_inventory_mol, refused_components
        ),
        gas_pack,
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
    pressure_model = _make_residue_pressure_model(
        engine,
        gas_channels,
        gas_pack,
        temperature_K=temperature_K,
        total_pressure_Pa=total_pressure_Pa,
        engine_metadata=engine_metadata,
        engine_flags=set(),
        missing_channels_reason="hashimoto_internal_analytical_channels_missing",
        caller="Hashimoto residue cohort",
        refused_components=refused_components,
        floor_inversion_diagnostics=(
            engine_floor_inversion_diagnostics
            if engine == "internal-analytical"
            else None
        ),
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
        pressure_model=pressure_model,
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
        pressure_model = setup.pressure_model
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
            for notice in getattr(pressure_model, "below_threshold_omission_notices", ()):
                row = {"reason": notice.reason, "kind": str(notice.kind.value)}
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
        missing_elements: list[str] = []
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
        pressure_cache: dict[tuple[tuple[str, float], ...], Mapping[str, float]] = {}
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
                pO2_bar = 10.0**log10_pO2_bar
                return {
                    species: float(base.get(species, 0.0))
                    * pO2_bar ** pO2_exponents[species]
                    * PA_PER_BAR
                    for species, _parent, _n, _o2 in gas_channels
                    if species in pO2_exponents
                }
        else:
            from simulator.diagnostic_helpers.binary_pot_battery import (
                PO2_COMMANDED,
                Po2Request,
                internal_analytical_residue_vapor_pressure,
                _new_internal_analytical_core,
            )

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
                return response.vapor_pressures_Pa

        try:
            initial_pressures = pressure_model(inventory, buffered_logp)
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
        pressure_species = {
            species
            for species, pressure in initial_pressures.items()
            if math.isfinite(float(pressure)) and float(pressure) >= 0.0
        }
        channels = tuple(
            channel for channel in channels if channel.species in pressure_species
        )
        modelled_parents = {
            str(channel.parent_oxide)
            for channel in channels
            if channel.parent_oxide is not None
        }
        missing_parent_oxides = set(inventory) - modelled_parents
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
                current_inventory = dict(inventory)
                evaporated_mol: defaultdict[str, float] = defaultdict(float)
                buffer_exchange = 0.0
                initial_total_mass = initial_melt_mass_kg
                dt = duration_s / steps
                for _step in range(steps):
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
            geometry_predictions[geometry] = accepted
            geometry_inventory_mol[geometry] = dict(current_inventory)
            geometry_evaporated_mol[geometry] = dict(evaporated_mol)
            geometry_buffer_exchange[geometry] = buffer_exchange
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
            parent_moles = inventory[parent]
            parent_mass_kg = parent_moles * _formula_terms(parent)[1]
            element_mass_kg = (
                float(starting_trace_ppm_by_experiment[experiment_id][element])
                * 1.0e-6
                * sample_mass_kg
            )
            not_modelled_by_element[element] = {
                "oxide": parent,
                "initial_mol": parent_moles,
                "initial_mass_kg": parent_mass_kg,
                "initial_wt_pct": 100.0 * parent_mass_kg / initial_melt_mass_kg,
                "initial_mol_pct": 100.0 * parent_moles / initial_moles,
                "initial_element_mass_kg": element_mass_kg,
                "reason": "no_evaporation_channel_for_parent_oxide",
                "retention_default": "retained_at_initial_mass",
                "activity_effect": "second_order_response_to_unknown_retention_not_modelled",
            }
        modelled_mass_at_zero_retention_kg = primary_mass_kg - not_modelled_mass_kg
        if modelled_mass_at_zero_retention_kg <= 0.0:
            raise ResidueInventoryRefusal("sossi_residue_mass_invalid")
        element_ppm_intervals: dict[str, dict[str, float | bool | str]] = {}
        primary_element_ppm = dict(geometry_predictions[_SOSSI_PRIMARY_GEOMETRY])
        for element in tracked_elements:
            point = primary_element_ppm[element]
            if element in missing_elements:
                parent = _SOSSI_TRACE_PARENTS[element]
                parent_mass_kg = inventory[parent] * _formula_terms(parent)[1]
                element_mass_kg = float(
                    not_modelled_by_element[element]["initial_element_mass_kg"]
                )
                upper = element_mass_kg / (
                    modelled_mass_at_zero_retention_kg + parent_mass_kg
                ) * 1.0e6
                lower = 0.0
            else:
                element_mass_kg = primary_element_masses_kg[element]
                lower = point
                upper = element_mass_kg / modelled_mass_at_zero_retention_kg * 1.0e6
            element_ppm_intervals[element] = _residue_interval_record(
                point, min(lower, upper), max(lower, upper), unit="ppm"
            )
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
# Those two are the only oxides held out of the activity call. Na2O, K2O
# and Rb2O are not held: alkalis are the evaporating species, and Rb2O
# has no activity. The pressure model folds positive Fe2O3 onto FeOt
# through fold_ferric_to_feot before this partition. A bypass of that
# fold leaves Fe2O3 here, and the original mapping is returned so the
# kernel's ferric refusal still fires.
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
# The pinned engine's S/P refusal sentence. The names are the text
# before this mark. This is not a species list.
_PINNED_OPENIMCC_SP_REFUSAL = "ImccSPComponentRequiresExtensionError"
_PINNED_OPENIMCC_SP_REFUSAL_MARK = " belong to the S/P EXT component class"


def _components_named_by_pinned_engine_refusal(
    exc: BaseException,
) -> frozenset[str] | None:
    """Names listed by the pinned engine's S/P refusal, or None.

    None means this is a different error. An empty set means the
    refusal named nothing we can omit.
    """

    if not isinstance(exc, IsolatedOpenImccWorkerError):
        return None
    if exc.error_name != _PINNED_OPENIMCC_SP_REFUSAL:
        return None
    detail = exc.detail
    if _PINNED_OPENIMCC_SP_REFUSAL_MARK not in detail:
        return frozenset()
    head = detail.split(_PINNED_OPENIMCC_SP_REFUSAL_MARK, 1)[0].strip()
    if not head or head == "S/P EXT component(s)":
        return frozenset()
    return frozenset(part.strip() for part in head.split(",") if part.strip())


def _pinned_openimcc_refused_components(
    composition: Mapping[str, float],
    *,
    temperature_K: float,
) -> frozenset[str]:
    """Components this OpenIMCC pin refuses, and no others.

    OpenIMCC computes every species and carries the uncertainty. It
    does not omit (t-2108). Upstream a45e772f returns P2O5 and S. Pin
    66ec4a3d8fd4c0741ca2fdf9cf0569d4daec7d84 does not: evaluate raises
    ImccSPComponentRequiresExtensionError. This catch is the pin-bound
    workaround. The omitted names are the ones that refusal names.
    There is no species list here. The unsupported_component_omitted
    flag still reports their share of the analysed total.

    A different worker error is not an omission. Timeout, transport, and
    nonconvergence are left for the pressure-model call, which still
    raises them. The caller still sends that composition.
    """

    positive = {
        str(name): float(amount)
        for name, amount in composition.items()
        if float(amount) != 0.0
    }
    if not positive:
        return frozenset()
    from simulator.diagnostic_helpers.binary_pot_battery import (
        _ENGINE_OUTER_TIMEOUT_S,
    )

    try:
        _cached_isolated_openimcc_state(
            positive,
            float(temperature_K),
            timeout_s=_ENGINE_OUTER_TIMEOUT_S["openimcc"],
            allow_extrapolation=True,
            allow_out_of_envelope=True,
        )
    except IsolatedOpenImccWorkerError as exc:
        named = _components_named_by_pinned_engine_refusal(exc)
        if named is None:
            return frozenset()
        return frozenset(name for name in named if name in positive)
    except (TimeoutError, ResidueEngineNonconvergence):
        return frozenset()
    return frozenset()


def _openimcc_channel_parents(
    engine: str,
    composition: Mapping[str, float],
    refused: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """Parents offered to the gas-channel selector.

    A channel is included only when its parent is in this list. A parent
    the pinned engine refused has no activity, so the missing activity
    would be stored as zero pressure. Drop those names. The moles stay
    in the inventory. Any other engine, including the analytical catalog,
    keeps the full list. `refused` is the engine's answer, not a species
    list. An empty answer drops nothing.
    """

    names = tuple(str(name) for name in composition)
    if engine != "openimcc" or not refused:
        return names
    if not any(name in refused for name in names):
        return names
    return tuple(name for name in names if name not in refused)


def _certified_openimcc_parent_oxides() -> frozenset[str]:
    from simulator.melt_backend.openimcc_bridge import OPENIMCC_PARENT_OXIDES

    return frozenset(OPENIMCC_PARENT_OXIDES)


def _certified_openimcc_parent_band() -> str:
    return ",".join(sorted(_certified_openimcc_parent_oxides()))


def _partition_openimcc_residue_composition(
    composition: Mapping[str, float],
    *,
    refused: frozenset[str] | None = None,
) -> tuple[Mapping[str, float], dict[str, float], dict[str, float]]:
    """Split a charge into the engine call, spectators, and omitted names.

    Premise: the IMCC-SF04 parent basis is the certified composition domain.
    The kernel raises on any other component, and the activity basis must
    match the parent-mole sum, so a held oxide cannot be diluted inside the
    call. Cr2O3 and MnO at the printed Neuman weights have catalog partial
    pressures orders of magnitude below Na, K and Fe, so holding them does
    not invent a zero for a major flux. Nonzero names in `refused` leave
    the engine input. Those names are the ones the pinned engine just
    refused. This function does not keep a species list. Their moles are
    not rescaled onto the supported oxides: the pack normalises the
    remaining moles itself. The caller inventory is not modified.

    Any other positive oxide outside the basis, including Rb2O and Fe2O3,
    is a blocker. With no omitted name, the original mapping is returned
    so the engine's own refusal still fires. With an omitted name as well,
    only the refused names are removed, and spectators are not held: the
    blocker path does not pretend the extra oxide was partitioned.

    Effect on the other components: the activity call sees
    x_i = n_i / sum(n_domain). Reported residue wt% still divides by the
    total mass, including spectators and omitted mass, so that mass is
    kept and not renormalised away.

    Limiting case: no non-parent key returns the same composition object.
    A non-positive extra key is dropped from the engine composition and
    is not a flag. x_spectator -> 0 recovers the in-domain call.
    """

    certified = _certified_openimcc_parent_oxides()
    # Empty omits nothing, so the engine's own refusal still fires.
    unrepresentable = frozenset() if refused is None else refused
    has_extra = False
    blockers = False
    spectators: dict[str, float] = {}
    omitted: dict[str, float] = {}
    for oxide, amount in composition.items():
        name = str(oxide)
        if name in certified:
            continue
        has_extra = True
        amount_f = float(amount)
        if amount_f == 0.0:
            continue
        if name in unrepresentable:
            omitted[name] = amount_f
            continue
        if amount_f > 0.0 and name in _NEGLIGIBLE_OPENIMCC_SPECTATORS:
            spectators[name] = amount_f
            continue
        if amount_f > 0.0:
            blockers = True
    if not has_extra:
        return composition, {}, {}
    if blockers and not omitted:
        return composition, {}, {}
    if blockers:
        engine = {
            str(oxide): amount
            for oxide, amount in composition.items()
            if str(oxide) not in unrepresentable and float(amount) != 0.0
        }
        return engine, {}, omitted
    domain = {
        str(oxide): amount
        for oxide, amount in composition.items()
        if str(oxide) in certified and float(amount) > 0.0
    }
    return domain, spectators, omitted


def _unsupported_component_omitted_flag(
    composition: Mapping[str, float],
    omitted: Mapping[str, float],
) -> str:
    """Name the omitted species and their share of the analysed total.

    No cutoff. A trace and a large fraction use the same flag; the total
    wt% is the visibility. The weight percent is the full-inventory
    projection, not the supported-subset renormalisation.
    """

    projected = _hashimoto_project_oxide_wt_pct(
        {
            str(oxide): float(amount)
            for oxide, amount in composition.items()
            if float(amount) > 0.0
        }
    )
    named = [
        f"{oxide}={projected[oxide]:.6g} wt%"
        for oxide in sorted(omitted)
        if oxide in projected
    ]
    total = math.fsum(projected[oxide] for oxide in sorted(omitted) if oxide in projected)
    return (
        "unsupported_component_omitted: "
        + ", ".join(named)
        + f"; total={total:.6g} wt%"
    )


def _attach_unsupported_component_notices(
    notices: list[Any], flags: set[str]
) -> None:
    """Copy the omission flag onto the score notices once.

    The knudsen prediction publishes `notices`, not `engine_flags`.
    The mass-loss scorer already translates engine flags itself, so
    this copy is only the knudsen/loss-indexed notice list.
    """

    from simulator.battery.enums import NoticeKind, Quantity
    from simulator.battery.records import Notice

    for flag in sorted(flags):
        if not str(flag).startswith("unsupported_component_omitted"):
            continue
        notice = Notice(
            kind=NoticeKind.INPUT_OMITTED,
            affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
            reason=str(flag),
            origin="openimcc residue composition",
        )
        if notice not in notices:
            notices.append(notice)


def _attach_ferric_fold_notices(
    notices: list[Any], callbacks: Mapping[Any, Any]
) -> None:
    """Copy the fold owner's carried notices onto the score row.

    ``_carried_ferric_fold_notice`` already set kind and reason. The
    knudsen row publishes ``notices``. kind ``openimcc_notice`` is the
    same ENGINE_MODEL_CAVEAT ``cell_notices`` uses for that kind.
    """

    from simulator.battery.enums import NoticeKind, Quantity
    from simulator.battery.records import Notice

    for callback in callbacks.values():
        for row in getattr(callback, "ferric_fold_notices", ()) or ():
            if not isinstance(row, Mapping):
                continue
            notice = Notice(
                kind=NoticeKind.ENGINE_MODEL_CAVEAT,
                affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                reason=str(row.get("reason") or row.get("code") or "openimcc_notice"),
                origin="openimcc residue composition",
            )
            if notice not in notices:
                notices.append(notice)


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
