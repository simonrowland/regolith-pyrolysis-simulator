from __future__ import annotations

import ast
import copy
from collections.abc import Mapping
from dataclasses import dataclass, replace
import inspect
import math
import textwrap
from types import SimpleNamespace

import pytest
import yaml

from engines.alphamelts import AlphaMELTSProvider
from engines.alphamelts.parser import diagnostics_to_equilibrium
from engines.alphamelts.result import LiquidusDiagnostics
from engines.builtin.melt_effect_adjustment import CertifiedPointRefusedError
from engines.builtin.vapor_pressure import (
    VaporPressureRangeError,
    _pow10_pressure_or_raise,
)
import simulator.optimize.evaluate as evaluate_module
import simulator.optimize.objective as objective_module
import simulator.optimize.study as study_module
from simulator.accounting.ledger import AtomLedger
from simulator.backends import BackendSelectionPolicy, BackendUnavailableError
from simulator.engine_pool import EngineWorkerTimeout, EngineWorkerUnavailable
from simulator.backend_names import (
    ANALYTICAL_BACKEND_ALIASES,
    ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
)
from simulator.campaigns import (
    CampaignEndCapMissing,
    CampaignManager,
    CampaignPressureSetpointRefusal,
    campaign_evolves_terminal_oxygen,
)
from simulator.battery.enums import Engine, ProprietaryEngineRefusal
from simulator.chemistry.kernel import (
    ChemistryIntent,
    ChemistryKernel,
    ProposalRejected,
    ProviderRegistry,
)
from simulator.condensation import KnudsenRegimeRefusal
from simulator.config import DEFAULT_DATA_DIR, load_config_bundle
from simulator.core import PoisonedHourError, PoisonedHourState
from simulator.diagnostics import wall_deposit_sticking_authority_status
from simulator.recipe_errors import MalformedRecipeError
from simulator.electrolysis import (
    MRE_MULTI_OXIDE_PARTITION_REFUSAL,
    MRE_RAW_MARGIN_REFUSAL,
)
from simulator.fidelity_vocabulary import (
    FidelityVocabularyTranslationError,
    UnknownFidelityVocabularyTokenError,
)
from simulator.melt_backend.alphamelts import AlphaMELTSBackend
from simulator.melt_backend.liquidus import LiquidusSolidusResult
from simulator.optimize.evaluate import (
    _crash_point_from_diagnostics,
    BackendUnavailableAbort,
    EngineBugAbort,
    EvaluationAbort,
    EvaluationInputError,
    FailureCategory,
    MASS_BALANCE_ABORT_PCT,
    ZERO_INPUT_BASIS_BREACH,
    _composition_target_constraints,
    evaluate,
)
from simulator.optimize.evalspec import DEFAULT_VAPOR_PRESSURE_PROVIDER_ID, cache_key
from simulator.optimize.objective import (
    ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
    ObjectiveProfileError,
    candidate_rank_key,
    cost_adjusted_objective_scores,
    declared_objective_definitions,
    objective_definitions,
    objective_importance_evidence,
    profile_scored_at_fidelity,
    resolved_execution_identity,
    scoring_profile_for_executed_spec,
    unrenormalized_study_scalar_weights,
)
from simulator.optimize.physics import (
    PhysicsConstraintSet,
    _catalog_activity_one_ceiling_pa,
)
from simulator.optimize.product_pools import forbidden_gates_for_pool
from simulator.optimize.profiles import ProfileValidationError, load_profile
from simulator.optimize.recipe import (
    C5_ALLOW_MRE_VOLTAGE_CAP_PATH,
    RecipePatch,
    RecipeSchema,
    c5_sampler_context,
    conditional_context_metadata,
)
from simulator.optimize.results_store import (
    ResultStore,
    _deserialize_run_reference,
    _json_dump,
    _json_load,
    _serialize_run_reference,
)
from simulator.pumping_cost import MARS_DATUM_AMBIENT_PA, estimate_subambient_pump_cost
from simulator.reduced_real_determinism import PT0NonFinitePayload
from simulator.run_executor import RunExecutor, campaign_stop_record
from simulator.runner import RunnerError, _force_builtin_vapor_pressure
from simulator.session import DecisionPolicy, SimSession, SimSessionConfig, drive_session
from simulator.state import (
    BatchRecord,
    CampaignPhase,
    EvaporationFlux,
    HourSnapshot,
    TERMINAL_OXYGEN_ROUTE_PHASES,
)
from simulator.vapour_rail.catalog import compile_vapour_rail_catalog
from simulator.vapour_rail.wall_saturation import resolve_wall_saturation
from simulator.transport_regime import TransportRegimeRefusal
from optimizer_fixtures import StubSmokeConstraintSet

# The ceramic-rump autouse wraps campaign_product_claim_keys at test time.
# Capture the shipped function at import so the gate pin can put it back.
# A C0 terminal-rump objective stays unclaimed only on this function.
_SHIPPED_CAMPAIGN_PRODUCT_CLAIM_KEYS = objective_module.campaign_product_claim_keys


def test_optimizer_trace_preserves_high_t_melt_activity_notice() -> None:
    notice = {
        "kind": "high_t_melt_activity_fallback",
        "authority": "extrapolated",
        "reason": "imcc_nonconvergence",
        "campaigns": ["C2A", "C4"],
    }
    execution = SimpleNamespace(
        simulator=SimpleNamespace(
            high_t_melt_activity_run_notice=lambda: notice
        )
    )

    payload = evaluate_module._cache_trace_payload(execution, None)

    assert payload["high_t_melt_activity_fallback_notice"] == notice
    assert "engine_version" not in payload


PO2_DEFAULT = ("campaigns", "C0b_p_cleanup", "pO2_mbar_default")
C6_WINDOW_REFUSAL = "c6_joint_thermodynamic_liquid_fraction_window_empty"


PROFILE = {
    "profile_id": "clean-silica-test",
    "profile_schema_version": "profile-schema-v1",
    "feedstock": "lunar_mare_low_ti",
    "objectives": [
        {
            "metric": "pure_silica_glass_kg",
            "sense": "max",
            "units": "kg",
            "weight": 0.4,
            "rationale": "test silica objective evidence",
        },
        {
            "metric": "oxygen_kg",
            "sense": "max",
            "units": "kg",
            "weight": 0.3,
            "rationale": "test oxygen objective evidence",
        },
        {
            "metric": ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
            "sense": "min",
            "units": "kWh",
            "weight": 0.15,
            "rationale": "test energy objective evidence",
        },
        {
            "metric": "duration_h",
            "sense": "min",
            "units": "h",
            "weight": 0.15,
            "rationale": "test duration objective evidence",
        },
    ],
    "constraints": {"gates": ["delivered_stream_purity"]},
    "run": {
        "campaign": "C0",
        "hours": 1,
        "mass_kg": 1000.0,
        "backend_name": "internal-analytical",
    },
    "fidelities": {"fast": {"backend_name": "internal-analytical", "hours": 1}},
    "seed_recipes": [
        {
            "id": "evaluate-c0-seed",
            "source_campaign": "C0",
            "patch": {"campaigns": {"C0": {"temp_range_C": [900, 950]}}},
        }
    ],
}


def _product_claiming_profile() -> dict:
    """C2A claims SiO2 glass and O2, so those rows stay on the score."""

    profile = copy.deepcopy(PROFILE)
    profile["run"] = {**profile["run"], "campaign": "C2A_continuous"}
    return profile


@dataclass
class FakeExecutor:
    execution: object | None = None
    exc: Exception | None = None
    calls: int = 0

    def execute(self, config: object) -> object:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        assert self.execution is not None
        self.config = config
        return self.execution


class VaporOverflowExecutor:
    calls: int = 0

    def execute(self, config: object) -> object:
        self.calls += 1
        _pow10_pressure_or_raise(
            400.0,
            species="SiO",
            field="P_reference_Pa",
        )
        raise AssertionError("vapor overflow path should raise before return")


class _Stage:
    def __init__(self, collected_kg: dict[str, float] | None = None) -> None:
        self.collected_kg = collected_kg or {}


class _EvalLedger:
    def mol_by_account(self, account: str | None = None):
        balances = {
            "process.cleaned_melt": {"CaO": 1.0},
            "terminal.slag": {"CaO": 1.0},
        }
        if account is None:
            return {key: dict(value) for key, value in balances.items()}
        return dict(balances.get(account, {}))


class _TerminalSiO2Ledger:
    def mol_by_account(self, account: str | None = None):
        balances = {
            "process.cleaned_melt": {"SiO2": 1.0},
            "terminal.slag": {"SiO2": 1.0},
        }
        if account is None:
            return {key: dict(value) for key, value in balances.items()}
        return dict(balances.get(account, {}))


class _MidRunCaOTerminalSiO2Ledger:
    def mol_by_account(self, account: str | None = None):
        balances = {
            "process.cleaned_melt": {"CaO": 1.0},
            "terminal.slag": {"SiO2": 1.0},
        }
        if account is None:
            return {key: dict(value) for key, value in balances.items()}
        return dict(balances.get(account, {}))


class _Sim:
    def __init__(
        self,
        *,
        backend_diagnostics: dict[str, object] | None = None,
        freeze_curve: dict[str, object] | None = None,
    ) -> None:
        self.atom_ledger = _EvalLedger()
        self.train = SimpleNamespace(
            stages=(
                _Stage(),
                _Stage(),
                _Stage(),
                _Stage({"SiO": 12.5}),
            )
        )
        self.record = SimpleNamespace(
            products_kg={"O2": 3.0, "Fe": 1.0},
            oxygen_stored_kg=2.5,
            oxygen_vented_kg=0.5,
            energy_electrical_plus_evaporation_kWh=44.0,
            total_hours=1,
        )
        self.energy_electrical_plus_evaporation_cumulative_kWh = 44.0
        self.melt = SimpleNamespace(hour=1)
        self._last_backend_diagnostics = backend_diagnostics or {}
        self._freeze_curve = freeze_curve
        self.kernel_curve_requests: list[dict[str, object]] = []

    def product_ledger(self) -> dict[str, float]:
        return dict(self.record.products_kg)

    def _terminal_rump_by_species(self) -> dict[str, float]:
        return {"CaO": 2.0}

    def _oxygen_terminal_partition_kg(self) -> dict[str, float]:
        return {"stored": 2.5, "vented": 0.5, "total": 3.0}

    def _freeze_gate_curve_from_kernel_liquidus(
        self,
        reasons: list[str],
        *,
        fO2_log: float,
        redox_state: object | None = None,
        temperature_C: float | None = None,
        pressure_bar: float | None = None,
        composition_mol_by_account: dict[str, dict[str, float]] | None = None,
    ) -> dict[str, object] | None:
        self.kernel_curve_requests.append(
            {
                "fO2_log": fO2_log,
                "temperature_C": temperature_C,
                "pressure_bar": pressure_bar,
                "composition_mol_by_account": composition_mol_by_account,
            }
        )
        if self._freeze_curve is None:
            reasons.append("test kernel liquidus unavailable")
            return None
        return dict(self._freeze_curve)

    @staticmethod
    def _interpolate_freeze_gate_curve(
        curve: dict[str, object],
        temperature_C: float,
    ) -> float:
        solidus_T_C = float(curve["solidus_T_C"])
        liquidus_T_C = float(curve["liquidus_T_C"])
        if temperature_C <= solidus_T_C:
            return 0.0
        if temperature_C >= liquidus_T_C:
            return 1.0
        return (temperature_C - solidus_T_C) / (liquidus_T_C - solidus_T_C)


def _snapshot(
    mass_balance_error_pct: float | None = 0.0,
    *,
    hour: int = 1,
    knudsen_regime_summary: dict[str, object] | None = None,
    mass_in_kg: float = 1000.0,
    mass_out_kg: float = 1000.0,
    mass_balance_error_category: str = "",
) -> HourSnapshot:
    if knudsen_regime_summary is None:
        knudsen_regime_summary = {
            "status": "ok",
            "regime": "viscous",
            "knudsen_number": 0.001,
            "segments": [
                {
                    "name": "hot_wall",
                    "regime": "viscous",
                    "knudsen_number": 0.001,
                }
            ],
        }
    snapshot = HourSnapshot(
        hour=hour,
        campaign=CampaignPhase.C2A,
        temperature_C=1600.0,
        mass_in_kg=mass_in_kg,
        mass_out_kg=mass_out_kg,
        mass_balance_error_pct=mass_balance_error_pct,
        knudsen_regime_summary=knudsen_regime_summary,
    )
    if mass_balance_error_category:
        setattr(snapshot, "mass_balance_error_category", mass_balance_error_category)
    return snapshot


def _trace(
    *,
    mixed_stream: bool = False,
    snapshots: tuple[HourSnapshot, ...] | None = None,
) -> SimpleNamespace:
    condensed = ({(3, "SiO"): 20.0},)
    if mixed_stream:
        condensed = ({(3, "SiO"): 19.0, (3, "Fe"): 2.0},)
    return SimpleNamespace(
        snapshots=snapshots or (_snapshot(),),
        product_ledger_kg={"SiO": 95.0},
        terminal_rump_by_species_kg={"CaO": 2.0},
        condensed_by_stage_species_delta=condensed,
        wall_deposit_by_segment_species_kg={("hot_wall", "SiO"): 0.0},
        wall_zone_by_segment={"hot_wall": "Hot"},
        wall_deposit_by_segment_species_delta=({},),
        wall_deposit_sticking_authority=wall_deposit_sticking_authority_status(
            {("hot_wall", "SiO"): 0.0},
            {},
        ),
    )


def test_raw_profile_mapping_unknown_key_raises_before_run() -> None:
    bad_profile = {**PROFILE, "brnach": "one"}
    executor = FakeExecutor(execution=_execution())

    with pytest.raises(ProfileValidationError, match="unknown profile key 'brnach'"):
        evaluate(
            RecipePatch({}),
            "lunar_mare_low_ti",
            "fast",
            profile=bad_profile,
            executor=executor,
        )

    assert executor.calls == 0


def _proprietary_optimizer_profile() -> dict:
    profile = copy.deepcopy(PROFILE)
    profile["run"]["backend_name"] = Engine.PROPRIETARY_REMOTE.value
    profile["fidelities"]["fast"]["backend_name"] = (
        Engine.PROPRIETARY_REMOTE.value
    )
    return profile


def test_proprietary_engine_is_refused_by_direct_evaluate_before_executor() -> None:
    executor = FakeExecutor(
        execution=_execution(backend_status="ok", backend_authoritative=True)
    )

    with pytest.raises(ProprietaryEngineRefusal):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=_proprietary_optimizer_profile(),
            executor=executor,
        )

    assert executor.calls == 0


def test_verify_imported_study_reaches_proprietary_evaluate_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from simulator.optimize import import_bundle as import_bundle_module

    candidate = {
        "cache_key": "cache-a",
        "candidate_id": "candidate-a",
        "patch_json": "{}",
    }
    monkeypatch.setattr(
        import_bundle_module,
        "verify_import_hashes",
        lambda root: {"verdict": "confirmed"},
    )
    monkeypatch.setattr(
        import_bundle_module,
        "_enforce_import_safety_caps",
        lambda root: {"leaderboard": [], "rows_by_cache_key": {}},
    )
    monkeypatch.setattr(
        import_bundle_module,
        "_selected_verification_candidates",
        lambda root, *, top_n, leaderboard: [candidate],
    )
    monkeypatch.setattr(
        import_bundle_module,
        "_load_profile",
        lambda path: _proprietary_optimizer_profile(),
    )
    monkeypatch.setattr(
        import_bundle_module,
        "_imported_claim",
        lambda candidate, imported_row: {"identity": {"cost_parameters": None}},
    )
    monkeypatch.setattr(import_bundle_module, "_load_json_object", lambda path: {})
    executor = FakeExecutor(
        execution=_execution(backend_status="ok", backend_authoritative=True)
    )
    monkeypatch.setattr(evaluate_module, "RunExecutor", lambda: executor)

    with pytest.raises(ProprietaryEngineRefusal):
        import_bundle_module.verify_imported_study(tmp_path)

    assert executor.calls == 0


def test_stale_melt_profile_refusal_returns_named_verdict() -> None:
    profile = _composition_eval_profile("residual_rump_at_stop")
    profile["constraints"]["gates"] = [
        *profile["constraints"]["gates"],
        "delivered_stream_purity",
    ]

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(execution=_execution()),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.STALE_PROFILE
    assert result.eval_spec is None
    assert result.cache_key is None
    assert "delivered_stream_purity" in result.notes[0]
    assert "residual_rump_at_stop" in result.notes[0]
    assert "FORCE_PROFILES=1" in result.notes[0]


def test_cleaned_melt_stage0_pool_soft_endpoint_sets_stop_partition() -> None:
    assert forbidden_gates_for_pool("cleaned_melt_at_stage0_exit") == (
        "delivered_stream_purity",
    )
    profile = _composition_eval_profile(
        "cleaned_melt_at_stage0_exit",
        target_id="stage0-clean-basalt-explore",
        oxides={
            "CaO": {
                "min": 0.0,
                "max": 50.0,
                "strict": False,
                "weight": 1.0,
            }
        },
    )
    window = profile["objectives"][0]["target"]["composition_window"]
    window["exploratory"] = True

    executor = FakeExecutor(execution=_execution())
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=executor,
    )

    assert result.feasible
    assert result.failure_category is None
    assert result.eval_spec is not None
    assert result.eval_spec.stop_at_stage0_exit is True
    assert executor.config.stop_at_stage0_exit is True
    score = result.objectives.as_mapping()[
        "composition_target:stage0-clean-basalt-explore"
    ]
    assert 0.0 < score < 1.0


def test_feasible_evaluate_trace_includes_knob_saturation_without_cache_key_change() -> None:
    patch = RecipePatch({("campaigns", "C0", "temp_range_C"): [20.0, 950.0]})
    result = evaluate(
        patch,
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(execution=_execution()),
    )

    assert result.feasible
    assert result.eval_spec is not None
    assert result.cache_key == cache_key(result.eval_spec)
    trace = result.run_reference.trace
    saturation = trace["knob_saturation"]
    assert saturation["schema_version"] == "knob-saturation-v1"
    assert saturation["red_flag"] is True
    assert saturation["pinned_count"] == 2
    assert {row["key"] for row in saturation["knobs"]} == {
        "campaigns.C0.temp_range_C[0]",
        "campaigns.C0.temp_range_C[1]",
    }


def _execution(
    *,
    status: str = "ok",
    trace: SimpleNamespace | None = None,
    mass_balance_error_pct: float = 0.0,
    snapshots: tuple[object, ...] | None = None,
    error_message: str = "",
    reason: str = "",
    per_hour: tuple[object, ...] | None = None,
    backend_status: str | None = None,
    backend_authoritative: bool | None = None,
    backend_diagnostics: dict[str, object] | None = None,
    freeze_curve: dict[str, object] | None = None,
    refusal_diagnostic: dict[str, object] | None = None,
) -> SimpleNamespace:
    per_hour_entries = per_hour
    if per_hour_entries is None and backend_status is not None:
        per_hour_entries = ({"backend_status": backend_status},)
    return SimpleNamespace(
        session=SimpleNamespace(),
        simulator=_Sim(
            backend_diagnostics=backend_diagnostics,
            freeze_curve=freeze_curve,
        ),
        snapshots=(
            snapshots
            if snapshots is not None
            else (_snapshot(mass_balance_error_pct),)
        ),
        trace=trace or _trace(),
        per_hour=per_hour_entries or (),
        backend_status=backend_status,
        backend_authoritative=backend_authoritative,
        status=status,
        error_message=error_message,
        reason=reason,
        refusal_diagnostic=refusal_diagnostic or {},
    )


def _valid_patch() -> RecipePatch:
    return RecipePatch({PO2_DEFAULT: 9.0})


def test_mars_deep_vacuum_pumping_gate_returns_typed_sc67_proposal() -> None:
    execution = _execution(backend_status="ok", backend_authoritative=True)
    deep = estimate_subambient_pump_cost(
        target_pressure_pa=1.0e-4,  # 1e-9 bar deep-vacuum point
        offgas_mol_per_s=0.02,
        duration_s=7.0 * 3600.0,
        ambient_pressure_pa=MARS_DATUM_AMBIENT_PA,
        gas_temperature_K=1500.0,
    )
    execution.simulator.record.cost_rollup = {
        "pumping_diagnostic": {
            "schema_version": "pumping-cost-rollup-v1",
            "status": "pumping_feasibility_unresolved",
            "feedstock_id": "mars_global_mgs1",
            "body": "mars",
            "ambient_pressure_pa": MARS_DATUM_AMBIENT_PA,
            "pumping_electrical_kWh": deep.energy_kWh,
            "feasible": None,
            "rows": [
                {
                    "hour": 1,
                    "target_pressure_pa": 1.0e-4,
                    "offgas_mol_per_s": 0.02,
                    "duration_s": 7.0 * 3600.0,
                    "gas_temperature_K": 1500.0,
                    **deep.to_json(),
                }
            ],
        }
    }

    result = evaluate(
        RecipePatch({}),
        "mars_global_mgs1",
        "fast",
        profile={**PROFILE, "feedstock": "mars_global_mgs1"},
        executor=FakeExecutor(execution=execution),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.PROPOSED
    assert result.requires_re_evaluation
    assert result.failing_gates == ("pumping_feasibility",)
    margin = result.feasibility_margins["pumping_feasibility"]
    assert margin.status == "available"
    assert margin.status_reason == "pumping_feasibility_unresolved"
    evidence = margin.status_payload["pumping_cost_evidence"]
    assert evidence["rows"][0]["required_pump_speed_m3_s"] == pytest.approx(
        2_494_338.7854,
        rel=1.0e-9,
    )
    proposal = margin.status_payload["pressure_proposal"]
    assert proposal["status"] == "proposed"
    assert proposal["feasibility_scope"] == "pumping_only"
    assert proposal["requires_full_recipe_species_re_evaluation"] is True
    assert proposal["rows"][0]["requested_target_pressure_pa"] == pytest.approx(1.0e-4)
    assert proposal["rows"][0]["proposed_target_pressure_pa"] == pytest.approx(
        MARS_DATUM_AMBIENT_PA
    )
    assert proposal["rows"][0]["pumping_cost_evidence"]["regime"] == "vent-free"
    assert proposal["rows"][0]["pumping_cost_evidence"]["energy_kWh"] == 0.0


def test_sc67_pressure_proposal_reports_mixed_failing_rows_as_partial() -> None:
    proposal = evaluate_module._pumping_pressure_proposal(
        {
            "body": "mars",
            "ambient_pressure_pa": MARS_DATUM_AMBIENT_PA,
            "rows": [
                {
                    "hour": 1,
                    "feasible": None,
                    "target_pressure_pa": 1.0e-4,
                    "offgas_mol_per_s": 0.02,
                    "duration_s": 3600.0,
                    "gas_temperature_K": 300.0,
                },
                {
                    "hour": 2,
                    "feasible": False,
                    "target_pressure_pa": 1.0e-4,
                    "offgas_mol_per_s": 0.02,
                    "duration_s": None,
                    "gas_temperature_K": 300.0,
                },
            ],
        }
    )

    assert proposal["status"] == "partial"
    assert proposal["failing_row_count"] == 2
    assert proposal["proposed_row_count"] == 1
    assert proposal["unavailable_row_count"] == 1
    assert proposal["rows"][0]["hour"] == 1
    assert proposal["unavailable_rows"] == [
        {
            "row_index": 1,
            "hour": 2,
            "reason": "pumping row inputs are incomplete or invalid",
        }
    ]


def test_sc67_pressure_proposal_does_not_call_missing_boundary_an_empty_set() -> None:
    proposal = evaluate_module._pumping_pressure_proposal(
        {
            "status": "refused",
            "reason": "missing-ambient-pressure",
            "body": "mars",
            "ambient_pressure_pa": math.nan,
            "rows": [
                {
                    "hour": 1,
                    "feasible": False,
                    "target_pressure_pa": 1.0e-4,
                }
            ],
        }
    )

    assert proposal["status"] == "unavailable"
    assert proposal["failing_row_count"] == 1
    assert proposal["proposed_row_count"] == 0
    assert proposal["unavailable_row_count"] == 1


def test_missing_pumping_rollup_recomputes_and_refuses_subambient_flow() -> None:
    pumping_snapshot = SimpleNamespace(
        hour=1,
        temperature_C=300.0,
        overhead=SimpleNamespace(
            pressure_mbar=1.0e-6,
            headspace_temperature_K=300.0,
        ),
        O2_vented_mol_hr=72.0,
        mass_balance_error_pct=0.0,
        mass_in_kg=1000.0,
        mass_out_kg=1000.0,
    )
    execution = _execution(
        snapshots=(pumping_snapshot,),
        backend_status="ok",
        backend_authoritative=True,
    )
    assert not hasattr(execution.simulator.record, "cost_rollup")

    result = evaluate(
        RecipePatch({}),
        "mars_global_mgs1",
        "fast",
        profile={**PROFILE, "feedstock": "mars_global_mgs1"},
        executor=FakeExecutor(execution=execution),
    )

    assert not result.feasible
    margin = result.feasibility_margins["pumping_feasibility"]
    evidence = margin.status_payload["pumping_cost_evidence"]
    assert evidence["evidence_source"] == "evaluate-recomputed-missing-rollup"
    assert evidence["status"] == "pumping_feasibility_unresolved"
    assert evidence["rows"][0]["target_pressure_pa"] == pytest.approx(1.0e-4)


def test_missing_pumping_rollup_certified_energy_reaches_objective() -> None:
    pumping_snapshot = SimpleNamespace(
        hour=1,
        temperature_C=300.0,
        overhead=SimpleNamespace(
            pressure_mbar=5.0,
            headspace_temperature_K=300.0,
            validated_line_conductance_m3_s=1.0,
        ),
        O2_vented_mol_hr=36.0,
        mass_balance_error_pct=0.0,
        mass_in_kg=1000.0,
        mass_out_kg=1000.0,
    )
    execution = _execution(
        snapshots=(pumping_snapshot,),
        backend_status="ok",
        backend_authoritative=True,
    )
    expected = estimate_subambient_pump_cost(
        target_pressure_pa=500.0,
        offgas_mol_per_s=0.01,
        duration_s=3600.0,
        ambient_pressure_pa=MARS_DATUM_AMBIENT_PA,
        gas_temperature_K=300.0,
        validated_line_conductance_m3_s=1.0,
    )

    result = evaluate(
        RecipePatch({}),
        "mars_global_mgs1",
        "fast",
        profile={**PROFILE, "feedstock": "mars_global_mgs1"},
        executor=FakeExecutor(execution=execution),
    )

    assert result.feasible
    assert result.objectives is not None
    assert result.objectives.as_mapping()[
        ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC
    ] == pytest.approx(44.0 + expected.energy_kWh)
    assert not hasattr(execution.simulator.record, "cost_rollup")


def test_malformed_ok_pumping_diagnostic_fails_closed() -> None:
    malformed = (
        {
            "status": "ok",
            "pumping_electrical_kWh": 0.0,
            "feasible": True,
            "rows": [],
        },
        {
            "status": "no_rows",
            "pumping_electrical_kWh": 99.0,
            "feasible": True,
            "rows": [],
        },
        {
            "status": "ok",
            "pumping_electrical_kWh": 0.0,
            "feasible": True,
            "rows": [{"feasible": True}],
        },
    )
    for diagnostic in malformed:
        execution = _execution(backend_status="ok", backend_authoritative=True)
        execution.simulator.record.cost_rollup = {
            "pumping_diagnostic": {
                "feedstock_id": "mars_global_mgs1",
                "body": "mars",
                "ambient_pressure_pa": MARS_DATUM_AMBIENT_PA,
                **diagnostic,
            }
        }

        result = evaluate(
            RecipePatch({}),
            "mars_global_mgs1",
            "fast",
            profile={**PROFILE, "feedstock": "mars_global_mgs1"},
            executor=FakeExecutor(execution=execution),
        )

        assert not result.feasible
        margin = result.feasibility_margins["pumping_feasibility"]
        assert margin.status_payload["pressure_proposal"]["status"] == "unavailable"


def test_pumping_gate_rejects_diagnostic_from_different_feedstock_body() -> None:
    execution = _execution(backend_status="ok", backend_authoritative=True)
    execution.simulator.record.cost_rollup = {
        "pumping_diagnostic": {
            "status": "no_rows",
            "feedstock_id": "lunar_mare_low_ti",
            "body": "moon",
            "ambient_pressure_pa": 1.3e-7,
            "pumping_electrical_kWh": 0.0,
            "feasible": True,
            "rows": [],
        }
    }

    result = evaluate(
        RecipePatch({}),
        "mars_global_mgs1",
        "fast",
        profile={**PROFILE, "feedstock": "mars_global_mgs1"},
        executor=FakeExecutor(execution=execution),
    )

    assert not result.feasible
    evidence = result.feasibility_margins["pumping_feasibility"].status_payload[
        "pumping_cost_evidence"
    ]
    assert evidence["reason"] == "pumping-diagnostic-environment-mismatch"
    from simulator.cost_energy import is_unavailable_quantity, unavailable_reason_of
    pumping_energy = evidence["pumping_electrical_kWh"]
    assert is_unavailable_quantity(pumping_energy)
    assert unavailable_reason_of(pumping_energy) == (
        "pumping-diagnostic-environment-mismatch"
    )
    mismatch = evidence["identity_mismatch"]
    assert mismatch["expected_feedstock_id"] == "mars_global_mgs1"
    assert mismatch["observed_feedstock_id"] == "lunar_mare_low_ti"


def test_pumping_gate_marks_unavailable_pressure_set_without_fabricated_proposal() -> None:
    execution = _execution(backend_status="ok", backend_authoritative=True)
    execution.simulator.record.cost_rollup = {
        "pumping_diagnostic": {
            "schema_version": "pumping-cost-rollup-v1",
            "status": "refused",
            "reason": "missing-ambient-pressure",
            "feedstock_id": "lunar_mare_low_ti",
            "body": "",
            "ambient_pressure_pa": math.nan,
            "pumping_electrical_kWh": 0.0,
            "feasible": False,
            "rows": [],
        }
    }

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(execution=execution),
    )

    assert not result.feasible
    margin = result.feasibility_margins["pumping_feasibility"]
    proposal = margin.status_payload["pressure_proposal"]
    assert proposal["status"] == "unavailable"
    assert proposal["reason"] == "pumping rows unavailable"
    assert proposal["proposed_row_count"] == 0
    assert proposal["unavailable_rows"] == []


def _real_backend_profile() -> dict:
    return {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }


def _available_real_backend_execution(**kwargs: object) -> SimpleNamespace:
    return _execution(
        backend_status="ok",
        backend_authoritative=True,
        **kwargs,
    )


def _clamped_kernel_equilibrium():
    return diagnostics_to_equilibrium(
        LiquidusDiagnostics(
            phases_present=("liq",),
            phase_masses_kg={"liq": 1.0},
            liquid_fraction=1.0,
            fO2_log=-9.0,
            backend_status="ok",
            backend_diagnostics={
                "operating_point_clamped": True,
                "operating_point_transport": "subprocess",
                "temperature_clamped": True,
                "pressure_clamped": True,
                "requested_temperature_C": 650.0,
                "requested_pressure_bar": 1.0e-6,
                "solved_temperature_C": 800.0,
                "solved_pressure_bar": 1.0,
                "authoritative_for_requested_conditions": False,
                "authoritative_for_solved_conditions": True,
            },
        ),
        {
            "temperature_C": 650.0,
            "pressure_bar": 1.0e-6,
            "fO2_log": -9.0,
        },
    )


def _non_finite_payload_fixture(*, non_finite: bool):
    executor = FakeExecutor(
        exc=PT0NonFinitePayload(
            "non-finite value in PT-0 payload at $.SCSS_ppm: inf"
        )
        if non_finite
        else None,
        execution=None if non_finite else _available_real_backend_execution(),
    )
    return evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=executor,
    )


def _assert_synthetic_not_run_reference(run_reference: object | None) -> None:
    assert run_reference is not None
    assert getattr(run_reference, "backend_status") == "not_run"
    assert getattr(run_reference, "backend_authoritative") is False
    trace = getattr(run_reference, "trace")
    assert isinstance(trace, dict)
    assert trace["backend_status"] == "not_run"
    assert trace["backend_authoritative"] is False
    assert trace["execution_status"] == "not_run"
    assert trace["runtime_status"] == "not_run"
    assert trace["backend_real_active"] is False
    assert trace["degradation_reason"] == "not_run"


def _inventory_overdraw_fixture(*, overdraw_kg: float | None):
    exc = None
    if overdraw_kg is not None:
        exc = ProposalRejected(
            "insufficient available 'FeO' in normal account "
            "'process.cleaned_melt': balance would be "
            f"-{overdraw_kg:.12g} kg"
        )
    executor = FakeExecutor(
        exc=exc,
        execution=None if exc is not None else _available_real_backend_execution(),
    )
    return evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=executor,
    )


def _backend_availability_fixture(*, available: bool):
    executor = FakeExecutor(
        execution=_available_real_backend_execution() if available else None,
        exc=None if available else BackendUnavailableError("missing binary"),
    )
    return evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=executor,
    )


def _mass_balance_gate_profile() -> dict:
    return {
        **PROFILE,
        "constraints": {"gates": ["furnace_temperature"]},
    }


def _with_prototype_crmn_alpha_fallback(config):
    setpoints = dict(config.setpoints)
    kernel_config = dict(setpoints.get("chemistry_kernel", {}) or {})
    # Pending t-194 grounded Cr/Mn alphas; alpha=1.0 prototype fallback.
    kernel_config["allow_unmeasured_alpha_fallback"] = True
    setpoints["chemistry_kernel"] = kernel_config
    return replace(config, setpoints=setpoints)


class AlphaFallbackRunExecutor(RunExecutor):
    def execute(self, config):
        # This fixture asserts a one-window extraction report. A C0 start
        # now drives the later steps; bound this executor to the authored
        # hours so the report stays the window under test.
        if getattr(config, "until_campaign_complete", False):
            config = replace(config, until_campaign_complete=False)
        return super().execute(_with_prototype_crmn_alpha_fallback(config))


@dataclass
class ProductionMassBalanceReplayExecutor:
    mass_balance_error_pct: float | None = 0.0
    mass_in_kg: float | None = None
    mass_out_kg: float | None = None
    mass_balance_error_category: str = ""
    calls: int = 0
    execution: object | None = None

    def execute(self, config: object) -> object:
        self.calls += 1
        # Mass-balance replay patches the first snapshot of one authored
        # window. A C0 start would otherwise drive every later step.
        if getattr(config, "until_campaign_complete", False):
            config = replace(config, until_campaign_complete=False)
        execution = RunExecutor().execute(_with_prototype_crmn_alpha_fallback(config))
        snapshots = tuple(getattr(execution, "snapshots", ()))
        assert snapshots
        overrides = {"mass_balance_error_pct": self.mass_balance_error_pct}
        if self.mass_in_kg is not None:
            overrides["mass_in_kg"] = self.mass_in_kg
        if self.mass_out_kg is not None:
            overrides["mass_out_kg"] = self.mass_out_kg
        first = replace(snapshots[0], **overrides)
        if self.mass_balance_error_category:
            setattr(
                first,
                "mass_balance_error_category",
                self.mass_balance_error_category,
            )
        patched_snapshots = (first, *snapshots[1:])
        self.execution = replace(execution, snapshots=patched_snapshots)
        return self.execution


@dataclass
class ProductionMassBalanceRealPathExecutor:
    mass_balance_error_pct: float | None = None
    mass_in_kg: float = 0.0
    mass_out_kg: float = 1.0
    mass_balance_error_category: str = "zero_input_basis_breach"
    calls: int = 0
    execution: object | None = None

    def execute(self, config: object) -> object:
        self.calls += 1
        # The breach is marked on the first snapshot of the authored window.
        # A C0 start would otherwise drive every later step, same as the
        # replay executor above.
        if getattr(config, "until_campaign_complete", False):
            config = replace(config, until_campaign_complete=False)
        config = _with_prototype_crmn_alpha_fallback(config)
        session = SimSession()
        session.start(config)
        sim = session.simulator
        original_step = sim.step

        def marked_step() -> HourSnapshot:
            snapshot = original_step()
            marked = replace(
                snapshot,
                mass_balance_error_pct=self.mass_balance_error_pct,
                mass_in_kg=self.mass_in_kg,
                mass_out_kg=self.mass_out_kg,
            )
            if self.mass_balance_error_category:
                setattr(
                    marked,
                    "mass_balance_error_category",
                    self.mass_balance_error_category,
                )
            sim.record.snapshots[-1] = marked
            return marked

        sim.step = marked_step
        self.execution = RunExecutor().execute_session(
            session,
            hours=int(getattr(config, "hours")),
        )
        return self.execution


def _knudsen_gate_profile() -> dict:
    return {
        **PROFILE,
        "constraints": {"gates": ["knudsen_viscous"]},
        "run": {
            **PROFILE["run"],
            "campaign": "C2A_continuous",
            "hours": 24,
        },
        "fidelities": {
            "fast": {
                "backend_name": "internal-analytical",
                "hours": 24,
            }
        },
        "seed_recipes": [
            {
                "id": "pc-extract-na-shape",
                "source_campaign": "C2A_continuous",
                "patch": {
                    "campaigns": {
                        "C2A_continuous": {
                            "p_total_mbar": [5, 15],
                            "p_total_mbar_default": 10,
                            "temp_range_C": [1050, 1600],
                        }
                    }
                },
            }
        ],
    }


def _knudsen_no_flow_profile() -> dict:
    return {
        **PROFILE,
        "constraints": {"gates": ["knudsen_viscous"]},
    }


def test_profile_campaign_setting_respects_plural_source_campaigns() -> None:
    profile = _knudsen_gate_profile()
    seed = dict(profile["seed_recipes"][0])
    seed.pop("source_campaign")
    seed["source_campaigns"] = ["C2A_continuous"]
    profile["seed_recipes"] = [seed]

    assert (
        evaluate_module._profile_campaign_setting(
            profile,
            "C2A_continuous",
            "p_total_mbar_default",
        )
        == 10
    )
    assert (
        evaluate_module._profile_campaign_setting(
            profile,
            "C4",
            "p_total_mbar_default",
        )
        is None
    )


def _hand_knudsen_number(
    pressure_mbar: float,
    gas_temperature_C: float,
) -> float:
    boltzmann_j_k = 1.380649e-23
    n2_collision_diameter_m = 3.798e-10  # BUG-013: grounded BSL Table E.1 sigma
    gas_temperature_k = gas_temperature_C + 273.15
    pressure_pa = pressure_mbar * 100.0
    pipe_diameter_m = 0.12
    mean_free_path_m = (
        boltzmann_j_k
        * gas_temperature_k
        / (
            math.sqrt(2.0)
            * math.pi
            * n2_collision_diameter_m**2
            * pressure_pa
        )
    )
    return mean_free_path_m / pipe_diameter_m


def _hand_knudsen_number_10_mbar_1600c() -> float:
    return _hand_knudsen_number(10.0, 1600.0)


def _hand_knudsen_number_5_mbar_1600c() -> float:
    return _hand_knudsen_number(5.0, 1600.0)


def _flow_present_missing_knudsen_snapshot() -> HourSnapshot:
    snapshot = _snapshot(knudsen_regime_summary={})
    snapshot.evap_flux.species_kg_hr = {"Na": 1.0}
    snapshot.evap_flux.total_kg_hr = 1.0
    snapshot.condensed_by_stage_species_delta = {(4, "Na"): 1.0}
    return snapshot


def _zero_overhead_flow_snapshot(*, marked: bool = True) -> HourSnapshot:
    summary = (
        {
            "status": "not_applicable",
            "reason": "not-applicable-zero-overhead-flow",
            "provenance": "not-applicable-zero-overhead-flow",
        }
        if marked
        else {}
    )
    snapshot = _snapshot(knudsen_regime_summary=summary)
    snapshot.evap_flux.species_kg_hr = {}
    snapshot.evap_flux.total_kg_hr = 0.0
    snapshot.condensed_by_stage_species_delta = {}
    snapshot.wall_deposit_by_segment_species_delta = {}
    for name in (
        "O2_vented_kg_hr",
        "O2_vented_mol_hr",
        "melt_offgas_O2_mol_hr",
        "mre_anode_O2_mol_hr",
    ):
        setattr(snapshot, name, 0.0)
    return snapshot


def test_batch_global_knudsen_summary_feeds_finite_physics_gate() -> None:
    expected_kn = _hand_knudsen_number_10_mbar_1600c()
    assert expected_kn == pytest.approx(3.3627904232901555e-4)
    trace = _trace(
        snapshots=(
            _snapshot(
                knudsen_regime_summary={
                    "status": "ok",
                    "knudsen_regime": "viscous",
                    "knudsen_number": expected_kn,
                    "regime_factor": expected_kn / (expected_kn + 0.01),
                    "warnings": (),
                }
            ),
        )
    )

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=_knudsen_gate_profile(),
        executor=FakeExecutor(
            _execution(
                trace=trace,
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    margin = result.feasibility_margins["knudsen_viscous"]
    assert margin.feasible
    assert margin.observed == pytest.approx(expected_kn)
    assert 2.0e-4 < margin.observed < 8.0e-4
    assert margin.detail.startswith("fallback:global-summary")
    assert "global_pipe" in margin.detail


def test_measured_segment_knudsen_margin_keeps_measured_detail() -> None:
    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=_knudsen_gate_profile(),
        executor=FakeExecutor(
            _execution(
                trace=_trace(),
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    margin = result.feasibility_margins["knudsen_viscous"]
    assert margin.feasible
    assert margin.observed == pytest.approx(0.001)
    assert not margin.detail.startswith("fallback:")
    assert "hot_wall" in margin.detail


def test_repro_profile_flow_present_empty_snapshot_knudsen_fails_closed() -> None:
    profile = _knudsen_gate_profile()
    del profile["seed_recipes"][0]["patch"]["campaigns"]["C2A_continuous"][
        "p_total_mbar_default"
    ]
    trace = _trace(snapshots=(_flow_present_missing_knudsen_snapshot(),))

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(
            _execution(
                trace=trace,
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    margin = result.feasibility_margins["knudsen_viscous"]
    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert not margin.feasible
    assert margin.margin == -math.inf
    assert margin.observed == math.inf
    assert margin.detail.startswith("population-bug-missing-overhead-flow-state:")
    assert "flow present but knudsen_regime_summary absent" in margin.detail
    assert "fallback:eval-inputs" not in margin.detail


def test_zero_overhead_flow_knudsen_snapshot_is_not_applicable_pass(
    tmp_path,
) -> None:
    trace = _trace(snapshots=(_zero_overhead_flow_snapshot(marked=True),))
    profile = _knudsen_no_flow_profile()
    profile["run"] = {**profile["run"], "backend_name": "alphamelts"}
    profile["fidelities"] = {
        "fast": {"backend_name": "alphamelts", "hours": 1}
    }
    execution = _execution(
        trace=trace,
        backend_status="ok",
        backend_authoritative=True,
        backend_diagnostics={
            "backend_name": "alphamelts",
            "engine_version": "petthermotools 1.2.3",
        },
    )
    execution.session._config = SimpleNamespace(backend_name="alphamelts")

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(execution),
    )

    assert result.feasible
    assert result.failure_category is None
    margin = result.feasibility_margins["knudsen_viscous"]
    assert margin.feasible
    assert margin.margin == pytest.approx(0.01)
    assert margin.observed == pytest.approx(0.0)
    assert margin.detail.startswith("not-applicable-zero-overhead-flow:")
    assert "zero_overhead_flow" in margin.detail

    assert result.eval_spec is not None
    store = ResultStore(
        tmp_path / "knudsen-results.sqlite",
        current_code_version=result.eval_spec.code_version,
        current_data_digests=result.eval_spec.data_digests,
    )
    assert result.run_reference is not None
    assert result.run_reference.backend_name == "alphamelts"
    assert result.run_reference.evidence_class == "melts"
    assert result.run_reference.certification_allowed is True
    closure = {"status": "closed", "mass_balance_error_pct": 0.0}
    closed_product_summary = dict(result.run_reference.product_summary)
    product_yield_table = dict(closed_product_summary.get("product_yield_table") or {})
    product_yield_table["mass_closure"] = closure
    closed_product_summary["mass_closure"] = closure
    closed_product_summary["product_yield_table"] = product_yield_table
    storable = replace(
        result,
        run_reference=replace(
            result.run_reference,
            product_summary=closed_product_summary,
        ),
    )
    store.store(result.eval_spec, storable, created_at="2026-06-11T00:00:00Z")
    loaded = store.fetch(result.cache_key)
    assert loaded is not None
    loaded_margin = loaded.feasibility_margins["knudsen_viscous"]
    assert loaded_margin.detail == margin.detail
    assert loaded_margin.observed == pytest.approx(0.0)


def test_zero_overhead_flow_requires_marker_not_dataclass_defaults() -> None:
    trace = _trace(snapshots=(_zero_overhead_flow_snapshot(marked=False),))

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=_knudsen_no_flow_profile(),
        executor=FakeExecutor(
            _execution(
                trace=trace,
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    margin = result.feasibility_margins["knudsen_viscous"]
    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert not margin.feasible
    assert margin.detail.startswith("population-bug-missing-overhead-flow-state:")
    assert "not-applicable-zero-overhead-flow" not in margin.detail


def test_extraction_not_attempted_round_trips_through_result_store(tmp_path) -> None:
    snapshot = replace(_snapshot(), temperature_C=600.0)
    setattr(snapshot, "solidus_T_C", 950.0)
    trace = _trace(snapshots=(snapshot,))
    trace.product_ledger_kg = {}
    trace.terminal_rump_by_species_kg = {"SiO2": 1000.0}
    trace.condensed_by_stage_species_delta = ({},)
    profile = {
        **PROFILE,
        "constraints": {
            "gates": [
                "delivered_stream_purity",
                "extraction_completeness",
            ],
        },
    }

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(
            _execution(
                trace=trace,
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    margins = result.feasibility_margins
    purity_margin = margins["delivered_stream_purity"]
    assert purity_margin.status == "not-attempted"
    assert purity_margin.output_status == "not_attempted"
    assert purity_margin.status_reason == "not-attempted-no-volatilization"
    assert purity_margin.status_payload["diagnostic_only"] is True
    assert purity_margin.status_payload["predicate"] == "melt_never_reached_solidus"
    extraction_margin = margins["extraction_completeness"]
    assert extraction_margin.status == "unavailable"
    assert extraction_margin.observed is None
    assert "SiO" in extraction_margin.detail

    assert result.eval_spec is not None
    assert result.run_reference is not None
    closure = {"status": "closed", "mass_balance_error_pct": 0.0}
    closed_product_summary = dict(result.run_reference.product_summary)
    closed_product_summary["mass_closure"] = closure
    storable = replace(
        result,
        run_reference=replace(
            result.run_reference,
            product_summary=closed_product_summary,
        ),
    )
    store = ResultStore(
        tmp_path / "not-attempted-results.sqlite",
        current_code_version=result.eval_spec.code_version,
        current_data_digests=result.eval_spec.data_digests,
    )
    store.store(result.eval_spec, storable, created_at="2026-06-11T00:00:00Z")
    loaded = store.fetch(result.cache_key)

    assert loaded is not None
    loaded_purity = loaded.feasibility_margins["delivered_stream_purity"]
    assert loaded_purity.status == "not-attempted"
    assert loaded_purity.output_status == "not_attempted"
    assert loaded_purity.status_reason == "not-attempted-no-volatilization"
    assert loaded_purity.status_payload["diagnostic_only"] is True
    assert loaded_purity.status_payload["predicate"] == "melt_never_reached_solidus"
    loaded_extraction = loaded.feasibility_margins["extraction_completeness"]
    assert loaded_extraction.status == "unavailable"
    assert loaded_extraction.observed is None
    assert "SiO" in loaded_extraction.detail


def test_below_solidus_with_routed_flow_is_honest_infeasible() -> None:
    snapshot = replace(_snapshot(), temperature_C=100.0)
    setattr(snapshot, "solidus_T_C", 950.0)
    snapshot.evap_flux.species_kg_hr = {"SiO": 0.9, "Fe": 0.1}
    snapshot.evap_flux.total_kg_hr = 1.0
    snapshot.condensed_by_stage_species_delta = {(3, "SiO"): 0.9, (3, "Fe"): 0.1}
    trace = _trace(mixed_stream=True, snapshots=(snapshot,))
    trace.product_ledger_kg = {}
    trace.terminal_rump_by_species_kg = {"SiO2": 1000.0}
    trace.condensed_by_stage_species_delta = ({(3, "SiO"): 0.9, (3, "Fe"): 0.1},)
    profile = {
        **PROFILE,
        "constraints": {
            "gates": [
                "delivered_stream_purity",
                "extraction_completeness",
            ],
        },
    }

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(
            _execution(
                trace=trace,
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    purity = result.feasibility_margins["delivered_stream_purity"]
    assert purity.feasible
    assert purity.margin < 0.0
    assert purity.status == "warning"
    assert purity.output_status == "provisional"
    assert "not-attempted-no-volatilization" not in purity.detail
    extraction = result.feasibility_margins["extraction_completeness"]
    assert not extraction.feasible
    assert extraction.status == "unavailable"
    assert extraction.observed is None
    assert "not-attempted-no-volatilization" not in extraction.detail


@pytest.mark.parametrize(
    ("knudsen_number", "expected_regime"),
    [
        (0.0, "viscous"),
        (math.nextafter(0.01, 0.0), "viscous"),
        (0.01, "transitional"),
        (1.0, "transitional"),
        (math.nextafter(10.0, 0.0), "transitional"),
        (10.0, "free_molecular"),
        (1e6, "free_molecular"),
    ],
)
def test_optimizer_knudsen_regime_boundary_pin(
    knudsen_number: float,
    expected_regime: str,
) -> None:
    assert evaluate_module._knudsen_summary_regime(
        {}, knudsen_number
    ) == expected_regime


def test_optimizer_knudsen_summary_uses_owner_and_refuses_negative() -> None:
    regime_source = inspect.getsource(evaluate_module._knudsen_summary_regime)
    assert "0.01" not in regime_source
    assert "10.0" not in regime_source

    prepared, missing_reason = evaluate_module._knudsen_summary_with_segment(
        {"knudsen_number": -1.0}, 7
    )

    assert prepared is None
    assert missing_reason == (
        "snapshot 7 missing overhead flow state: knudsen regime unavailable"
    )


def test_flow_present_missing_knudsen_summary_fails_closed() -> None:
    trace = _trace(snapshots=(_flow_present_missing_knudsen_snapshot(),))

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=_knudsen_no_flow_profile(),
        executor=FakeExecutor(
            _execution(
                trace=trace,
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    margin = result.feasibility_margins["knudsen_viscous"]
    assert not margin.feasible
    assert margin.margin == -math.inf
    assert margin.observed == math.inf
    assert margin.detail.startswith("population-bug-missing-overhead-flow-state:")
    assert "missing overhead flow state" in margin.detail
    assert "not-applicable-zero-overhead-flow" not in margin.detail


@pytest.mark.parametrize("flow_value", [math.nan, math.inf])
def test_nonfinite_flow_scalar_missing_knudsen_summary_fails_closed(
    flow_value: float,
) -> None:
    snapshot = _snapshot(knudsen_regime_summary={})
    setattr(snapshot, "O2_vented_mol_hr", flow_value)
    trace = _trace(snapshots=(snapshot,))

    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=_knudsen_no_flow_profile(),
        executor=FakeExecutor(
            _execution(
                trace=trace,
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    margin = result.feasibility_margins["knudsen_viscous"]
    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert not margin.feasible
    assert margin.detail.startswith("population-bug-missing-overhead-flow-state:")
    assert "fallback:eval-inputs" not in margin.detail
    assert "not-applicable-zero-overhead-flow" not in margin.detail


def test_knudsen_eval_input_fallback_does_not_fabricate_temperature() -> None:
    """SC-170 F: missing gas T must not become a measured 1500 C summary.

    When pressure is present but temperature is absent, defaulting T to
    1500 C produces status=ok, regime=viscous, provenance
    fallback:eval-inputs. The missing-summary refusal then cannot fire
    because a summary is present. Preserve the fallback when T is a
    real candidate; decline when it is not.
    """
    spec_missing_t = SimpleNamespace(
        campaign="NOPE",
        runtime_campaign_overrides={"NOPE": {"p_total_mbar_default": 10.0}},
    )
    assert evaluate_module._knudsen_summary_from_eval_inputs(
        spec=spec_missing_t,
        profile=None,
        run_config=None,
    ) is None

    spec_measured_t = SimpleNamespace(
        campaign="NOPE",
        runtime_campaign_overrides={
            "NOPE": {
                "p_total_mbar_default": 10.0,
                "gas_temperature_C": 1600.0,
            }
        },
    )
    summary = evaluate_module._knudsen_summary_from_eval_inputs(
        spec=spec_measured_t,
        profile=None,
        run_config=None,
    )
    assert summary is not None
    assert summary["provenance"] == evaluate_module.KNUDSEN_FALLBACK_EVAL_INPUTS
    assert summary["gas_temperature_C"] == pytest.approx(1600.0)


def test_finite_float_mapping_refuses_mixed_nonfinite_composition() -> None:
    """SC-170 G: a present inf species must not drop out of a composition.

    {SiO2: 10, FeO: inf} became {SiO2: 10}, which is truthy, so
    _assess_rump_terminal skipped missing_crash_point_composition.
    All-non-finite already yielded empty; only the mixed case launders.
    """
    assert evaluate_module._finite_float_mapping({"SiO2": 10.0, "FeO": 2.0}) == {
        "SiO2": 10.0,
        "FeO": 2.0,
    }
    assert evaluate_module._finite_float_mapping(
        {"SiO2": float("inf"), "FeO": float("nan")}
    ) is None
    assert evaluate_module._finite_float_mapping(
        {"SiO2": 10.0, "FeO": float("inf")}
    ) is None
    crash = {
        "temperature_C": 1600.0,
        "pressure_bar": 1e-6,
        "fO2_log": -9.0,
        "composition_mol": {"SiO2": 10.0, "FeO": float("inf")},
    }
    assert evaluate_module._crash_point_composition_mol_by_account(
        crash, None
    ) is None


def test_zero_input_extraction_completeness_is_named_and_serializable(tmp_path) -> None:
    green_profile = {
        **PROFILE,
        "constraints": {
            "gates": ["extraction_completeness"],
            "target_species": ["CrO2"],
        },
    }
    green = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=green_profile,
        executor=AlphaFallbackRunExecutor(),
    )
    green_margin = green.feasibility_margins["extraction_completeness"]
    green_target = green.run_reference.product_summary["extraction_completeness"][
        "targets"
    ]["CrO2"]
    assert green.run_reference.trace is not None
    assert green_target["status"] == "reported"
    assert "denominator_target_equiv_mol=" in green_margin.detail
    assert "not-applicable" not in green_margin.detail

    poison_profile = {
        **green_profile,
        "feedstock": "lunar_highlands_lhs1",
    }
    result = evaluate(
        RecipePatch({}),
        "lunar_highlands_lhs1",
        "fast",
        profile=poison_profile,
        executor=AlphaFallbackRunExecutor(),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    margin = result.feasibility_margins["extraction_completeness"]
    assert not margin.feasible
    assert margin.margin == -math.inf
    assert margin.observed is None
    assert margin.status == "unavailable"
    assert "target element Cr" in margin.detail
    assert result.failing_gates == ("extraction_completeness",)
    target = result.run_reference.product_summary["extraction_completeness"][
        "targets"
    ]["CrO2"]
    assert target["status"] == "insufficient-evidence"
    assert "target element Cr" in target["reason"]

    assert result.eval_spec is not None
    store = ResultStore(
        tmp_path / "extraction-results.sqlite",
        current_code_version=result.eval_spec.code_version,
        current_data_digests=result.eval_spec.data_digests,
    )
    store.store(result.eval_spec, result, created_at="2026-06-11T00:00:00Z")


def test_nonzero_extraction_completeness_margin_is_hand_pinned() -> None:
    constraints = PhysicsConstraintSet(active_gates=("extraction_completeness",))
    trace = _trace()
    trace.terminal_rump_by_species_kg = {"SiO2": 1.0}
    trace.yield_disposition_fraction_table_rows = (
        {
            "element": "Si",
            "destination_mol_atoms": {
                "product_condensed": 2154.98,
                "offgas_vented": 100.0,
                "wall_deposit": 100.0,
                "melt_retained": 16.6436,
            },
        },
    )
    result = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        constraints=constraints,
        executor=FakeExecutor(_execution(trace=trace)),
    )

    assert result.feasible
    margin = result.feasibility_margins["extraction_completeness"]
    assert margin.feasible
    expected_left_melt_fraction = 2354.98 / 2371.6236
    assert margin.observed == pytest.approx(expected_left_melt_fraction)
    assert margin.margin == pytest.approx(expected_left_melt_fraction - 0.95)
    target = result.run_reference.product_summary["extraction_completeness"][
        "targets"
    ]["SiO"]
    assert target["captured_basis_completeness_fraction"] == pytest.approx(
        0.9923358418656291
    )
    assert target["terminal_offgas_target_equiv_mol"] == pytest.approx(100.0)
    assert target["wall_deposit_target_equiv_mol"] == pytest.approx(100.0)


def test_extraction_disposition_survives_study_cache_round_trip(tmp_path) -> None:
    profile = {
        **PROFILE,
        "profile_id": "yield-disposition-cache-round-trip",
        "constraints": {
            "gates": ["extraction_completeness"],
            "target_species": ["SiO"],
        },
    }
    constraints = PhysicsConstraintSet(
        active_gates=("extraction_completeness",),
        target_species=("SiO",),
    )
    trace = _trace()
    trace.yield_disposition_fraction_table_rows = (
        {
            "element": "Si",
            "destination_mol_atoms": {
                "product_condensed": 99.0,
                "melt_retained": 1.0,
            },
            "unused_projection_detail": "not retained in study cache",
        },
    )
    trace.extraction_completeness_by_target = {
        "SiO": {"completeness_fraction": 0.01}
    }
    trace.backend_name = "internal-analytical"
    trace.backend_status = "diagnostic_stub"
    trace.backend_authoritative = False
    trace.evidence_class = ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    trace.certification_allowed = False
    execution = _execution(
        trace=trace,
        backend_status="diagnostic_stub",
        backend_authoritative=False,
    )
    execution.session._config = SimpleNamespace(backend_name="internal-analytical")

    fresh = evaluate(
        RecipePatch({}),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        constraints=constraints,
        executor=FakeExecutor(execution=execution),
    )

    assert fresh.feasible
    assert fresh.eval_spec is not None
    fresh_margin = fresh.feasibility_margins["extraction_completeness"]
    assert fresh_margin.observed == pytest.approx(0.99)

    assert fresh.run_reference is not None
    closure = {"status": "closed", "mass_balance_error_pct": 0.0}
    product_summary = dict(fresh.run_reference.product_summary)
    product_yield_table = dict(product_summary.get("product_yield_table") or {})
    product_yield_table["mass_closure"] = closure
    product_summary["mass_closure"] = closure
    product_summary["product_yield_table"] = product_yield_table
    storable = replace(
        fresh,
        run_reference=replace(
            fresh.run_reference,
            product_summary=product_summary,
        ),
    )
    light = study_module._strip_heavy_result(storable)
    assert light.run_reference is not None
    light_trace = light.run_reference.trace
    assert light_trace["yield_disposition_fraction_table_rows"] == [
        {
            "element": "Si",
            "destination_mol_atoms": {
                "product_condensed": 99.0,
                "melt_retained": 1.0,
            },
        }
    ]
    assert "extraction_completeness_by_target" not in light_trace

    store = ResultStore(tmp_path / "cache.sqlite")
    store.store(fresh.eval_spec, light, created_at="round-trip")
    cached = store.lookup(fresh.eval_spec)

    assert cached is not None
    assert cached.run_reference is not None
    rebound = constraints.extraction_completeness(
        SimpleNamespace(**dict(cached.run_reference.trace))
    )
    assert rebound.observed == pytest.approx(fresh_margin.observed)
    assert study_module._cached_extraction_completion_feasible(cached, constraints)
    candidate = study_module.Candidate("round-trip", RecipePatch({}))
    assert study_module._lookup_cached(
        candidate,
        profile,
        "lunar_mare_low_ti",
        "fast",
        RecipeSchema(),
        store,
        constraints,
    ) is not None
    records = study_module._records_from_cache_sqlite(
        tmp_path,
        RecipeSchema(),
        profile=profile,
        feedstock="lunar_mare_low_ti",
        fidelity="fast",
        constraints=constraints,
    )
    assert len(records) == 1
    assert records[0].cache_hit

    errored_trace = {
        **dict(light.run_reference.trace),
        "yield_disposition_fraction_table_error": "projection unavailable",
    }
    errored = replace(
        storable,
        run_reference=replace(storable.run_reference, trace=errored_trace),
    )
    error_store = ResultStore(tmp_path / "error-cache.sqlite")
    error_store.store(
        fresh.eval_spec,
        study_module._strip_heavy_result(errored),
        created_at="error",
    )
    loaded_error = error_store.lookup(fresh.eval_spec)
    assert loaded_error is not None
    assert loaded_error.run_reference is not None
    assert loaded_error.run_reference.trace["yield_disposition_fraction_table_error"] == (
        "projection unavailable"
    )
    assert not study_module._cached_extraction_completion_feasible(
        loaded_error,
        constraints,
    )


def test_stub_smoke_constraint_set_skips_missing_knudsen_gate_boundary() -> None:
    trace = _trace(snapshots=(_snapshot(knudsen_regime_summary={}),))

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        constraints=StubSmokeConstraintSet(),
        executor=FakeExecutor(_execution(trace=trace)),
    )

    assert result.feasible
    assert result.failure_category is None
    assert tuple(result.feasibility_margins) == ("stub_smoke",)


def _crash_diagnostics(temperature_C: float = 1100.0) -> dict[str, object]:
    return {
        "backend_status": "out_of_domain",
        "out_of_domain_crash_point": {
            "temperature_C": temperature_C,
            "pressure_bar": 1.0e-6,
            "fO2_log": -9.0,
            "composition_wt_pct": {"SiO2": 55.0, "CaO": 45.0},
            "composition_mol": {"SiO2": 1.0, "CaO": 1.0},
        },
    }


def _kernel_curve(
    *,
    source: str = "liquidus_solidus:kernel:composition_derived",
    composition_derived: bool = True,
) -> dict[str, object]:
    return {
        "source": source,
        "composition_derived": composition_derived,
        "solidus_T_C": 1200.0,
        "liquidus_T_C": 1400.0,
        "path": ((1200.0, 0.0), (1400.0, 1.0)),
    }


@pytest.fixture(autouse=True)
def _claim_ceramic_rump_for_scorer_mechanics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Terminal ceramic-rump rows have no shipped product claim.

    These tests exercise the scorer. Eligibility is pinned in
    test_optimizer_profile_smoke_labels, which does not use this patch.
    A test that replaces campaign_product_claim_keys still wins: its
    monkeypatch runs after this fixture.
    """

    real = objective_module.campaign_product_claim_keys

    def _with_ceramic(campaign_id: object) -> frozenset[str]:
        return frozenset(real(campaign_id)) | frozenset({"refractory_ceramic_rump"})

    monkeypatch.setattr(
        objective_module,
        "campaign_product_claim_keys",
        _with_ceramic,
    )


def _composition_eval_profile(
    pool: str,
    *,
    target_id: str = "composition-eval-test",
    oxides: dict[str, dict[str, float]] | None = None,
) -> dict:
    gates = [
        gate
        for gate in PROFILE["constraints"]["gates"]
        if gate not in forbidden_gates_for_pool(pool)
    ]
    if not gates:
        gates = ["furnace_temperature"]
    profile = {
        **PROFILE,
        "profile_id": f"{target_id}-profile",
        "constraints": {"gates": gates},
        "objectives": [
            {
                "type": "composition_target",
                "id": target_id,
                "metric": f"composition_target:{target_id}",
                "sense": "maximize",
                "units": "score_0_1",
                "weight": 1.0,
                "rationale": "test composition target objective",
                "target": {
                    "pool": pool,
                    "species_vector": {"Ca": "retain"},
                    "composition_window": {
                        "pool": pool,
                        "basis": "oxide_wt_pct",
                        "mode": "hard_window",
                        "oxides": oxides
                        or {"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
                    },
                    "maturity": {"mode": "campaign_hours", "campaign": "C2B", "hours": 24},
                    "constraints": {
                        "coating_min_campaigns_to_resinter": "profile_default",
                        "furnace_T_max_C": "profile_or_study_constraint",
                    },
                    "score_weights": {"extraction": 0.0, "composition": 1.0},
                },
            }
        ],
    }
    # A composition-only vector needs a campaign that claims this pool's product.
    # Melt pools are the glass body (C2B's CMAS_glass). Silica and captured
    # products use C2A. Terminal ceramic rump has no shipped claim; the
    # module autouse adds that key so these tests can reach the scorer.
    # Copy run so the shared PROFILE stays C0.
    campaign = (
        "C2B"
        if pool in {"residual_rump_at_stop", "cleaned_melt_at_stage0_exit"}
        else "C2A_continuous"
    )
    profile["run"] = {**PROFILE["run"], "campaign": campaign}
    return profile


def _best_tap_composition_profile(
    *,
    tap_hour: int,
    warm_start: bool,
    target_id: str = "pc-warmstart-tap-test",
) -> dict:
    profile = _composition_eval_profile(
        "terminal_rump_earned",
        target_id=target_id,
        oxides={"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
    )
    profile["run"] = {
        "campaign": "C2A_continuous",
        "hours": 24,
        "mass_kg": 1000.0,
        "backend_name": "internal-analytical",
    }
    profile["fidelities"] = {"fast": {"backend_name": "internal-analytical"}}
    target = profile["objectives"][0]["target"]
    target["maturity"] = {
        "mode": "campaign_hours",
        "campaign": "C2A_continuous",
        "hours": 24,
        "best_tap": {
            "enabled": True,
            "tap_grid": [tap_hour],
            "tap_stability_hours": 2,
        },
    }
    if warm_start:
        profile["seed_recipes"] = [
            {
                "id": "thermal-window-seed",
                "source_campaign": "C2A_continuous",
                "patch": {
                    "campaigns": {
                        "C2A_continuous": {
                            "p_total_mbar_default": 10.0,
                            "temp_range_C": [1050.0, 1600.0],
                            "duration_h": 24,
                        }
                    }
                },
            }
        ]
    return profile


def _lab_schedule_best_tap_window() -> dict:
    return {
        "id": "composition_target_lab_schedule",
        "duration_h": 26.0,
        "interpolation": "piecewise_linear",
        "interpolation_source_class": "assumption_with_sensitivity_marker",
        "interpolation_citation_id": "test",
        "interpolation_extraction_note": "test-declared piecewise schedule",
        "furnace_ceiling_C": 1700.0,
        "experiment_windows": {
            "heating": {"start_h": 0.0, "end_h": 26.0},
            "measured": {"start_h": 2.0, "end_h": 24.0},
            "cooldown": {
                "duration_h": 2.0,
                "deposit_sampling": "cooldown_or_post_run",
            },
        },
        "melt_temperature_C": [
            {"t_h": 0.0, "value": 25.0, "unit": "C"},
            {"t_h": 2.0, "value": 1050.0, "unit": "C"},
            {"t_h": 26.0, "value": 1600.0, "unit": "C"},
        ],
        "chamber_pressure_mbar": [
            {"t_h": 0.0, "value": 10.0, "unit": "mbar"},
            {"t_h": 26.0, "value": 10.0, "unit": "mbar"},
        ],
        "window_semantics": {
            "preheat_h": 2.0,
            "measured_window_start_h": 2.0,
            "measured_window_end_h": 24.0,
            "cooldown_h": 2.0,
            "deposit_sample_basis": "after_cooldown",
        },
        "gas_boundary": {
            "background_gas": {
                "species": "Ar",
                "mole_fraction": 1.0,
                "source_class": "literature_sidecar",
                "source_ref": "test-methods",
            },
            "imposed_flow": {
                "value": 0.3,
                "unit": "NL_min",
                "source_class": "literature_sidecar",
                "source_ref": "test-methods",
            },
            "pressure_control": {
                "mode": "flow_through_with_pump",
                "source_class": "literature_sidecar",
                "source_ref": "test-methods",
            },
        },
    }


def _best_tap_execution(*hours: int) -> SimpleNamespace:
    snapshots = tuple(_best_tap_snapshot(hour) for hour in hours)
    # SC-109: terminal_rump_earned composition targets require affirmative
    # earned proof; best-tap fixtures carry an earned payload so they test
    # tap selection rather than the completed_run fail-open path.
    trace = _trace(snapshots=snapshots)
    trace.rump_terminal = {"status": "earned", "reason": "test_fixture_earned"}
    return _execution(
        backend_status="ok",
        snapshots=snapshots,
        trace=trace,
    )


def _best_tap_snapshot(hour: int) -> SimpleNamespace:
    snapshot = _snapshot(hour=hour)
    return SimpleNamespace(
        hour=snapshot.hour,
        campaign=snapshot.campaign,
        temperature_C=snapshot.temperature_C,
        mass_balance_error_pct=snapshot.mass_balance_error_pct,
        knudsen_regime_summary=snapshot.knudsen_regime_summary,
        # Copied from the REAL snapshot, not defaulted here. This double omits
        # almost every HourSnapshot field, which is fine until a consumer needs
        # one: the sub-ambient pumping context refuses on an ABSENT
        # O2_vented_mol_hr (a missing input is not a proven zero), and that
        # refusal propagates far enough to make the whole run infeasible --
        # which stops these tests reaching the tap-selection behaviour they
        # exist to check. A real HourSnapshot always carries the field, so
        # carrying it here is what makes the double faithful rather than a
        # workaround.
        O2_vented_mol_hr=snapshot.O2_vented_mol_hr,
        inventory=SimpleNamespace(melt_oxide_kg={"CaO": 1.0}),
    )


def test_non_finite_payload_green_path_accepts_finite_authoritative_run() -> None:
    result = _non_finite_payload_fixture(non_finite=False)

    assert result.feasible
    assert result.failure_category is None
    assert result.failing_gates == ()
    assert result.objectives is not None
    assert all(math.isfinite(value) for value in result.objectives.as_mapping().values())
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "ok"


def test_non_finite_payload_poison_pair_fires_named_gate() -> None:
    result = _non_finite_payload_fixture(non_finite=True)

    assert result.feasible is False
    assert result.failure_category is FailureCategory.NON_FINITE_PAYLOAD
    assert result.failing_gates == ("non_finite_payload",)
    assert result.feasibility_margins["non_finite_payload"].feasible is False
    _assert_synthetic_not_run_reference(result.run_reference)


def test_pt0_nonfinite_payload_exception_is_candidate_failure() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(
            exc=PT0NonFinitePayload(
                "non-finite value in PT-0 payload at $.SCSS_ppm: inf"
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.NON_FINITE_PAYLOAD
    assert result.failing_gates == ("non_finite_payload",)
    assert result.run_reference is not None
    _assert_synthetic_not_run_reference(result.run_reference)
    assert any("CALC_BUG" in note for note in result.notes)


def test_vapor_pressure_overflow_exception_is_bounded_infeasible() -> None:
    executor = VaporOverflowExecutor()

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=executor,
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert result.failing_gates == ("numerical_overflow",)
    assert result.run_reference is not None
    assert result.run_reference.reason == "numerical_overflow"
    assert result.run_reference.error_message.startswith(
        "VaporPressureNumericalOverflowError"
    )
    assert "numerical_overflow" in result.feasibility_margins
    assert result.feasibility_margins["numerical_overflow"].feasible is False
    assert math.isfinite(result.feasibility_margins["numerical_overflow"].margin)
    assert executor.calls == 1


def test_runner_wrapped_numerical_overflow_is_bounded_infeasible() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(
            exc=RunnerError(
                "VaporPressureNumericalOverflowError: "
                "vapor_pressure_numerical_overflow: species=SiO "
                "field=P_reference_Pa log_pressure=400.0"
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert result.failing_gates == ("numerical_overflow",)
    assert result.run_reference is not None
    assert result.run_reference.reason == "numerical_overflow"
    assert "vapor_pressure_numerical_overflow" in result.run_reference.error_message


def test_failed_run_numerical_overflow_message_is_bounded_infeasible() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(
            _execution(
                status="failed",
                error_message=(
                    "VaporPressureNumericalOverflowError: "
                    "vapor_pressure_numerical_overflow: species=SiO "
                    "field=P_reference_Pa log_pressure=400.0"
                ),
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert result.failing_gates == ("numerical_overflow",)
    assert result.run_reference is not None
    assert result.run_reference.reason == "numerical_overflow"
    assert result.run_reference.backend_status == "ok"
    assert result.run_reference.backend_authoritative is True


def test_failed_run_infra_result_too_large_is_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="result too large for cache slot"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(
                _execution(
                    status="failed",
                    error_message="backend failure: result too large for cache slot",
                    backend_status="ok",
                    backend_authoritative=True,
                )
            ),
        )


def test_executor_generic_overflow_is_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="result too large for cache slot"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(
                exc=OverflowError("backend failure: result too large for cache slot")
            ),
        )


def test_failed_run_vapor_overflow_substring_without_prefix_is_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="cache slot"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(
                _execution(
                    status="failed",
                    error_message=(
                        "backend failure: vapor_pressure_numerical_overflow "
                        "marker in cache slot"
                    ),
                    backend_status="ok",
                    backend_authoritative=True,
                )
            ),
        )


def test_objective_overflow_after_completed_run_is_engine_bug(monkeypatch) -> None:
    def explode(*args, **kwargs):
        raise OverflowError(34, "Result too large")

    monkeypatch.setattr(evaluate_module, "compute_objectives", explode)

    with pytest.raises(EngineBugAbort, match="OverflowError"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(_execution()),
        )


def test_pt0_nonfinite_failed_run_is_candidate_failure() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(
            _execution(
                status="failed",
                error_message=(
                    "PT0NonFinitePayload: non-finite value in PT-0 payload "
                    "at $.SCSS_ppm: inf"
                ),
                backend_status="ok",
                backend_authoritative=True,
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.NON_FINITE_PAYLOAD
    assert result.run_reference is not None
    assert result.run_reference.error_message.startswith("PT0NonFinitePayload")
    assert result.run_reference.backend_status == "ok"
    assert result.run_reference.backend_authoritative is True


def test_proposal_rejected_direct_exception_is_invalid_recipe() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(
            exc=ProposalRejected(
                "insufficient available 'FeO' in normal account "
                "'process.cleaned_melt': balance would be -7.87e-05 kg"
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.INVALID_RECIPE
    assert result.failing_gates == ("inventory_overdraw",)
    assert result.feasibility_margins["inventory_overdraw"].observed == pytest.approx(
        7.87e-05
    )
    _assert_synthetic_not_run_reference(result.run_reference)
    assert any("overdraw_kg=7.87e-05" in note for note in result.notes)


def test_proposal_rejected_runner_paths_are_invalid_recipe() -> None:
    cases = (
        (
            FakeExecutor(
                exc=RunnerError(
                    "ProposalRejected: insufficient available 'Cr2O3' in normal "
                    "account 'process.cleaned_melt': balance would be -0.125 kg"
                )
            ),
            "not_run",
            False,
        ),
        (
            FakeExecutor(
                _execution(
                    status="failed",
                    error_message=(
                        "ProposalRejected: insufficient available 'Al2O3' in normal "
                        "account 'process.cleaned_melt': balance would be -2.5 kg"
                    ),
                    backend_status="ok",
                    backend_authoritative=True,
                ),
            ),
            "ok",
            True,
        ),
    )
    for executor, expected_status, expected_authoritative in cases:
        result = evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=executor,
        )

        assert result.feasible is False
        assert result.failure_category is FailureCategory.INVALID_RECIPE
        assert result.run_reference is not None
        assert result.run_reference.backend_status == expected_status
        assert result.run_reference.backend_authoritative is expected_authoritative
        if expected_status == "not_run":
            _assert_synthetic_not_run_reference(result.run_reference)


def test_inventory_overdraw_green_path_accepts_clean_ledger_execution() -> None:
    result = _inventory_overdraw_fixture(overdraw_kg=None)

    assert result.feasible
    assert result.failure_category is None
    assert result.failing_gates == ()
    assert result.objectives is not None
    assert result.run_reference is not None
    assert result.run_reference.product_summary["product_bins"]["ingots_metals"][
        "species_kg"
    ]["Fe"] == (
        pytest.approx(1.0)
    )


def test_inventory_overdraw_poison_pair_fires_named_gate() -> None:
    result = _inventory_overdraw_fixture(overdraw_kg=7.87e-05)

    assert result.feasible is False
    assert result.failure_category is FailureCategory.INVALID_RECIPE
    assert result.failing_gates == ("inventory_overdraw",)
    assert result.feasibility_margins["inventory_overdraw"].observed == pytest.approx(
        7.87e-05
    )


def test_mass_balance_green_path_scores_with_gate_engaged_at_abort_boundary(
    monkeypatch,
) -> None:
    executor = ProductionMassBalanceReplayExecutor(mass_balance_error_pct=5.0e-12)
    gate_calls: list[bool] = []
    original_gate = evaluate_module._abort_on_mass_balance_breach

    def spy_gate(*args, **kwargs):
        gate_calls.append(True)
        return original_gate(*args, **kwargs)

    monkeypatch.setattr(evaluate_module, "_abort_on_mass_balance_breach", spy_gate)

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_mass_balance_gate_profile(),
        executor=executor,
    )

    assert result.feasible
    assert result.failure_category is None
    assert result.failing_gates == ()
    assert executor.calls == 1
    assert type(executor.execution).__name__ == "RunExecution"
    assert executor.execution.snapshots[0].mass_balance_error_pct == pytest.approx(
        5.0e-12
    )
    assert result.run_reference is not None
    assert gate_calls == [True]


def test_mass_balance_poison_pair_fires_named_gate() -> None:
    executor = ProductionMassBalanceReplayExecutor(mass_balance_error_pct=5.1e-12)

    with pytest.raises(EngineBugAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=_mass_balance_gate_profile(),
            executor=executor,
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG
    assert "mass balance breach" in str(raised.value)


def test_mass_balance_zero_input_nonzero_output_fires_named_gate() -> None:
    executor = ProductionMassBalanceRealPathExecutor()

    with pytest.raises(EvaluationAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=_mass_balance_gate_profile(),
            executor=executor,
        )

    assert raised.value.category is FailureCategory.ZERO_INPUT_BASIS_BREACH
    assert "zero_input_basis_breach" in str(raised.value)
    assert "mass_in_kg=0.0" in str(raised.value)
    assert "mass_out_kg=1.0" in str(raised.value)
    assert executor.calls == 1
    assert executor.execution is not None
    assert getattr(executor.execution, "status") == "ok"
    per_hour = getattr(executor.execution, "per_hour")[0]
    assert per_hour["mass_balance_pct"] is None
    assert per_hour["mass_balance_error_category"] == "zero_input_basis_breach"


def test_zero_mass_direct_run_executor_refuses_before_execution() -> None:
    bundle = load_config_bundle()
    with pytest.raises(
        RuntimeError,
        match="load_batch failed: batch mass_kg must be finite and > 0",
    ):
        RunExecutor().execute(
            SimSessionConfig(
                feedstock_id="lunar_mare_low_ti",
                feedstocks=bundle.feedstocks,
                setpoints=bundle.setpoints,
                vapor_pressures=bundle.vapor_pressures,
                campaign="C0",
                backend_name="internal-analytical",
                backend_policy=BackendSelectionPolicy.RUNNER_STRICT,
                hours=1,
                mass_kg=0.0,
                force_builtin_vapor_pressure=_force_builtin_vapor_pressure,
            )
        )


def test_mass_balance_zero_input_zero_output_is_vacuously_closed_for_gate() -> None:
    executor = ProductionMassBalanceReplayExecutor(
        mass_balance_error_pct=0.0,
        mass_in_kg=0.0,
        mass_out_kg=0.0,
    )

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_mass_balance_gate_profile(),
        executor=executor,
    )

    assert result.feasible
    assert result.failure_category is None
    assert executor.execution is not None
    assert executor.execution.snapshots[0].mass_balance_error_pct == pytest.approx(0.0)
    assert not hasattr(executor.execution.snapshots[0], "mass_balance_error_category")


def test_zero_mass_eval_input_returns_named_ingress_refusal() -> None:
    profile = {
        **_mass_balance_gate_profile(),
        "run": {**PROFILE["run"], "mass_kg": 0.0},
    }
    executor = FakeExecutor(_execution())

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=executor,
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.ZERO_INPUT_BASIS_BREACH
    assert result.failing_gates == ("zero_input_basis_breach",)
    assert result.eval_spec is None
    assert result.cache_key is None
    assert "zero_input_basis_breach" in result.notes[0]
    assert executor.calls == 0
    _assert_synthetic_not_run_reference(result.run_reference)


def test_mass_balance_breach_aborts_as_engine_bug_with_repro_patch() -> None:
    patch = _valid_patch()
    executor = FakeExecutor(
        _execution(mass_balance_error_pct=5.1e-12)
    )

    with pytest.raises(EngineBugAbort) as raised:
        evaluate(patch, "lunar_mare_low_ti", "fast", profile=PROFILE, executor=executor)

    assert raised.value.category is FailureCategory.ENGINE_BUG
    assert raised.value.patch == patch.validated()
    assert raised.value.cache_key


def test_empty_snapshots_abort_as_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="snapshots empty"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(_execution(snapshots=())),
        )


def test_missing_mass_balance_error_pct_aborts_as_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="snapshot 0 missing"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(_execution(snapshots=(SimpleNamespace(hour=1),))),
        )


def test_later_snapshot_mass_balance_breach_aborts_as_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="snapshot 1"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(
                _execution(snapshots=(_snapshot(0.0), _snapshot(5.1e-12)))
            ),
        )


def test_nan_closure_and_run_crash_abort_as_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="non-finite"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(_execution(mass_balance_error_pct=math.nan)),
        )

    with pytest.raises(EngineBugAbort, match="RuntimeError"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(exc=RuntimeError("boom")),
        )


def test_failed_runtime_backend_prefixed_message_is_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="oxide ledger exploded") as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(
                _execution(
                    status="failed",
                    error_message="backend failure: RuntimeError: oxide ledger exploded",
                )
            ),
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG


def test_completed_infeasible_run_retains_derived_objectives() -> None:
    profile = _product_claiming_profile()
    feasible = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(_execution()),
    )

    assert feasible.feasible
    assert feasible.failure_category is None
    assert feasible.objectives is not None
    assert feasible.objectives.as_mapping()["pure_silica_glass_kg"] == pytest.approx(0.0)
    assert feasible.objectives.as_mapping()["oxygen_kg"] == pytest.approx(3.0)
    silica_evidence = feasible.objectives.evidence["pure_silica_glass_kg"]
    assert silica_evidence["flag"] == objective_module._SILICA_UNQUALIFIED_FLAG
    assert silica_evidence["unqualified_capture_kg"] == pytest.approx(12.5)
    assert silica_evidence["qualified_product_kg"] == pytest.approx(0.0)
    notes = " ".join(silica_evidence["notes"])
    assert "not product" in notes
    assert "missing recorded pO2-hold -> pN2 SiO-release switch" in notes

    mixed_stream_execution = _execution(trace=_trace(mixed_stream=True))
    enforced_purity = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(mixed_stream_execution),
        constraints=PhysicsConstraintSet(
            active_gates=("delivered_stream_purity",),
            enforce_delivered_stream_purity=True,
        ),
    )
    diagnostic_purity = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(mixed_stream_execution),
        constraints=PhysicsConstraintSet(
            active_gates=("delivered_stream_purity",),
        ),
    )

    assert not enforced_purity.feasible
    assert enforced_purity.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert enforced_purity.objectives is not None
    assert diagnostic_purity.feasible
    assert diagnostic_purity.objectives is not None
    assert (
        enforced_purity.objectives.as_mapping()
        == diagnostic_purity.objectives.as_mapping()
    )
    assert enforced_purity.failing_gates == ("delivered_stream_purity",)
    assert enforced_purity.feasibility_margins["delivered_stream_purity"].margin < 0.0
    assert diagnostic_purity.feasibility_margins["delivered_stream_purity"].margin == (
        enforced_purity.feasibility_margins["delivered_stream_purity"].margin
    )


# INVARIANT: a scored result's unclaimed-product notice is the notice of the
# campaign that produced that result's objective vector (EvalSpec.campaign).
# It is never the authored profile's notice when a fidelity overlay changes
# the campaign. Every path that publishes a vector goes through one scorer,
# which builds the vector and the notice from the same profile.
_SCORED_RESULT_BRANCHES = (
    "feasible",
    "infeasible",
    "out_of_domain_scored",
)
# Claim-distinct setpoint campaigns this stub run admits. Claims below are
# the setpoints ``products`` keys plus ``O2`` when the hour-step route
# credits a terminal oxygen account. The production claim helper is not read.
_OVERLAY_CAMPAIGNS = ("C0", "C2A_continuous", "C2B")
_GLASS_CLAIM_KEY = "SiO2_glass"
_OXYGEN_CLAIM_KEY = "O2"
_DECLARED_OBJECTIVE_ROWS = (
    ("pure_silica_glass_kg", 0.4, _GLASS_CLAIM_KEY),
    ("oxygen_kg", 0.3, _OXYGEN_CLAIM_KEY),
    (ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC, 0.15, None),
    ("duration_h", 0.15, None),
)


def _setpoint_product_keys(campaign: str) -> frozenset[str]:
    loaded = yaml.safe_load((DEFAULT_DATA_DIR / "setpoints.yaml").read_text())
    products = loaded["campaigns"][campaign].get("products") or {}
    keys = frozenset(str(key) for key in products)
    if campaign_evolves_terminal_oxygen(campaign):
        return keys | frozenset({"O2"})
    return keys


_C0_AUTO_APPLY_SEQUENCE = (
    "C0",
    "C0B",
    "C2A_STAGED",
    "C3_NA",
    "C4",
    "C2A",
    "C6",
)


def _evaluated_claim_keys(evaluated: str) -> frozenset[str]:
    """YAML products for the campaign that produced the vector.

    Evaluated C0 scores the AUTO_APPLY sequence. Any other campaign stays
    one route. This does not call ``campaign_product_claim_keys``.
    """

    if evaluated != "C0":
        return _setpoint_product_keys(evaluated)
    loaded = yaml.safe_load((DEFAULT_DATA_DIR / "setpoints.yaml").read_text())
    manager = CampaignManager(loaded)
    phases = manager.auto_apply_sequence(
        CampaignPhase.C0,
        BatchRecord(track="pyrolysis"),
    )
    assert tuple(phase.name for phase in phases) == _C0_AUTO_APPLY_SEQUENCE
    keys: set[str] = set()
    campaigns = loaded["campaigns"]
    for phase in phases:
        yaml_key = CampaignManager._CONFIG_KEY_BY_PHASE.get(phase, phase.name)
        products = (campaigns.get(yaml_key) or {}).get("products") or {}
        keys.update(str(key) for key in products)
        if phase in TERMINAL_OXYGEN_ROUTE_PHASES:
            keys.add("O2")
    return frozenset(keys)


def _literal_scored_metrics_and_note(
    evaluated: str,
) -> tuple[tuple[str, ...], str | None]:
    """Vector membership and notice text from the declared rows and the YAML.

    withheld_weight_fraction = sum(withheld weights) / sum(all declared weights).
    Retained weights stay at the declared values. Operational rows have no
    product key and are always scored. Evaluated C0 includes later-step
    products, so glass is scored and the withhold note is absent.
    """

    claim_keys = _evaluated_claim_keys(evaluated)
    scored: list[str] = []
    withheld: list[tuple[str, float]] = []
    for metric, weight, product_key in _DECLARED_OBJECTIVE_ROWS:
        if product_key is None or product_key in claim_keys:
            scored.append(metric)
            continue
        withheld.append((metric, weight))
    if not withheld:
        return tuple(scored), None
    total = math.fsum(weight for _metric, weight, _key in _DECLARED_OBJECTIVE_ROWS)
    withheld_weight = math.fsum(weight for _metric, weight in withheld)
    fraction = withheld_weight / total
    parts = [
        (
            f"{metric} weight={format(weight, '.12g')} "
            "reason=campaign_does_not_claim_product"
        )
        for metric, weight in withheld
    ]
    note = (
        "campaign_does_not_claim_product: "
        + "; ".join(parts)
        + f"; withheld_weight_fraction={format(fraction, '.12g')}"
    )
    return tuple(scored), note


def _fidelity_overlay_profile(authored: str, evaluated: str) -> dict:
    profile = copy.deepcopy(PROFILE)
    profile["run"] = {**profile["run"], "campaign": authored}
    profile["fidelities"] = {
        "fast": {
            "backend_name": "internal-analytical",
            "hours": 1,
            "campaign": evaluated,
        }
    }
    return profile


def _scored_branch_execution(branch: str) -> SimpleNamespace:
    if branch == "feasible":
        return _execution()
    if branch == "infeasible":
        return _execution(trace=_trace(mixed_stream=True))
    if branch == "out_of_domain_scored":
        return _execution(
            backend_status="out_of_domain",
            backend_diagnostics=_crash_diagnostics(),
            freeze_curve=_kernel_curve(),
        )
    raise AssertionError(branch)


@pytest.mark.parametrize("branch", _SCORED_RESULT_BRANCHES)
@pytest.mark.parametrize("authored", _OVERLAY_CAMPAIGNS)
@pytest.mark.parametrize("evaluated", _OVERLAY_CAMPAIGNS)
def test_scored_withhold_notice_follows_evaluated_campaign(
    branch: str,
    authored: str,
    evaluated: str,
) -> None:
    """Every scored evaluate path, every authored/fidelity campaign pair.

    The three branches are the only evaluate results that publish an
    objective vector: the feasible return, the completed physics-gate
    failure, and the earned out-of-domain score.
    """

    profile = _fidelity_overlay_profile(authored, evaluated)
    if branch == "infeasible":
        # b2f520812: listing delivered_stream_purity reports a provisional
        # diagnostic. This branch is the completed hard-gate failure, so the
        # profile opts into the 95% threshold. A mixed stream then fails.
        profile["constraints"] = {
            **profile["constraints"],
            "enforce_delivered_stream_purity": True,
        }
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(_scored_branch_execution(branch)),
    )

    assert profile["run"]["campaign"] == authored
    assert result.eval_spec is not None
    assert result.eval_spec.campaign == evaluated
    assert result.objectives is not None
    if branch == "infeasible":
        assert result.feasible is False
        assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
        assert result.failing_gates == ("delivered_stream_purity",)
    else:
        assert result.feasible is True
        assert result.failure_category is None

    expected_metrics, expected_note = _literal_scored_metrics_and_note(evaluated)
    assert tuple(result.objectives.as_mapping()) == expected_metrics
    withhold_notes = [
        note
        for note in result.notes
        if note.startswith("campaign_does_not_claim_product:")
    ]
    if expected_note is None:
        assert withhold_notes == []
    else:
        assert withhold_notes == [expected_note]
    for metric, _weight, product_key in _DECLARED_OBJECTIVE_ROWS:
        if product_key is None or product_key in _evaluated_claim_keys(evaluated):
            continue
        assert metric not in result.objectives.as_mapping()


def test_withhold_notice_is_built_only_inside_the_scoring_chokepoint() -> None:
    """A new scoring call cannot attach a notice from a different profile.

    ``compute_objectives`` and the withhold-note helper are called together
    in ``_score_executed_campaign`` and nowhere else in the evaluator.
    """

    source = inspect.getsource(evaluate_module)
    assert source.count("compute_objectives(") == 1
    assert source.count("unclaimed_product_withheld_objective_note(") == 1
    assert "_notes_with_unclaimed_product_withhold" not in source
    score_source = inspect.getsource(evaluate_module._score_executed_campaign)
    assert "compute_objectives(" in score_source
    assert "unclaimed_product_withheld_objective_note(" in score_source
    # The feasible return, the infeasible publisher, and the earned
    # out-of-domain return. The definition itself is the fourth hit.
    assert source.count("_notes_for_executed_campaign_score(") == 4


# INVARIANT: an objective the executed campaign does not claim never imposes
# an evaluation gate. These pairs are the claim-distinct campaigns for the
# pools those gates read. C2B's products include CMAS_glass, which authorizes
# residual_rump_at_stop and cleaned_melt_at_stage0_exit. No shipped campaign
# claims refractory_ceramic_rump, so a terminal-rump row never gates. The
# expects_gate flag is that table, not a call back into composition_target_specs.
_GLASS_GATE_PAIRS = (
    ("C0", "C0", False),
    ("C2B", "C2B", True),
    ("C2B", "C0", False),
    ("C0", "C2B", True),
)
_CERAMIC_GATE_PAIRS = (
    ("C0", "C0", False),
    ("C2B", "C0", False),
    ("C0", "C2B", False),
)
_EXECUTED_GATE_KINDS = (
    ("rump_terminal", _CERAMIC_GATE_PAIRS),
    ("stage0_exit", _GLASS_GATE_PAIRS),
    ("coating", _GLASS_GATE_PAIRS),
    ("composition_target_order", _GLASS_GATE_PAIRS),
    ("extraction_thresholds", _GLASS_GATE_PAIRS),
)
_GATE_OBJECTIVE_WEIGHT = 0.5
_GATE_ENERGY_WEIGHT = 0.3
_GATE_DURATION_WEIGHT = 0.2
_ORDER_GATE_DETAIL = (
    "order: Mg extract with Na/K retain requires explicit C3 re-dose route"
)


def _executed_gate_cases() -> list[tuple[str, str, str, bool]]:
    cases: list[tuple[str, str, str, bool]] = []
    for kind, pairs in _EXECUTED_GATE_KINDS:
        for authored, evaluated, expects_gate in pairs:
            cases.append((kind, authored, evaluated, expects_gate))
    return cases


def _executed_gate_case_id(
    kind: str,
    authored: str,
    evaluated: str,
    expects_gate: bool,
) -> str:
    flag = "gates" if expects_gate else "withheld"
    return f"{kind}-{authored}-executed-{evaluated}-{flag}"


@pytest.fixture
def shipped_product_claims(
    monkeypatch: pytest.MonkeyPatch,
    _claim_ceramic_rump_for_scorer_mechanics: None,
) -> None:
    """Score with the shipped claim table.

    The module autouse adds refractory_ceramic_rump so the scorer tests can
    reach a terminal-rump row. This pin is the campaign that does not claim
    that product. Depending on the autouse forces its patch to land first;
    the setattr here is the one the test runs under.
    """

    monkeypatch.setattr(
        objective_module,
        "campaign_product_claim_keys",
        _SHIPPED_CAMPAIGN_PRODUCT_CLAIM_KEYS,
    )


def _gate_target(kind: str) -> dict:
    """One composition objective built to impose ``kind`` when it is claimed."""

    if kind == "rump_terminal":
        pool = "terminal_rump_earned"
        target_id = "gate-rump"
        species_vector = {"Ca": "retain"}
        extraction = None
        require_coating_gate = None
        maturity = {"mode": "campaign_hours", "campaign": "C2B", "hours": 1}
    elif kind == "stage0_exit":
        pool = "cleaned_melt_at_stage0_exit"
        target_id = "gate-stage0"
        species_vector = {"Ca": "retain"}
        extraction = None
        require_coating_gate = None
        maturity = {"mode": "campaign_hours", "campaign": "C2B", "hours": 1}
    elif kind == "coating":
        pool = "residual_rump_at_stop"
        target_id = "gate-coating"
        species_vector = {"Ca": "retain"}
        extraction = None
        require_coating_gate = None
        maturity = {"mode": "campaign_hours", "campaign": "C2B", "hours": 1}
    elif kind == "composition_target_order":
        pool = "residual_rump_at_stop"
        target_id = "order-gate"
        species_vector = {"Mg": "extract", "Na": "retain"}
        extraction = {
            "basis": "input_element_mol",
            "captured_pool": "captured_products",
            "completeness_min": {"Mg": 0.5},
        }
        require_coating_gate = False
        # Maturity names C2B, not C3, and the id has no "c3", so an eligible
        # row refuses on the order gate.
        maturity = {"mode": "campaign_hours", "campaign": "C2B", "hours": 1}
    elif kind == "extraction_thresholds":
        pool = "residual_rump_at_stop"
        target_id = "gate-extraction"
        species_vector = {"Fe": "extract"}
        extraction = {
            "basis": "input_element_mol",
            "captured_pool": "captured_products",
            "completeness_min": {"Fe": 0.5},
        }
        require_coating_gate = None
        maturity = {"mode": "campaign_hours", "campaign": "C2B", "hours": 1}
    else:
        raise AssertionError(kind)
    target = {
        "pool": pool,
        "species_vector": species_vector,
        "composition_window": {
            "pool": pool,
            "basis": "oxide_wt_pct",
            "mode": "hard_window",
            "oxides": {"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
        },
        "maturity": maturity,
        "score_weights": {"extraction": 0.0, "composition": 1.0},
    }
    if extraction is not None:
        target["extraction"] = extraction
    if require_coating_gate is not None:
        target["require_coating_gate"] = require_coating_gate
    return {
        "type": "composition_target",
        "id": target_id,
        "metric": f"composition_target:{target_id}",
        "sense": "maximize",
        "units": "score_0_1",
        "weight": _GATE_OBJECTIVE_WEIGHT,
        "rationale": f"test {kind} gate",
        "target": target,
    }


def _gate_eval_profile(kind: str, authored: str, evaluated: str) -> dict:
    profile = copy.deepcopy(PROFILE)
    profile["profile_id"] = f"unclaimed-gate-{kind}"
    profile["constraints"] = {"gates": ["furnace_temperature"]}
    profile["run"] = {**profile["run"], "campaign": authored}
    profile["fidelities"] = {
        "fast": {
            "backend_name": "internal-analytical",
            "hours": 1,
            "campaign": evaluated,
        }
    }
    profile["objectives"] = [
        _gate_target(kind),
        {
            "metric": ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC,
            "sense": "min",
            "units": "kWh",
            "weight": _GATE_ENERGY_WEIGHT,
            "rationale": "test energy objective evidence",
        },
        {
            "metric": "duration_h",
            "sense": "min",
            "units": "h",
            "weight": _GATE_DURATION_WEIGHT,
            "rationale": "test duration objective evidence",
        },
    ]
    return profile


def _withhold_note_for(target_id: str) -> str:
    # Weights 0.5, 0.3, 0.2. One withheld row of 0.5 over a declared total
    # of 1, so the fraction formats as 0.5. Retained weights are not rescaled.
    metric = f"composition_target:{target_id}"
    return (
        "campaign_does_not_claim_product: "
        f"{metric} weight=0.5 reason=campaign_does_not_claim_product; "
        "withheld_weight_fraction=0.5"
    )


@pytest.mark.parametrize(
    ("kind", "authored", "evaluated", "expects_gate"),
    _executed_gate_cases(),
    ids=[
        _executed_gate_case_id(*case)
        for case in _executed_gate_cases()
    ],
)
def test_unclaimed_composition_objective_does_not_gate_the_run(
    kind: str,
    authored: str,
    evaluated: str,
    expects_gate: bool,
    shipped_product_claims: None,
) -> None:
    """Every objective-derived gate, on the campaign that does and does not claim it.

    The reviewer case is in this matrix: authored C0, executed C0, a
    terminal_rump_earned objective beside energy and duration. That run
    scores the retained objectives and names the withheld row. It does not
    return rump_terminal_completion_unknown. The ceramic-claim autouse is
    not in force.
    """

    profile = _gate_eval_profile(kind, authored, evaluated)
    target_id = str(profile["objectives"][0]["id"])
    if kind == "extraction_thresholds":
        # A missing extraction trace fail-closes whether or not the threshold
        # is installed. The composer is the path that installs it.
        constraints = _composition_target_constraints(
            profile,
            PhysicsConstraintSet(
                active_gates=("extraction_completeness", "furnace_temperature"),
                target_species=("Fe",),
            ),
            campaign=evaluated,
            track="pyrolysis",
            c5_enabled=False,
        )
        assert profile["run"]["campaign"] == authored
        assert constraints is not None
        installed = constraints.extraction_min_fraction_by_species
        if expects_gate:
            assert set(installed) == {"Fe"}
            assert installed["Fe"].value == pytest.approx(0.5)
            assert "completeness_min.Fe" in installed["Fe"].source_ref
        else:
            assert installed == {}
        return

    executor = FakeExecutor(_execution())
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=executor,
    )

    assert profile["run"]["campaign"] == authored
    assert result.eval_spec is not None
    assert result.eval_spec.campaign == evaluated
    expect_stop = kind == "stage0_exit" and expects_gate
    assert result.eval_spec.stop_at_stage0_exit is expect_stop
    assert executor.config.stop_at_stage0_exit is expect_stop
    if expects_gate:
        assert result.eval_spec.target_spec_id == target_id
    else:
        assert result.eval_spec.target_spec_id == ""
    joined_notes = " ".join(result.notes)
    assert "rump_terminal_completion_unknown" not in joined_notes
    assert "rump_terminal_unproven" not in joined_notes

    if kind == "composition_target_order" and expects_gate:
        assert result.feasible is False
        assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
        assert result.objectives is None
        assert result.failing_gates == ("composition_target_order",)
        assert _ORDER_GATE_DETAIL in result.notes
        assert not any(
            note.startswith("campaign_does_not_claim_product:")
            for note in result.notes
        )
        return

    assert result.feasible is True
    assert result.failure_category is None
    assert result.objectives is not None
    mapping = result.objectives.as_mapping()
    assert mapping[ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC] == pytest.approx(44.0)
    assert mapping["duration_h"] == pytest.approx(1.0)
    composition_metric = f"composition_target:{target_id}"
    if expects_gate:
        assert composition_metric in mapping
        assert result.notes == ()
    else:
        assert composition_metric not in mapping
        assert 0.0 not in mapping.values()
        assert result.notes == (_withhold_note_for(target_id),)
    if kind != "composition_target_order":
        assert ("coating" in result.feasibility_margins) is (
            expects_gate and kind in {"coating", "stage0_exit"}
        )


# INVARIANT: one fidelity has one executed campaign. Analytical alias
# spellings, on the request and on the profile key, cannot install gates
# from a campaign the run does not execute. The matrix is every alias token
# crossed with every other, plus case and surrounding whitespace crossed
# with the canonical token in both directions. C2B claims the residual-melt
# glass, so its overlay keeps coating and the Fe extraction threshold. C0
# does not, so those gates stay off and the row is withheld.
def _analytical_fidelity_tokens() -> tuple[str, ...]:
    return (
        ANALYTICAL_BACKEND_SERIALIZATION_TOKEN,
        *sorted(ANALYTICAL_BACKEND_ALIASES),
    )


def _alias_gate_cases() -> list[tuple[str, str, str, str]]:
    tokens = _analytical_fidelity_tokens()
    canonical = ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    pairs = (("C2B", "C0"), ("C0", "C2B"))
    cases: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()

    def add(request: str, key: str, authored: str, evaluated: str) -> None:
        row = (request, key, authored, evaluated)
        if row in seen:
            return
        seen.add(row)
        cases.append(row)

    for request in tokens:
        for key in tokens:
            for authored, evaluated in pairs:
                add(request, key, authored, evaluated)
    for token in tokens:
        for surface in (token.upper(), f" {token} "):
            if surface == token:
                continue
            for authored, evaluated in pairs:
                add(surface, canonical, authored, evaluated)
                add(canonical, surface, authored, evaluated)
    return cases


def _alias_gate_case_id(
    request: str,
    key: str,
    authored: str,
    evaluated: str,
) -> str:
    def show(value: str) -> str:
        if value != value.strip():
            return "pad-" + value.strip()
        return value

    return f"req-{show(request)}__key-{show(key)}__{authored}-executed-{evaluated}"


def _alias_gate_trace() -> SimpleNamespace:
    """Coating rejects when installed. Fe extraction passes either threshold.

    The gate scores the yield-disposition melt boundary (b2f520812), not the
    product ledger. 50 mol-atoms of Fe in product_condensed against 0.01
    retained leaves the melt at 50/50.01, above the code default 0.95 and
    above the objective threshold 0.5. A trace with no disposition rows is
    unavailable and fails closed. The ledger numbers stay as the captured
    diagnostic. The wall report is the unavailable empty deposit the coating
    gate refuses.
    """

    trace = _trace()
    trace.product_ledger_kg = {"SiO": 95.0, "Fe": 50.0}
    trace.terminal_rump_by_species_kg = {"CaO": 2.0, "FeO": 0.01}
    trace.yield_disposition_fraction_table_rows = (
        {
            "element": "Fe",
            "destination_mol_atoms": {
                "product_condensed": 50.0,
                "melt_retained": 0.01,
            },
        },
    )
    delattr(trace, "wall_deposit_by_segment_species_delta")
    delattr(trace, "wall_deposit_sticking_authority")
    trace.wall_deposit_by_segment_species_kg = {}
    return trace


def _alias_gate_profile(profile_key: str, authored: str, evaluated: str) -> dict:
    profile = _gate_eval_profile("extraction_thresholds", authored, evaluated)
    profile["profile_id"] = "alias-gate"
    profile["constraints"] = {
        "gates": ["furnace_temperature", "extraction_completeness"],
        "target_species": ["Fe"],
    }
    profile["fidelities"] = {
        profile_key: {
            "backend_name": "internal-analytical",
            "hours": 1,
            "campaign": evaluated,
        }
    }
    return profile


@pytest.mark.parametrize(
    ("request_fidelity", "profile_key", "authored", "evaluated"),
    _alias_gate_cases(),
    ids=[_alias_gate_case_id(*case) for case in _alias_gate_cases()],
)
def test_fidelity_alias_gates_follow_the_executed_campaign(
    request_fidelity: str,
    profile_key: str,
    authored: str,
    evaluated: str,
    shipped_product_claims: None,
) -> None:
    """Both alias directions, every analytical spelling.

    Authored C2B, overlay C0, fidelity ``stub`` against a profile key
    ``internal-analytical`` is the reviewer case, and the swap of those two
    spellings is the other direction. A residual-melt target sits beside
    energy and duration. C0 withholds it: no coating gate, the Fe threshold
    stays the code default 0.95, and the run scores. C2B keeps the target:
    coating rejects the empty wall report, and the Fe threshold is 0.5.
    """

    expects_gates = evaluated == "C2B"
    profile = _alias_gate_profile(profile_key, authored, evaluated)
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        request_fidelity,
        profile=profile,
        executor=FakeExecutor(_execution(trace=_alias_gate_trace())),
    )

    assert profile["run"]["campaign"] == authored
    assert result.eval_spec is not None
    assert result.eval_spec.campaign == evaluated
    assert result.eval_spec.fidelity == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    assert ("coating" in result.feasibility_margins) is expects_gates
    extraction = result.feasibility_margins["extraction_completeness"]
    if expects_gates:
        assert result.feasible is False
        assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
        assert result.failing_gates == ("coating",)
        assert extraction.threshold.value == pytest.approx(0.5)
        assert extraction.threshold.source == "profile"
        assert extraction.threshold.source_ref.endswith(
            "target.extraction.completeness_min.Fe"
        )
        assert result.eval_spec.target_spec_id == "gate-extraction"
        assert not any(
            note.startswith("campaign_does_not_claim_product:")
            for note in result.notes
        )
        return

    assert result.feasible is True
    assert result.failure_category is None
    assert result.failing_gates == ()
    assert extraction.threshold.value == pytest.approx(0.95)
    assert extraction.threshold.source == "code_default"
    assert extraction.threshold.id == "extraction_completeness_min"
    assert result.eval_spec.target_spec_id == ""
    assert result.objectives is not None
    mapping = result.objectives.as_mapping()
    assert "composition_target:gate-extraction" not in mapping
    assert mapping[ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC] == pytest.approx(44.0)
    assert mapping["duration_h"] == pytest.approx(1.0)
    assert 0.0 not in mapping.values()
    assert result.notes == (_withhold_note_for("gate-extraction"),)


@pytest.mark.parametrize("request_fidelity", ("fast", "high"))
def test_non_analytical_fidelity_does_not_inherit_an_analytical_overlay(
    request_fidelity: str,
    shipped_product_claims: None,
) -> None:
    """``fast`` and ``high`` are not aliases of ``internal-analytical``.

    The analytical overlay selects C0. ``fast`` has its own C2B block.
    ``high`` has none, so the authored C2B run stands. Neither withholds
    the residual-melt target.
    """

    profile = _alias_gate_profile("internal-analytical", "C2B", "C0")
    profile["fidelities"]["fast"] = {
        "backend_name": "internal-analytical",
        "hours": 1,
        "campaign": "C2B",
    }
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        request_fidelity,
        profile=profile,
        executor=FakeExecutor(_execution(trace=_alias_gate_trace())),
    )

    assert result.eval_spec is not None
    assert result.eval_spec.campaign == "C2B"
    assert result.eval_spec.fidelity == request_fidelity
    assert result.feasible is False
    assert result.failing_gates == ("coating",)
    extraction = result.feasibility_margins["extraction_completeness"]
    assert extraction.threshold.value == pytest.approx(0.5)


@pytest.mark.parametrize("request_fidelity", ("stub", "internal-analytical"))
def test_duplicate_analytical_fidelity_keys_refuse_before_the_run(
    request_fidelity: str,
) -> None:
    """Two keys that fold to one fidelity are not a silent choice of campaign."""

    profile = _alias_gate_profile("internal-analytical", "C2B", "C0")
    profile["fidelities"]["stub"] = {
        "backend_name": "internal-analytical",
        "hours": 1,
        "campaign": "C2B",
    }
    executor = FakeExecutor(_execution(trace=_alias_gate_trace()))

    with pytest.raises(
        ProfileValidationError,
        match="duplicate fidelity after alias normalization 'internal-analytical'",
    ):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            request_fidelity,
            profile=profile,
            executor=executor,
        )

    assert executor.calls == 0


@pytest.mark.parametrize(
    ("request_fidelity", "profile_key"),
    (
        ("stub", "internal-analytical"),
        ("internal-analytical", "stub"),
    ),
)
def test_invalid_alias_overlay_mass_is_refused(
    request_fidelity: str,
    profile_key: str,
) -> None:
    """A zero mass on the overlay is the mass that refuses, not the authored mass."""

    profile = copy.deepcopy(PROFILE)
    profile["run"] = {**profile["run"], "mass_kg": 1000.0}
    profile["fidelities"] = {
        profile_key: {
            "backend_name": "internal-analytical",
            "hours": 1,
            "mass_kg": 0.0,
        }
    }
    executor = FakeExecutor(_execution())

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        request_fidelity,
        profile=profile,
        executor=executor,
    )

    assert executor.calls == 0
    assert result.eval_spec is None
    assert result.failure_category is FailureCategory.ZERO_INPUT_BASIS_BREACH
    assert ZERO_INPUT_BASIS_BREACH in result.notes[0]


def test_unearned_out_of_domain_does_not_become_an_unclaimed_rump_gate(
    shipped_product_claims: None,
) -> None:
    """An out-of-domain C0 run stays out of domain.

    The unevaluated terminal-rump row used to replace that verdict with
    rump_terminal_unproven. The campaign does not claim the ceramic, so the
    row imposes no gate. This path does not publish a vector.
    """

    profile = _gate_eval_profile("rump_terminal", "C0", "C0")
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(_execution(backend_status="out_of_domain")),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.failing_gates == ("backend_domain",)
    assert result.eval_spec is not None
    assert result.eval_spec.campaign == "C0"
    assert result.eval_spec.target_spec_id == ""
    joined_notes = " ".join(result.notes)
    assert "rump_terminal_completion_unknown" not in joined_notes
    assert "rump_terminal_unproven" not in joined_notes


def _authoritative_sio_carrier() -> dict[str, object]:
    return {
        "species_id": "SiO",
        "pressure": {"kind": "value", "pa": 1.0},
        "flux": {"kind": "eligible"},
        "verdict_status": "authoritative",
        "certification_ceiling": "validated_point",
        "validation_status": "validated",
        "is_flux_active": True,
    }


def _extrapolated_sio_carrier() -> dict[str, object]:
    return {
        "species_id": "SiO",
        "pressure": {"kind": "value", "pa": 1.0},
        "flux": {"kind": "eligible"},
        "verdict_status": "status_bearing_non_authoritative",
        "certification_ceiling": "never",
        "validation_status": "pending_validation",
        "is_flux_active": True,
        "authority_level": "extrapolated",
        "valid_range_K": [1400.0, 2200.0],
        "reason": "outside certified SiO source band",
    }


def _refused_sio_carrier() -> dict[str, object]:
    return {
        "species_id": "SiO",
        "pressure": {"kind": "refusal", "reason": "missing SiO carrier input"},
        "flux": {"kind": "refusal", "reason": "missing SiO carrier input"},
        "is_refused": True,
        "authority_level": "refused",
        "reason": "missing SiO carrier input",
    }


def _switched_silica_snapshots(
    capture_kg: float = 12.5,
    *,
    authority: dict[str, object] | None = None,
) -> tuple[SimpleNamespace, ...]:
    authority = authority or _authoritative_sio_carrier()
    return (
        SimpleNamespace(
            c2a_staged_gas={
                "stage_name": "alkali_early_fe",
                "gas_cover_mode": "po2_hold",
            },
            condensed_by_stage_species_delta={},
            evap_flux=SimpleNamespace(carrier_authority_by_species={"SiO": authority}),
        ),
        SimpleNamespace(
            c2a_staged_gas={
                "stage_name": "sio_window",
                "gas_cover_mode": "pn2_sweep",
            },
            condensed_by_stage_species_delta={(3, "SiO"): capture_kg},
            evap_flux=SimpleNamespace(carrier_authority_by_species={"SiO": authority}),
        ),
    )


def test_silica_objective_separates_route_from_authority_and_refuses_unavailable() -> None:
    profile = _product_claiming_profile()
    unqualified = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(_execution()),
    )
    assert unqualified.objectives.as_mapping()["pure_silica_glass_kg"] == pytest.approx(0.0)
    unqualified_evidence = unqualified.objectives.evidence["pure_silica_glass_kg"]
    assert unqualified_evidence["flag"] == objective_module._SILICA_UNQUALIFIED_FLAG
    assert unqualified_evidence["unqualified_capture_kg"] == pytest.approx(12.5)
    assert unqualified_evidence["qualified_product_kg"] == pytest.approx(0.0)

    qualified_execution = _execution()
    qualified_execution.simulator.record.snapshots = _switched_silica_snapshots()
    qualified = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(qualified_execution),
    )
    assert qualified.objectives.as_mapping()["pure_silica_glass_kg"] == pytest.approx(12.5)
    qualified_evidence = qualified.objectives.evidence["pure_silica_glass_kg"]
    assert "flag" not in qualified_evidence
    assert qualified_evidence["qualified_product_kg"] == pytest.approx(12.5)
    assert qualified_evidence["unqualified_capture_kg"] == pytest.approx(0.0)

    flagged_execution = _execution()
    flagged_execution.simulator.record.snapshots = _switched_silica_snapshots(
        authority=_extrapolated_sio_carrier()
    )
    flagged = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(flagged_execution),
    )
    assert flagged.objectives.as_mapping()["pure_silica_glass_kg"] == pytest.approx(12.5)
    flagged_evidence = flagged.objectives.evidence["pure_silica_glass_kg"]
    assert "flag" not in flagged_evidence
    assert flagged_evidence["qualified_product_kg"] == pytest.approx(0.0)
    assert flagged_evidence["unqualified_capture_kg"] == pytest.approx(0.0)
    assert flagged_evidence["certification_flag"] == {
        "status": "flagged prediction",
        "authority": "extrapolated",
        "band": [1400.0, 2200.0],
        "reason": "outside certified SiO source band",
    }

    refused_execution = _execution()
    refused_execution.simulator.record.snapshots = _switched_silica_snapshots(
        authority=_refused_sio_carrier()
    )
    refused = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(refused_execution),
    )
    assert refused.objectives.as_mapping()["pure_silica_glass_kg"] == pytest.approx(12.5)
    refused_evidence = refused.objectives.evidence["pure_silica_glass_kg"]
    assert refused_evidence["value_status"] == "partial"
    assert refused_evidence["total_basis"] == "lower_bound"
    assert "flag" not in refused_evidence
    assert refused_evidence["certification_flag"] == {
        "status": "unavailable",
        "authority": "refused",
        "band": None,
        "reason": "missing SiO carrier input",
    }
    assert refused_evidence["availability_flag"]["status"] == "partial"
    assert {item["species"] for item in refused_evidence["excluded"]} == {"SiO"}


def test_pO2_enforcement_rows_surface_in_optimizer_result_artifact() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(
            _execution(
                backend_status="ok",
                per_hour=(
                    {
                        "hour": 1,
                        "campaign": "C2A",
                        "T_C": 625.0,
                        "pO2_enforcement": {
                            "hour": 1,
                            "setpoint_mbar": 3.0,
                            "achieved_mbar": 1.0,
                            "limited_by_total_pressure": True,
                            "status": "clipped_to_total_pressure",
                        },
                    },
                ),
            )
        ),
    )

    assert result.run_reference is not None
    trace = result.run_reference.trace
    assert trace["pO2_enforcement_by_hour"] == [
        {
            "hour": 1,
            "setpoint_mbar": 3.0,
            "achieved_mbar": 1.0,
            "limited_by_total_pressure": True,
            "status": "clipped_to_total_pressure",
        }
    ]


def test_objective_definitions_keep_profile_order_as_ordinal() -> None:
    definitions = objective_definitions(_product_claiming_profile())

    assert [(definition.metric, definition.sense, definition.ordinal) for definition in definitions] == [
        ("pure_silica_glass_kg", "maximize", 0),
        ("oxygen_kg", "maximize", 1),
        (ENERGY_ELECTRICAL_PLUS_EVAPORATION_METRIC, "minimize", 2),
        ("duration_h", "minimize", 3),
    ]


def test_missing_objective_output_on_feasible_run_aborts_as_engine_bug() -> None:
    execution = _execution()
    delattr(
        execution.simulator,
        "energy_electrical_plus_evaporation_cumulative_kWh",
    )
    delattr(execution.simulator.record, "energy_electrical_plus_evaporation_kWh")

    with pytest.raises(
        EngineBugAbort,
        match="energy_electrical_plus_evaporation_kWh is missing",
    ) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(execution),
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG


def test_composition_target_missing_pool_aborts_as_engine_bug() -> None:
    execution = _execution()
    execution.simulator.train.stages[3].collected_kg = {}
    execution.trace.condensed_by_stage_species_delta = ({},)
    profile = _composition_eval_profile(
        "captured_stage_3_silica",
        target_id="pc-missing-pool",
    )
    profile["constraints"] = {"gates": ["coating"]}

    with pytest.raises(EngineBugAbort, match="captured_stage_3_silica") as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=profile,
            executor=FakeExecutor(execution),
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG


def test_composition_target_terminal_rump_unearned_is_infeasible() -> None:
    trace = _trace()
    trace.rump_terminal = {"status": "not_earned", "reason": "kernel_liquidus_disagree"}
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_composition_eval_profile(
            "terminal_rump_earned",
            target_id="pc-ceramic-test",
            oxides={"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
        ),
        executor=FakeExecutor(_execution(trace=trace)),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert result.objectives is None
    assert result.failing_gates == ("rump_terminal",)
    assert "rump_terminal_unproven" in result.notes


def test_composition_target_terminal_rump_completed_run_scores_with_trace() -> None:
    # SC-109: missing rump_terminal + backend ok is unevaluable, not completed_run.
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_composition_eval_profile(
            "terminal_rump_earned",
            target_id="pc-ceramic-test",
            oxides={"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
        ),
        executor=FakeExecutor(_execution(backend_status="ok")),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert result.objectives is None
    assert result.failing_gates == ("rump_terminal",)
    assert "rump_terminal_completion_unknown" in result.notes


def test_warm_start_terminal_best_tap_uses_extended_configured_hours() -> None:
    target_id = "pc-warm-terminal"
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_best_tap_composition_profile(
            tap_hour=26,
            warm_start=True,
            target_id=target_id,
        ),
        executor=FakeExecutor(_best_tap_execution(26)),
    )

    assert result.feasible
    assert result.eval_spec is not None
    assert result.eval_spec.hours == 26
    assert result.objectives is not None
    payload = result.objectives.evidence[f"composition_target:{target_id}"][
        "composition_target"
    ]
    instruction = payload["operator_instruction"]
    assert payload["tap_hour"] == 26
    assert payload["configured_hours"] == 26
    assert payload["tap_provenance"] == "completed_run"
    assert payload["truncated_recipe"]["provenance"] == "completed_run"
    assert instruction["tap_hour"] == 26
    assert instruction["configured_hours"] == 26
    assert instruction["provenance"] == "completed_run"


def test_terminal_rump_best_tap_does_not_score_mid_run_snapshot_as_terminal() -> None:
    target_id = "pc-terminal-rump-true-terminal"
    profile = _best_tap_composition_profile(
        tap_hour=12,
        warm_start=False,
        target_id=target_id,
    )
    window = profile["objectives"][0]["target"]["composition_window"]
    window["oxides"] = {"CaO": {"min": 90.0, "max": 100.0, "weight": 1.0}}
    execution = _best_tap_execution(12)
    execution.simulator.atom_ledger = _TerminalSiO2Ledger()

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(execution),
    )

    assert result.feasible
    assert result.objectives is not None
    assert result.objectives.as_mapping()[f"composition_target:{target_id}"] == (
        pytest.approx(0.0)
    )
    payload = result.objectives.evidence[f"composition_target:{target_id}"][
        "composition_target"
    ]
    assert payload["tap_hour"] == 12
    assert payload["tap_provenance"] == "tap_truncated"
    assert payload["terminal_rump_source"] == "tap_truncated"
    assert payload["terminal_rump_nonterminal_reason"] == (
        "terminal_rump_nonterminal_best_tap"
    )
    assert payload["resolved_composition"]["oxide_wt_pct"] == {}


def test_terminal_rump_best_tap_rejects_aligned_mid_run_cleaned_melt_as_terminal() -> None:
    target_id = "pc-terminal-rump-aligned-mid-run"
    profile = _best_tap_composition_profile(
        tap_hour=12,
        warm_start=False,
        target_id=target_id,
    )
    window = profile["objectives"][0]["target"]["composition_window"]
    window["oxides"] = {"CaO": {"min": 90.0, "max": 100.0, "weight": 1.0}}
    execution = _best_tap_execution(12)

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(execution),
    )

    assert result.feasible
    assert result.objectives is not None
    assert result.objectives.as_mapping()[f"composition_target:{target_id}"] == (
        pytest.approx(0.0)
    )
    payload = result.objectives.evidence[f"composition_target:{target_id}"][
        "composition_target"
    ]
    assert payload["tap_hour"] == 12
    assert payload["configured_hours"] == 24
    assert payload["tap_provenance"] == "tap_truncated"
    assert payload["terminal_rump_source"] == "tap_truncated"
    assert payload["terminal_rump_nonterminal_reason"] == (
        "terminal_rump_nonterminal_best_tap"
    )


def test_terminal_rump_completed_best_tap_uses_terminal_slag_not_cleaned_melt() -> None:
    target_id = "pc-terminal-rump-true-terminal-ledger"
    profile = _best_tap_composition_profile(
        tap_hour=24,
        warm_start=False,
        target_id=target_id,
    )
    window = profile["objectives"][0]["target"]["composition_window"]
    window["oxides"] = {"CaO": {"min": 90.0, "max": 100.0, "weight": 1.0}}
    execution = _best_tap_execution(24)
    execution.simulator.atom_ledger = _MidRunCaOTerminalSiO2Ledger()

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(execution),
    )

    assert result.feasible
    assert result.objectives is not None
    assert result.objectives.as_mapping()[f"composition_target:{target_id}"] == (
        pytest.approx(0.0)
    )
    payload = result.objectives.evidence[f"composition_target:{target_id}"][
        "composition_target"
    ]
    assert payload["tap_hour"] == 24
    assert payload["tap_provenance"] == "completed_run"
    assert payload["terminal_rump_source"] == "earned_crash"
    assert payload["resolved_composition"]["oxide_wt_pct"]["CaO"] == pytest.approx(0.0)


def test_undeclared_thermal_window_schedules_run_hours_as_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        evaluate_module,
        "_furnace_ceiling_C",
        lambda *args, **kwargs: (950.0, "test_ceiling"),
    )

    schedule = evaluate_module._profile_thermal_window_schedule(
        PROFILE["run"],
        profile=PROFILE,
        recipe_patch=RecipePatch({}),
        constraints=None,
        setpoints={},
    )

    assert schedule is not None
    assert schedule["campaign"] == "C0"
    assert schedule["overrides"]["thermal_window_duration_h"] == pytest.approx(
        PROFILE["run"]["hours"]
    )


def test_warm_start_mid_window_best_tap_is_absolute_truncated_with_preheat() -> None:
    target_id = "pc-warm-mid-window"
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_best_tap_composition_profile(
            tap_hour=24,
            warm_start=True,
            target_id=target_id,
        ),
        executor=FakeExecutor(_best_tap_execution(24)),
    )

    assert result.feasible
    assert result.eval_spec is not None
    assert result.eval_spec.hours == 26
    assert result.objectives is not None
    payload = result.objectives.evidence[f"composition_target:{target_id}"][
        "composition_target"
    ]
    instruction = payload["operator_instruction"]
    truncated = payload["truncated_recipe"]
    assert payload["tap_hour"] == 24
    assert payload["configured_hours"] == 26
    assert payload["tap_provenance"] == "tap_truncated"
    assert payload["thermal_window_preheat_hours"] == pytest.approx(2.0)
    assert instruction["tap_hour"] == 24
    assert instruction["configured_hours"] == 26
    assert instruction["provenance"] == "tap_truncated"
    assert instruction["thermal_window_preheat_hours"] == pytest.approx(2.0)
    assert truncated["provenance"] == "tap_truncated"
    assert truncated["operator_instruction"]["thermal_window_preheat_hours"] == (
        pytest.approx(2.0)
    )


def test_lab_schedule_best_tap_reports_window_semantics_and_sample_basis() -> None:
    target_id = "pc-lab-schedule-window"
    profile = _best_tap_composition_profile(
        tap_hour=24,
        warm_start=False,
        target_id=target_id,
    )
    profile["run"] = {
        **profile["run"],
        "lab_schedule": _lab_schedule_best_tap_window(),
    }

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(_best_tap_execution(24)),
    )

    assert result.feasible
    assert result.eval_spec is not None
    assert result.eval_spec.hours == 26
    assert result.objectives is not None
    payload = result.objectives.evidence[f"composition_target:{target_id}"][
        "composition_target"
    ]
    instruction = payload["operator_instruction"]
    truncated = payload["truncated_recipe"]
    window = payload["lab_schedule_window_semantics"]
    assert payload["thermal_window_preheat_hours"] == pytest.approx(2.0)
    assert window["measured_window_start_h"] == pytest.approx(2.0)
    assert window["measured_window_end_h"] == pytest.approx(24.0)
    assert window["cooldown_h"] == pytest.approx(2.0)
    assert payload["deposit_sample_basis"] == "after_cooldown"
    assert instruction["lab_schedule_window_semantics"] == window
    assert instruction["deposit_sample_basis"] == "after_cooldown"
    assert truncated["lab_schedule_window_semantics"] == window
    assert truncated["operator_instruction"]["deposit_sample_basis"] == (
        "after_cooldown"
    )


def test_cold_best_tap_keeps_completed_run_without_preheat_metadata() -> None:
    target_id = "pc-cold-terminal"
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_best_tap_composition_profile(
            tap_hour=24,
            warm_start=False,
            target_id=target_id,
        ),
        executor=FakeExecutor(_best_tap_execution(24)),
    )

    assert result.feasible
    assert result.eval_spec is not None
    assert result.eval_spec.hours == 24
    assert result.objectives is not None
    payload = result.objectives.evidence[f"composition_target:{target_id}"][
        "composition_target"
    ]
    instruction = payload["operator_instruction"]
    assert payload["tap_hour"] == 24
    assert payload["configured_hours"] == 24
    assert payload["tap_provenance"] == "completed_run"
    assert instruction["provenance"] == "completed_run"
    assert "thermal_window_preheat_hours" not in payload
    assert "thermal_window_preheat_hours" not in instruction


def test_trace_only_out_of_domain_terminal_rump_cannot_score_completed_run() -> None:
    trace = _trace()
    trace.backend_status = "out_of_domain"

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_composition_eval_profile(
            "terminal_rump_earned",
            target_id="pc-ceramic-test",
            oxides={"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
        ),
        executor=FakeExecutor(_execution(trace=trace)),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert result.objectives is None
    assert result.failing_gates == ("rump_terminal",)
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "out_of_domain"
    assert result.run_reference.trace["rump_terminal"]["status"] == "not_earned"
    assert "rump_terminal_unproven" in result.notes
    assert "completed_run" not in result.notes


def test_trace_only_out_of_domain_earned_rump_terminal_scores_earned_crash() -> None:
    trace = _trace()
    trace.backend_status = "out_of_domain"
    trace.backend_diagnostics = _crash_diagnostics(temperature_C=1100.0)
    execution = _execution(trace=trace, freeze_curve=_kernel_curve())

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_composition_eval_profile(
            "terminal_rump_earned",
            target_id="pc-ceramic-test",
            oxides={"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
        ),
        executor=FakeExecutor(execution),
    )

    assert result.feasible
    assert result.failure_category is None
    assert result.objectives is not None
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "out_of_domain"
    assert result.run_reference.trace["rump_terminal"]["status"] == "earned"
    assert result.run_reference.trace["composition_target"]["terminal_rump_source"] == "earned_crash"


def test_composition_target_coating_gate_uses_runner_report_not_delta_heuristic() -> None:
    trace = _trace()
    delattr(trace, "wall_deposit_by_segment_species_delta")
    delattr(trace, "wall_deposit_sticking_authority")
    trace.wall_deposit_by_segment_species_kg = {}
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_composition_eval_profile(
            "residual_rump_at_stop",
            target_id="glass-clear-post-fe-v1",
        ),
        executor=FakeExecutor(_execution(trace=trace)),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    # Green attaches a complete objective vector on an infeasible candidate.
    # The coating verdict excludes it from best(); the vector is not a pass.
    assert result.failing_gates == ("coating",)
    coating = result.feasibility_margins["coating"]
    # A non-authoritative runner report cannot turn nominal ledger zero into a pass.
    assert coating.observed is None
    assert coating.status == "unavailable"
    assert coating.authoritative is False
    assert coating.status_payload["coating_constraint_mode"] == (
        "upstream_deposit_fraction"
    )
    assert coating.status_payload["coating_constraint_authoritative"] is False
    # Sourcing proof: the delta heuristic was deleted from the trace above, so
    # the per-campaign deposition rate in the payload can only have come from
    # the runner wall-fouling report.
    assert coating.status_payload["wall_deposit_kg_per_campaign"] == 0.0
    assert "coating unavailable" in coating.detail


def test_diverted_stage3_bypass_wall_deposit_is_scored_as_upstream() -> None:
    trace = _trace()
    trace.stage3_route_diagnostic = {"stage3_route": "divert"}
    trace.wall_deposit_by_segment_species_kg = {
        ("stage_3_bypass_to_stage_4", "Na"): 0.75,
    }
    trace.wall_zone_by_segment = {"stage_3_bypass_to_stage_4": "Hot"}

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_composition_eval_profile(
            "residual_rump_at_stop",
            target_id="diverted-stage3-wall-deposit",
        ),
        executor=FakeExecutor(_execution(trace=trace)),
    )

    assert not result.feasible
    assert result.failing_gates == ("coating",)
    coating = result.feasibility_margins["coating"]
    reason = coating.status_payload["coating_violation_reasons"][0]
    record = coating.status_payload["upstream_wall_deposit_records"][0]
    assert reason["reason"] == "upstream_wall_deposit_fraction_exceeded"
    assert reason["segment"] == "stage_3_bypass_to_stage_4"
    assert reason["deposit_kg_per_campaign"] == pytest.approx(0.75)
    assert record["scope"] == "upstream"
    assert record["segment"] == "stage_3_bypass_to_stage_4"


def _measured_carrier_flux(
    snapshot: HourSnapshot,
    species: str,
    kg_hr: float,
) -> EvaporationFlux:
    """Computed rate and inventory operands for one measured carrier.

    The coating overlay treats this kilogram as supply. A carrier with
    neither parent nor ratio is a typed conservation gap, so the fixture
    names a private oxide. The recorded inventory map gives that parent a
    nonbinding charge under the authoritative-map ruling.
    """

    parent_oxide = f"_measured_{species}"
    snapshot.inventory.melt_oxide_kg[parent_oxide] = 1.0
    flux = EvaporationFlux(species_kg_hr={species: kg_hr})
    flux.carrier_authority_by_species[species] = {
        "parent_oxide": parent_oxide,
        "stoich_oxide_per_vapor": 1.0,
    }
    return flux


def test_optimizer_overlay_bounds_refused_wall_species_from_snapshot_flux() -> None:
    trace = _trace()
    trace.wall_deposit_sticking_authority = {
        "authoritative_for_deposit_mass": False,
        "code": "wall_saturation_pressure_refused",
        "wall_saturation_pressure_refused_species": ["CrO2"],
    }
    snapshot = _snapshot()
    snapshot.duration_h = 2.0
    snapshot.evap_flux = _measured_carrier_flux(snapshot, "CrO2", 2.0e-4)
    execution = _execution(trace=trace, snapshots=(snapshot,))

    overlay = evaluate_module._trace_with_optimizer_coating_report(
        execution,
        PhysicsConstraintSet(active_gates=("coating",)),
        spec=SimpleNamespace(mass_kg=1.0),
    )
    report = overlay.wall_fouling_report

    assert report[
        "wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign"
    ] == {"CrO2": pytest.approx(4.0e-4)}
    coating = PhysicsConstraintSet(active_gates=("coating",)).coating(
        overlay
    )
    assert coating.feasible
    assert coating.status_payload["coating_warning_flags"][0]["species"] == "CrO2"


def test_optimizer_overlay_null_wall_deposit_entry_is_unavailable() -> None:
    """b-808: a null segment deposit is excluded, not priced as zero."""

    trace = _trace()
    trace.wall_deposit_by_segment_species_kg = {("hot_wall", "SiO"): None}
    overlay = evaluate_module._trace_with_optimizer_coating_report(
        _execution(trace=trace),
        PhysicsConstraintSet(active_gates=("coating",)),
        spec=SimpleNamespace(mass_kg=1.0),
    )
    coating = PhysicsConstraintSet(active_gates=("coating",)).coating(overlay)

    assert coating.feasible is False
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert coating.status_payload["coating_verdict"] == "unavailable"
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] is None


def test_optimizer_overlay_null_species_does_not_hide_behind_other_refusal() -> None:
    trace = _trace()
    trace.wall_deposit_by_segment_species_kg = {("hot_wall", "SiO"): None}
    trace.wall_deposit_sticking_authority = {
        "authoritative_for_deposit_mass": False,
        "code": "wall_saturation_pressure_refused",
        "wall_saturation_pressure_refused_species": ["CrO2"],
    }
    snapshot = _snapshot()
    snapshot.duration_h = 2.0
    snapshot.evap_flux = _measured_carrier_flux(snapshot, "CrO2", 1.0e-4)
    execution = _execution(trace=trace, snapshots=(snapshot,))
    overlay = evaluate_module._trace_with_optimizer_coating_report(
        execution,
        PhysicsConstraintSet(active_gates=("coating",)),
        spec=SimpleNamespace(mass_kg=1.0),
    )
    coating = PhysicsConstraintSet(active_gates=("coating",)).coating(overlay)

    assert coating.status_payload["coating_verdict"] == "unavailable", (
        "verdict="
        f"{coating.status_payload['coating_verdict']}, certain="
        f"{coating.status_payload['certain_upstream_deposit_kg_per_campaign']}, "
        "upper="
        f"{coating.status_payload['upstream_wall_deposit_upper_bound_kg_per_campaign']}"
    )
    assert overlay.wall_fouling_report["wall_quantity_unavailable_species"] == [
        "SiO"
    ]
    assert overlay.wall_fouling_report[
        "wall_saturation_pressure_refused_flux_upper_bounds_kg_per_campaign"
    ] == {"CrO2": pytest.approx(2.0e-4)}
    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert coating.status_payload[
        "certain_upstream_deposit_kg_per_campaign"
    ] == pytest.approx(0.0)
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] is None


def test_optimizer_overlay_null_refused_species_without_bound_is_unavailable() -> None:
    trace = _trace()
    trace.wall_deposit_by_segment_species_kg = {("hot_wall", "CrO2"): None}
    trace.wall_deposit_sticking_authority = {
        "authoritative_for_deposit_mass": False,
        "code": "wall_saturation_pressure_refused",
        "wall_saturation_pressure_refused_species": ["CrO2"],
    }
    overlay = evaluate_module._trace_with_optimizer_coating_report(
        _execution(trace=trace),
        PhysicsConstraintSet(active_gates=("coating",)),
        spec=SimpleNamespace(mass_kg=1.0),
    )
    coating = PhysicsConstraintSet(active_gates=("coating",)).coating(overlay)

    assert overlay.wall_fouling_report["wall_quantity_unavailable_species"] == [
        "CrO2"
    ]
    assert not coating.feasible
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] is None


def test_optimizer_overlay_null_species_keeps_gate_unavailable_over_limit() -> None:
    trace = _trace()
    trace.wall_deposit_by_segment_species_kg = {
        ("hot_wall", "SiO"): None,
        ("hot_wall", "Fe"): 6.0e-4,
    }
    overlay = evaluate_module._trace_with_optimizer_coating_report(
        _execution(trace=trace),
        PhysicsConstraintSet(active_gates=("coating",)),
        spec=SimpleNamespace(mass_kg=1.0),
    )
    coating = PhysicsConstraintSet(active_gates=("coating",)).coating(overlay)

    assert coating.status == "unavailable"
    assert coating.status_payload["coating_verdict"] == "unavailable"
    assert coating.status_payload[
        "certain_upstream_deposit_kg_per_campaign"
    ] == pytest.approx(6.0e-4)
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] is None


def test_optimizer_overlay_null_refused_species_stays_flux_bounded() -> None:
    """A null kilogram for a refused species is the flux bound, not a zero."""

    trace = _trace()
    trace.wall_deposit_by_segment_species_kg = {("hot_wall", "CrO2"): None}
    trace.wall_deposit_sticking_authority = {
        "authoritative_for_deposit_mass": False,
        "code": "wall_saturation_pressure_refused",
        "wall_saturation_pressure_refused_species": ["CrO2"],
    }
    snapshot = _snapshot()
    snapshot.duration_h = 2.0
    snapshot.evap_flux = _measured_carrier_flux(snapshot, "CrO2", 2.0e-4)
    execution = _execution(trace=trace, snapshots=(snapshot,))
    overlay = evaluate_module._trace_with_optimizer_coating_report(
        execution,
        PhysicsConstraintSet(active_gates=("coating",)),
        spec=SimpleNamespace(mass_kg=1.0),
    )
    coating = PhysicsConstraintSet(active_gates=("coating",)).coating(overlay)

    assert coating.feasible
    assert coating.status == "warning"
    assert coating.status_payload["coating_warning_flags"][0]["species"] == "CrO2"
    assert coating.status_payload[
        "upstream_wall_deposit_upper_bound_kg_per_campaign"
    ] == pytest.approx(4.0e-4)

    from simulator.cost_parameters import CostParameters

    execution.simulator.record.cost_rollup = {
        "run_input_cost": {"owner_ratify_money_projection": 20.0},
    }
    summary = objective_module.product_summary(
        execution,
        {"feedstock": "lunar_mare_low_ti"},
        cost_parameters=CostParameters(
            electricity_cost_per_kWh=1.0,
            furnace_resinter_cost_usd=1.0,
            depreciation_expense_per_run=1.0,
            generic_reagent_cost_per_kg=1.0,
            shuttle_reagent_replacement_cost_per_kg={
                "Na": 1.0,
                "K": 1.0,
                "Mg": 1.0,
                "Ca": 1.0,
            },
        ),
        coating_margin=coating,
    )
    assert summary["coating_status"] == "warning"
    assert "coating_unavailable_reason" not in summary
    # d-429: the flux bound keeps coating status known, but this run's
    # qualified-fouling lifetime is unpriced. Exclude its furnace-cost term;
    # the population comparison flags the exclusion instead of scoring zero.
    assert summary["furnace_amortization_status"] == "batch_cost_unavailable"
    assert summary["furnace_amortization_cost_per_run_usd"] is None


def test_parametric_null_campaign_deposit_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A null parametric campaign total must not collapse to a measured zero."""

    import simulator.runner as runner_module

    monkeypatch.setattr(
        runner_module,
        "_wall_fouling_report",
        lambda *_args, **_kwargs: {
            "campaigns_to_resinter": "resinter_threshold_kg / 0",
            "aggregate_campaigns_to_resinter": "resinter_threshold_kg / 0",
            "authoritative_for_resinter": True,
            "output_status": "authoritative",
            "status_reason": "",
            "wall_deposit_kg_per_campaign": None,
        },
    )
    trace = _trace()
    trace.wall_deposit_by_segment_species_kg = {}
    overlay = evaluate_module._trace_with_optimizer_coating_report(
        _execution(trace=trace),
        PhysicsConstraintSet(active_gates=("coating",)),
        spec=SimpleNamespace(mass_kg=1.0),
    )
    coating = PhysicsConstraintSet(active_gates=("coating",)).coating(overlay)

    assert coating.feasible is False
    assert coating.status == "unavailable"
    assert coating.observed is None
    assert coating.status_payload["coating_verdict"] == "unavailable"


def test_optimizer_coating_overlay_preserves_proven_zero_authority() -> None:
    trace = _trace()
    trace.wall_deposit_by_segment_species_kg = {("hot_wall", "SiO"): 0.0}
    trace.wall_zone_by_segment = {"hot_wall": "Hot"}

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_composition_eval_profile(
            "residual_rump_at_stop",
            target_id="glass-clear-post-fe-v1",
        ),
        executor=FakeExecutor(_execution(trace=trace)),
    )

    coating = result.feasibility_margins["coating"]
    assert coating.feasible is True
    assert coating.authoritative is True
    assert coating.status == "available"
    assert coating.status_reason == ""
    assert coating.status_payload["sticking_alpha_authority"]["code"] == (
        "wall_deposit_sticking_alpha_provenance"
    )


def test_runner_wall_fouling_report_emits_continuous_optimizer_margin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.runner as runner_module

    monkeypatch.setattr(
        runner_module,
        "_wall_fouling_report",
        lambda *_args, **_kwargs: {
            "campaigns_to_resinter": 9.0,
            "aggregate_campaigns_to_resinter": 12.0,
            "resinter_threshold_kg": 4.5,
            "wall_deposit_kg_per_campaign": 0.5,
            "authoritative_for_resinter": True,
            "output_status": "authoritative",
            "status_reason": "",
            "sticking_alpha_authority": {"citation_status": "CITED"},
        },
    )
    profile = {
        **PROFILE,
        "constraints": {
            **PROFILE["constraints"],
            "gates": ["coating"],
            "coating_min_campaigns_to_resinter": 10.123,
        },
    }

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(_execution()),
    )

    assert result.feasible
    assert result.failing_gates == ()
    coating = result.feasibility_margins["coating"]
    assert coating.margin == pytest.approx(0.0)
    assert coating.observed == pytest.approx(5.0e-4)
    assert coating.status_payload["campaigns_to_resinter_worst_segment"] == pytest.approx(9.0)
    assert coating.status_payload["campaigns_to_resinter_total"] == pytest.approx(12.0)
    assert coating.status_payload["resinter_threshold_kg"] == pytest.approx(4.5)
    assert coating.status_payload["wall_deposit_kg_per_campaign"] == pytest.approx(0.5)
    assert coating.status_payload["sticking_alpha_authority"] == {
        "citation_status": "CITED",
    }


def test_inactive_coating_gate_does_not_construct_runner_overlay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.runner as runner_module

    def fail_if_called(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("inactive coating gate constructed runner overlay")

    monkeypatch.setattr(runner_module, "_wall_fouling_report", fail_if_called)

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(_execution()),
    )

    assert result.feasible


def test_parametric_runner_fouling_report_binds_no_unqualified_deposition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.runner as runner_module

    monkeypatch.setattr(
        runner_module,
        "_wall_fouling_report",
        lambda *_args, **_kwargs: {
            "campaigns_to_resinter": "resinter_threshold_kg / 0.5",
            "resinter_threshold_basis": "parameter required",
            "authoritative": True,
            "authoritative_for_resinter": True,
            "verdict_authoritative": True,
            "output_status": "authoritative",
            "status": "available",
            "status_reason": "",
            "nominal_verdict": "slow-fouling",
            "verdict": "slow-fouling",
            "wall_deposit_kg_per_campaign": 0.5,
        },
    )
    profile = {
        **PROFILE,
        "constraints": {"gates": ["coating"]},
    }

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(_execution()),
    )

    assert result.feasible
    assert result.failing_gates == ()
    coating = result.feasibility_margins["coating"]
    assert coating.feasible
    assert coating.authoritative is False
    report = result.feasibility_margins["coating"].status_payload
    assert report["campaigns_to_resinter"] == "resinter_threshold_kg / 0.5"
    assert report["campaigns_to_resinter_worst_segment"] == (
        "resinter_threshold_kg / 0.5"
    )
    assert report["campaigns_to_resinter_total"] == "resinter_threshold_kg / 0.5"
    assert report["resinter_threshold_basis"] == "parameter required"
    assert report["authoritative"] is False
    assert report["authoritative_for_resinter"] is False
    assert report["verdict_authoritative"] is False
    assert report["output_status"] == "non-authoritative-threshold"
    assert report["status"] == "warning"
    assert report["verdict"] == "non-authoritative"
    assert report["nominal_verdict"] == "slow-fouling"
    assert report["coating_constraint_mode"] == "upstream_deposit_fraction"
    assert report["coating_constraint_authoritative"] is True


def test_knudsen_snapshot_replacement_preserves_coating_overlay() -> None:
    trace = _trace()
    trace.snapshots = (
        SimpleNamespace(
            knudsen_regime_summary={
                "status": "ok",
                "regime": "viscous",
                "knudsen_number": 0.001,
            }
        ),
    )
    report = {"campaigns_to_resinter_total": 7.0}
    overlay = evaluate_module._TraceAttributeOverlay(
        trace,
        {"wall_fouling_report": report},
    )

    prepared, missing = evaluate_module._trace_with_knudsen_observables(overlay)

    assert missing is None
    assert prepared is not overlay
    assert prepared.wall_fouling_report is report
    assert prepared.snapshots[0].knudsen_regime_summary["segments"]


def test_composition_target_constraint_augmentation_skips_stub_smoke_constraints() -> None:
    profile = _composition_eval_profile("residual_rump_at_stop")
    stub_smoke_constraints = object()

    assert (
        _composition_target_constraints(profile, stub_smoke_constraints)
        is stub_smoke_constraints
    )


def test_composition_target_require_coating_gate_false_skips_coating_gate() -> None:
    trace = _trace()
    delattr(trace, "wall_deposit_by_segment_species_delta")
    profile = _composition_eval_profile(
        "residual_rump_at_stop",
        target_id="glass-clear-post-fe-v1",
    )
    profile["objectives"][0]["target"]["require_coating_gate"] = False

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=FakeExecutor(_execution(trace=trace)),
    )

    assert result.feasible
    assert result.failing_gates == ()


def test_legacy_metric_profile_does_not_force_coating_gate() -> None:
    trace = _trace()
    delattr(trace, "wall_deposit_by_segment_species_delta")

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(_execution(trace=trace)),
    )

    assert result.feasible
    assert result.failing_gates == ()


def test_invalid_patch_rejected_before_run() -> None:
    executor = FakeExecutor(_execution(backend_status="unavailable"))
    result = evaluate(
        RecipePatch({("campaigns", "C0", "label"): "bad"}),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=executor,
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INVALID_PATCH
    assert result.objectives is None
    assert result.eval_spec is None
    assert executor.calls == 0


@pytest.mark.parametrize(
    "exc",
    [
        MalformedRecipeError("C0 recipe temperature endpoints no longer parse"),
        MalformedRecipeError("C2A recipe ramp shape is malformed"),
        PoisonedHourError(
            PoisonedHourState(
                hour=18,
                committed_transition_count=1,
                aborting_exception_summary=(
                    "MalformedRecipeError: melt pressure config changed shape"
                ),
                aborting_exception_type=MalformedRecipeError,
            )
        ),
    ],
    ids=(
    "malformed-temperature-new-wording",
    "malformed-rate-new-wording",
    "poisoned-hour-new-wording",
    ),
)
def test_recipe_value_error_raised_by_executor_is_scored_with_artifacts(
    exc: Exception,
) -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(exc=exc),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INVALID_RECIPE
    assert result.eval_spec is not None
    assert result.cache_key == cache_key(result.eval_spec)
    assert result.notes


def test_scalar_c0_temperature_range_patch_is_scored_by_c1() -> None:
    schema = RecipeSchema()
    path = ("campaigns", "C0", "temp_range_C")
    scalar = schema.spec_for(path).low

    class MalformedRangeExecutor:
        calls = 0
        config: object | None = None

        def execute(self, config: object) -> object:
            self.calls += 1
            self.config = config
            raise MalformedRecipeError("unrecognized temperature-range payload")

    executor = MalformedRangeExecutor()
    result = evaluate(
        RecipePatch({path: scalar}),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=executor,
        schema=schema,
    )

    assert executor.calls == 1
    assert executor.config is not None
    assert executor.config.setpoints["campaigns"]["C0"]["temp_range_C"] == scalar
    assert not result.feasible
    assert result.failure_category is FailureCategory.INVALID_RECIPE
    assert result.eval_spec is not None
    assert result.cache_key == cache_key(result.eval_spec)


def test_unknown_value_error_still_aborts_as_engine_bug() -> None:
    with pytest.raises(EngineBugAbort):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(exc=ValueError("unexpected evaluator bug")),
        )


def test_backend_unavailable_aborts_distinct_from_engine_bug() -> None:
    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(exc=BackendUnavailableError("missing binary")),
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE


@pytest.mark.parametrize(
    "exc",
    [
        ProposalRejected(
            "partial withdrawal from mixed-origin process.overhead_gas.Na "
            "requires an explicitly amalgamated pool"
        ),
        PoisonedHourError(
            PoisonedHourState(
                hour=160,
                committed_transition_count=3,
                aborting_exception_summary=(
                    "ProposalRejected: partial withdrawal from mixed-origin "
                    "process.overhead_gas.Na requires an explicitly "
                    "amalgamated pool"
                ),
                aborting_exception_type=ProposalRejected,
            )
        ),
    ],
    ids=("proposal-rejected", "poisoned-hour"),
)
def test_candidate_simulator_failures_are_typed_and_keep_detail(
    exc: Exception,
) -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(exc=exc),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.PHYSICS_REFUSED
    assert result.failing_gates == ("physics_refusal",)
    assert result.eval_spec is not None
    assert result.cache_key == cache_key(result.eval_spec)
    assert "process.overhead_gas.Na" in result.feasibility_margins[
        "physics_refusal"
    ].detail


def test_unavailable_carrier_overrides_poisoned_candidate_failure() -> None:
    error_message = (
        "ProposalRejected: partial withdrawal from mixed-origin "
        "process.overhead_gas.Na; PoisonedHourError: simulator hour 160 is poisoned"
    )
    execution = _execution(
        status="failed",
        error_message=error_message,
        backend_status="unavailable",
    )
    execution.failure_exception = PoisonedHourError(
        PoisonedHourState(
            hour=160,
            committed_transition_count=3,
            aborting_exception_summary="ProposalRejected: partial withdrawal",
            aborting_exception_type=ProposalRejected,
        )
    )

    with pytest.raises(BackendUnavailableAbort):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(execution=execution),
        )


def test_poisoned_backend_outage_still_aborts_as_unavailable() -> None:
    exc = PoisonedHourError(
        PoisonedHourState(
            hour=160,
            committed_transition_count=3,
            aborting_exception_summary="BackendUnavailableError: missing engine",
            aborting_exception_type=BackendUnavailableError,
        )
    )

    with pytest.raises(BackendUnavailableAbort):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(exc=exc),
        )


def test_direct_non_withdrawal_poison_aborts_as_engine_bug() -> None:
    message = "projected conservation failed for element Fe"
    exc = PoisonedHourError(
        PoisonedHourState(
            hour=160,
            committed_transition_count=3,
            aborting_exception_summary=f"ProposalRejected: {message}",
            aborting_exception_type=ProposalRejected,
        )
    )

    with pytest.raises(EngineBugAbort) as excinfo:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(exc=exc),
        )

    assert message in str(excinfo.value)


def test_backend_unavailable_green_path_accepts_available_real_backend() -> None:
    result = _backend_availability_fixture(available=True)

    assert result.feasible
    assert result.failure_category is None
    assert result.eval_spec is not None
    assert result.eval_spec.backend_name == "alphamelts"
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "ok"


def test_metallic_real_backend_eval_fails_out_of_domain_before_executor() -> None:
    real_profile = {
        **PROFILE,
        "feedstock": "m_type_metallic_phase",
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }

    class RejectExecutor:
        def execute(self, *_args, **_kwargs):
            raise AssertionError("executor must not run for non-silicate feedstock")

    result = evaluate(
        _valid_patch(),
        "m_type_metallic_phase",
        "high",
        profile=real_profile,
        executor=RejectExecutor(),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "out_of_domain"
    assert result.run_reference.backend_status_reason == "non_silicate_feedstock"
    assert "backend_status_reason=non_silicate_feedstock" in result.notes


def test_backend_unavailable_poison_pair_fires_named_gate() -> None:
    with pytest.raises(BackendUnavailableAbort) as raised:
        _backend_availability_fixture(available=False)

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert "missing binary" in str(raised.value)


def test_observable_unavailable_prose_is_not_backend_unavailable() -> None:
    """Red-by-revert: substring 'unavailable' must not mint absence.

    Invert: restore the nine-substring sniffer and this raises
    BackendUnavailableAbort because 'observable_unavailable' contains
    the word. The real failed-run path carries only the status token
    in the message — not a typed EngineWorkerUnavailable.
    """
    with pytest.raises(EngineBugAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(
                _execution(
                    status="failed",
                    error_message="observable_unavailable",
                )
            ),
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG
    assert raised.value.category is not FailureCategory.BACKEND_UNAVAILABLE


def test_engine_worker_unavailable_still_aborts_optimizer() -> None:
    """Genuine never-installed worker: type-keyed absence still aborts.

    Invert: drop the EngineWorkerUnavailable handler and this becomes
    EngineBugAbort. The executor raises the production absence type,
    not a prose string that says 'unavailable'.
    """
    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=FakeExecutor(
                exc=EngineWorkerUnavailable("ThermoEngine equilibrium")
            ),
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert EngineWorkerUnavailable.reason_code in {
        getattr(raised.value.__cause__, "reason_code", None),
        EngineWorkerUnavailable.reason_code,
    }


def test_real_backend_missing_backend_status_aborts_as_backend_unavailable() -> None:
    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }

    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=real_profile,
            executor=FakeExecutor(_execution()),
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert "backend_status missing" in str(raised.value)


def test_real_backend_unavailable_backend_status_aborts_as_backend_unavailable() -> None:
    """Production engine-absence carriers emit ``unavailable`` and must abort.

    This intentionally fails if the absence path becomes lenient or substitutes
    a correct-but-different token: ``unavailable`` is the closed-vocabulary
    report for an absent real backend, not an honest infeasible engine answer.
    """
    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }

    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=real_profile,
            executor=FakeExecutor(_execution(backend_status="unavailable")),
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert "backend_status='unavailable'" in str(raised.value)


def test_real_backend_refused_is_physics_refused_not_unavailable() -> None:
    """Red-by-revert: backend_status=refused must not abort the study.

    Invert: restore `if backend_status != "ok": raise BackendUnavailableAbort`
    and this raises. The execution is a completed run whose engine answered
    a physics refusal (Fe-free / unattainable fO2), not a missing backend.
    """
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _execution(
                backend_status="refused",
                backend_authoritative=False,
                reason="fo2_requires_iron",
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.PHYSICS_REFUSED
    assert result.failure_category is not FailureCategory.BACKEND_UNAVAILABLE
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "refused"
    assert "fo2_requires_iron" in result.notes


def test_environment_disposition_refusal_aborts_optimizer_evaluation() -> None:
    with pytest.raises(EvaluationAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=FakeExecutor(
                _execution(
                    status="refused",
                    reason="liquid_fraction_provider_failed",
                    error_message="MAGEMin worker could not be restarted",
                    backend_status="refused",
                    backend_authoritative=False,
                    refusal_diagnostic={
                        "reason": "liquid_fraction_provider_failed",
                        "provider_diagnostic": {
                            "backend_diagnostics": {
                                "projected_liquidus_diagnostics": {
                                    "backend_failure_disposition": "environment",
                                },
                            },
                        },
                    },
                )
            ),
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG
    assert "environment" in str(raised.value)


def test_real_backend_not_converged_is_timeout_not_unavailable() -> None:
    """Red-by-revert: unfinished computation must not be backend-unavailable.

    Invert: the != ok abort still fires and this raises BackendUnavailableAbort.
    """
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _execution(
                backend_status="not_converged",
                backend_authoritative=True,
                reason="empty_phases_present",
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.TIMEOUT
    assert result.failure_category is not FailureCategory.BACKEND_UNAVAILABLE
    assert result.objectives is None
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "not_converged"
    assert any("not_converged" in note for note in result.notes)


def test_whole_run_not_attempted_aborts_and_is_not_silent_relabel() -> None:
    """Pin: a whole-run ``not_attempted`` must abort, never PHYSICS_REFUSED.

    Production does not emit this token on the optimizer envelope.
    AlphaMELTS mid-run prior-close emits ``not_attempted`` on the kernel
    ``IntentResult`` rail, but ``core._get_equilibrium`` is pre-gated on
    ``backend.is_available()`` so a real backend raises before kernel
    dispatch, and ``RunExecutor._aggregate_backend_status`` returns the
    first of (unavailable, out_of_domain, not_converged) else *latest*,
    never a history member. This FakeExecutor injection is therefore a
    counterfactual.

    This test would fail if the behaviour were correct-but-different —
    a later redesign that made ``not_attempted`` a live whole-run honest
    answer with a dedicated ``ScoredResult``. Rewrite the pin in that
    case. It must keep failing on the silent relabel this pin exists to
    block: keeping the token in the honest-non-ok set so fallthrough
    reports never-attempted as attempted-and-refused-on-physics.
    """
    with pytest.raises(EngineBugAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=FakeExecutor(
                _execution(
                    backend_status="not_attempted",
                    backend_authoritative=True,
                    reason="prior transport closed",
                )
            ),
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG
    assert raised.value.category is not FailureCategory.PHYSICS_REFUSED
    assert raised.value.category is not FailureCategory.BACKEND_UNAVAILABLE
    message = str(raised.value)
    assert "not_attempted" in message
    assert "PHYSICS_REFUSED" in message


def test_run_reference_not_attempted_survives_result_store_translation() -> None:
    """Stored ``not_attempted`` survives fidelity translation and persistence.

    Production emits this token on the kernel IntentResult rail
    (alphaMELTS mid-run prior-close) and keeps it on stored
    ``RunReference.backend_status`` with ``evidence_class="melts"``.
    ResultStore._deserialize_run_reference reconstructs RunReference,
    so ``__post_init__`` re-enters canonical fidelity translation. The
    backend-status field remains the engine answer while ``runtime_status``
    carries the translated canonical disposition.

    The whole-run optimizer envelope is a different rail: evaluate()
    aborts with EngineBugAbort on the same token (see
    test_whole_run_not_attempted_aborts_and_is_not_silent_relabel)
    because it is not a candidate physics answer. That abort never
    reaches this boundary. The two rails do not contradict: the
    envelope refuses to *score* a whole-run ``not_attempted``; this
    rail *preserves* a stored token so it is not folded into absence
    or raised as UnknownFidelityVocabularyTokenError.

    Invert: remove the ``not_attempted`` alias-table translation and this
    raises UnknownFidelityVocabularyTokenError on construct / deserialize.
    """
    reference = evaluate_module.RunReference(
        status="ok",
        backend_name="alphamelts",
        backend_status="not_attempted",
        backend_authoritative=True,
        evidence_class="melts",
    )

    assert reference.backend_status == "not_attempted"
    assert reference.evidence_class == "melts"

    payload = _json_load(_json_dump(_serialize_run_reference(reference)))
    loaded = _deserialize_run_reference(payload, result_blob=None)

    assert payload["backend_status"] == "not_attempted"
    assert loaded is not None
    assert loaded.backend_status == "not_attempted"
    assert loaded.backend_status is not None
    assert loaded.backend_status != "unavailable"
    assert loaded.evidence_class == "melts"


@pytest.mark.parametrize(
    "backend_status",
    (
        "refused",
        "not_converged",
        "not_attempted",
        "unsupported",
        "non_authoritative",
    ),
)
def test_run_reference_translates_every_kernel_backend_status(
    backend_status: str,
) -> None:
    reference = evaluate_module.RunReference(
        status="ok",
        backend_name="alphamelts",
        backend_status=backend_status,
        backend_authoritative=True,
        evidence_class="melts",
    )

    assert reference.backend_status == backend_status
    assert reference.runtime_status == backend_status
    assert reference.degradation_reason == backend_status


@pytest.mark.parametrize(
    "backend_status",
    (
        "refused",
        "not_converged",
        "not_attempted",
        "unsupported",
        "non_authoritative",
    ),
)
def test_canonical_backend_trace_fields_translate_every_kernel_status(
    backend_status: str,
) -> None:
    trace_fields = evaluate_module._canonical_backend_trace_fields(
        _execution(
            backend_status=backend_status,
            backend_authoritative=True,
        ),
        backend_name="alphamelts",
    )
    assert trace_fields["backend_status"] == backend_status
    assert trace_fields["runtime_status"] == backend_status
    assert trace_fields["degradation_reason"] == backend_status


def test_never_installed_engine_importerror_still_aborts_optimizer() -> None:
    """Genuine missing library: ImportError type is absence, not prose.

    Invert: drop ImportError from the typed-absence set and this becomes
    EngineBugAbort. The executor raises the production initialize wrap
    for a never-installed ThermoEngine, not a backend_status token.
    """
    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=FakeExecutor(
                exc=ImportError(
                    "ThermoEngine transport unavailable: "
                    "No module named 'thermoengine'"
                )
            ),
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert raised.value.category is not FailureCategory.ENGINE_BUG
    assert "thermoengine" in str(raised.value).lower()


def test_unknown_backend_name_aborts_via_resolve_backend() -> None:
    """Real resolve_backend absence still aborts the study.

    Invert: if only FakeExecutor-injected types abort and a missing
    runner-strict backend becomes EngineBugAbort, this fails. Uses the
    live RunExecutor so session.start → resolve_backend is the producer.
    The raised type is the session unavailable class (RunnerError) with
    a stamped reason_code — not the word 'unavailable' in the name.
    """
    profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "not_a_real_engine"},
        "fidelities": {"high": {"backend_name": "not_a_real_engine", "hours": 1}},
    }
    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=profile,
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert raised.value.category is not FailureCategory.ENGINE_BUG
    assert "not_a_real_engine" in str(raised.value)
    cause = raised.value.__cause__
    assert cause is not None
    assert getattr(cause, "reason_code", None) == BackendUnavailableError.reason_code


def test_never_installed_thermoengine_aborts_optimizer_via_resolve_backend(
    monkeypatch,
) -> None:
    """Never-installed ThermoEngine: initialize ImportError → study abort.

    Invert: if _try_backend lets ImportError leak and evaluate treats it
    as EngineBugAbort without the typed-absence path, this fails. Forces
    the live RunExecutor + resolve_backend, not a FakeExecutor.
    """
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    def fail_init(self, config):
        del config
        raise ImportError("No module named 'thermoengine'")

    monkeypatch.setattr(ThermoEngineBackend, "initialize", fail_init)
    profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "thermoengine"},
        "fidelities": {"high": {"backend_name": "thermoengine", "hours": 1}},
    }
    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=profile,
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert raised.value.category is not FailureCategory.ENGINE_BUG
    assert "ThermoEngine unavailable" in str(raised.value)


def test_runnererror_cause_backend_unavailable_still_aborts() -> None:
    """Absence wrapped as RunnerError is keyed by cause type, not text.

    Invert: restore the prose sniffer and this still passes; drop the
    __cause__ walk and this becomes EngineBugAbort. The message is
    deliberately free of the word 'unavailable'.
    """
    try:
        raise BackendUnavailableError("missing binary")
    except BackendUnavailableError as missing:
        wrapped = RunnerError("run failed: engine handle gone")
        wrapped.__cause__ = missing

    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=FakeExecutor(exc=wrapped),
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert raised.value.category is not FailureCategory.ENGINE_BUG


def test_thermoengine_ood_exception_is_not_unavailable_or_bug() -> None:
    """Raise-path pin: typed OOD from execute() must not abort the study.

    Invert: leave ThermoEngineOutOfDomainError in the catch-all
    EngineBugAbort and this raises. This does not exercise the
    production RunExecutor failed envelope; see
    test_evaluate_production_run_executor_ood_envelope_is_not_bug.
    """
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            exc=ThermoEngineOutOfDomainError(
                ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET,
                requested=-9.0,
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.failure_category is not FailureCategory.BACKEND_UNAVAILABLE
    assert result.failure_category is not FailureCategory.ENGINE_BUG


def test_engine_worker_timeout_exception_is_not_unavailable() -> None:
    """Raise-path pin: execute() raising EngineWorkerTimeout is unfinished.

    Invert: drop the EngineWorkerTimeout membership of
    ThermoEngineTimeoutCause and the catch-all still raises
    EngineBugAbort / BackendUnavailableAbort. FakeExecutor.exc re-raises;
    production execute_session does not. The production envelope is
    test_evaluate_production_run_executor_timeout_envelope_is_not_bug.
    """
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            exc=EngineWorkerTimeout("ThermoEngine equilibrium", 3.0, phase="job")
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.TIMEOUT
    assert result.failure_category is not FailureCategory.BACKEND_UNAVAILABLE
    assert result.failure_category is not FailureCategory.ENGINE_BUG
    assert result.objectives is None
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "not_converged"


class _ProductionEnvelopeExecutor(RunExecutor):
    """Real execute_session envelope, skipping session.start.

    Production mid-run exceptions are raised from drive_session and
    enveloped here. FakeExecutor(exc=...) never reaches this path.
    """

    def execute(self, config: object, **_kwargs: object) -> object:
        del config
        return self.execute_session(
            type("BareSession", (), {"simulator": SimpleNamespace()})(),
            hours=1,
        )


def test_evaluate_production_run_executor_timeout_envelope_is_not_bug(
    monkeypatch,
) -> None:
    """Red-by-revert: production failed envelope must not EngineBugAbort a timeout.

    Invert: restore `if status == "failed": raise EngineBugAbort` without
    reading failure_exception and this raises. FakeExecutor(exc=timeout)
    would still pass because it never hits execute_session.
    """
    timeout = EngineWorkerTimeout("ThermoEngine equilibrium", 3.0, phase="job")

    def fail_drive_session(*_args, **_kwargs):
        raise timeout

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=_ProductionEnvelopeExecutor(),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.TIMEOUT
    assert result.failure_category is not FailureCategory.BACKEND_UNAVAILABLE
    assert result.failure_category is not FailureCategory.ENGINE_BUG
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "not_converged"


def test_evaluate_production_run_executor_typed_timeout_envelope_is_not_bug(
    monkeypatch,
) -> None:
    """Same envelope with the retyped ThermoEngineTimeoutError mid-run wall."""
    from engines.alphamelts.thermoengine import (
        ThermoEngineTimeoutCause,
        ThermoEngineTimeoutError,
    )

    typed = ThermoEngineTimeoutError(
        ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT,
        timeout_s=3.0,
    )

    def fail_drive_session(*_args, **_kwargs):
        raise typed

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=_ProductionEnvelopeExecutor(),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.TIMEOUT
    assert result.failure_category is not FailureCategory.ENGINE_BUG
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "not_converged"


def test_evaluate_production_run_executor_ood_envelope_is_not_bug(
    monkeypatch,
) -> None:
    """Red-by-revert: production failed envelope must not EngineBugAbort OOD.

    Invert: drop failure_exception recovery and this raises EngineBugAbort.
    FakeExecutor(exc=ThermoEngineOutOfDomainError) would still pass.
    """
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    ood = ThermoEngineOutOfDomainError(
        ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET,
        requested=-9.0,
    )

    def fail_drive_session(*_args, **_kwargs):
        raise ood

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=_ProductionEnvelopeExecutor(),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.failure_category is not FailureCategory.BACKEND_UNAVAILABLE
    assert result.failure_category is not FailureCategory.ENGINE_BUG


def test_evaluate_production_run_executor_importerror_envelope_still_aborts(
    monkeypatch,
) -> None:
    """Genuine never-installed ImportError through the envelope still aborts."""

    def fail_drive_session(*_args, **_kwargs):
        raise ImportError("No module named 'thermoengine'")

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )
    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=_ProductionEnvelopeExecutor(),
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert raised.value.category is not FailureCategory.ENGINE_BUG
    assert raised.value.category is not FailureCategory.TIMEOUT


def test_evaluate_production_run_executor_generic_failure_is_still_bug(
    monkeypatch,
) -> None:
    """The envelope recovery is typed. A generic crash stays EngineBugAbort."""

    def fail_drive_session(*_args, **_kwargs):
        raise RuntimeError("oxide ledger exploded")

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )
    with pytest.raises(EngineBugAbort, match="oxide ledger exploded"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=_ProductionEnvelopeExecutor(),
        )


def test_non_authoritative_backend_status_green_path_requires_authoritative_ok() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(_available_real_backend_execution()),
    )

    assert result.feasible
    assert result.failure_category is None
    assert result.eval_spec is not None
    assert result.eval_spec.backend_name == "alphamelts"
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "ok"


def test_empty_crash_point_placeholder_does_not_mark_backend_out_of_domain() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _available_real_backend_execution(
                backend_diagnostics={"backend_status": "ok", "crash_point": {}},
            )
        ),
    )

    assert result.feasible
    assert result.failure_category is None
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "ok"
    assert "melts_domain_out_of_domain" not in result.notes


def test_clamped_kernel_success_is_out_of_domain_at_requested_point() -> None:
    clamped = _clamped_kernel_equilibrium()
    clean_snapshot = _snapshot(MASS_BALANCE_ABORT_PCT)

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _execution(
                backend_status=clamped.status,
                backend_authoritative=True,
                backend_diagnostics=clamped.diagnostics,
                snapshots=(clean_snapshot,),
                trace=_trace(snapshots=(clean_snapshot,)),
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.objectives is None
    assert result.failing_gates == ("backend_domain",)
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "out_of_domain"
    assert (
        "melts_domain_out_of_domain: backend_status=out_of_domain"
        in result.notes
    )



def test_out_of_domain_result_preserves_backend_status_reason() -> None:
    clean_snapshot = _snapshot(MASS_BALANCE_ABORT_PCT)

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _execution(
                backend_status="out_of_domain",
                backend_diagnostics={
                    "backend_status": "out_of_domain",
                    "backend_status_reason": "forbidden_species",
                },
                snapshots=(clean_snapshot,),
                trace=_trace(snapshots=(clean_snapshot,)),
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "out_of_domain"
    assert result.run_reference.backend_status_reason == "forbidden_species"
    assert result.run_reference.trace["backend_status_reason"] == "forbidden_species"
    assert result.feasibility_margins["backend_domain"].detail.endswith(
        ": forbidden_species"
    )
    assert any(
        note.endswith("backend_status_reason=forbidden_species")
        for note in result.notes
    )


def test_real_backend_out_of_domain_status_is_infeasible_result() -> None:
    clean_snapshot = _snapshot(MASS_BALANCE_ABORT_PCT)

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _execution(
                backend_status="out_of_domain",
                snapshots=(clean_snapshot,),
                trace=_trace(snapshots=(clean_snapshot,)),
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.objectives is None
    assert result.failing_gates == ("backend_domain",)
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "out_of_domain"
    margin = result.feasibility_margins["backend_domain"]
    assert margin.observed == pytest.approx(0.0)
    assert math.isfinite(margin.margin)
    assert "melts_domain_out_of_domain: backend_status=out_of_domain" in result.notes
    assert "rump_terminal: not_earned reason=missing_crash_point" in result.notes


def test_out_of_domain_terminal_rump_target_mass_balance_category_aborts() -> None:
    snapshot = _snapshot(
        mass_balance_error_pct=0.0,
        mass_in_kg=0.0,
        mass_out_kg=1.0,
        mass_balance_error_category=ZERO_INPUT_BASIS_BREACH,
    )
    profile = _composition_eval_profile(
        "terminal_rump_earned",
        target_id="pc-ceramic-test",
        oxides={"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
    )

    with pytest.raises(EvaluationAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=profile,
            executor=FakeExecutor(
                _execution(
                    backend_status="out_of_domain",
                    snapshots=(snapshot,),
                    trace=_trace(snapshots=(snapshot,)),
                )
            ),
        )

    assert raised.value.category is FailureCategory.ZERO_INPUT_BASIS_BREACH
    assert ZERO_INPUT_BASIS_BREACH in str(raised.value)


def test_out_of_domain_plain_result_mass_balance_pct_aborts_as_engine_bug() -> None:
    snapshot = _snapshot(-(MASS_BALANCE_ABORT_PCT * 1.1))

    with pytest.raises(EngineBugAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=FakeExecutor(
                _execution(
                    backend_status="out_of_domain",
                    snapshots=(snapshot,),
                    trace=_trace(snapshots=(snapshot,)),
                )
            ),
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG
    assert "mass balance breach" in str(raised.value)


def test_real_backend_out_of_domain_subsolidus_rump_terminal_is_scored_success() -> None:
    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }

    execution = _execution(
        backend_status="out_of_domain",
        backend_diagnostics=_crash_diagnostics(temperature_C=1100.0),
        freeze_curve=_kernel_curve(),
    )
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=real_profile,
        executor=FakeExecutor(execution),
    )

    requests = execution.simulator.kernel_curve_requests
    assert requests, "rump earning must request a kernel curve"
    earned_request = requests[-1]
    assert earned_request["temperature_C"] == pytest.approx(1100.0)
    assert earned_request["pressure_bar"] == pytest.approx(1.0e-6)
    assert earned_request["fO2_log"] == pytest.approx(-9.0)
    overrides = earned_request["composition_mol_by_account"]
    assert overrides, "crash composition must be passed as account overrides"
    assert any("SiO2" in mols for mols in overrides.values())

    assert result.feasible
    assert result.failure_category is None
    assert result.objectives is not None
    assert "rump_terminal" in result.feasibility_margins
    assert any("earned_by=kernel_liquidus" in note for note in result.notes)
    assert result.run_reference is not None
    assert result.run_reference.product_summary["product_bins"][
        "refractory_ceramic_rump"
    ]["kg"] == pytest.approx(2.0)
    trace = result.run_reference.trace
    assert trace["rump_terminal"]["status"] == "earned"
    assert trace["rump_terminal"]["curve_source"] == (
        "liquidus_solidus:kernel:composition_derived"
    )
    assert trace["rump_terminal"]["composition_derived"] is True
    assert trace["rump_terminal"]["proof_inputs"]["T_crash_C"] == pytest.approx(
        1100.0
    )
    assert "composition_digest" in trace["rump_terminal"]["proof_inputs"]
    assert trace["out_of_domain_crash_point"]["temperature_C"] == pytest.approx(1100.0)
    assert trace["terminal_rump_by_species_kg"] == {"CaO": 2.0}


def test_out_of_domain_earned_rump_with_wall_deposit_is_excluded_by_coating_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.runner as runner_module

    monkeypatch.setattr(
        runner_module,
        "_wall_liner_resinter_config",
        lambda: {
            "liner_material": "test_liner",
            "resinter_threshold_kg": 100.0,
            "resinter_threshold_basis": "test_finite_capacity",
            "fast_fouling_campaign_threshold": 10,
        },
    )

    class NoTerminalSlagLedger:
        def mol_by_account(self, account: str | None = None):
            balances = {"process.cleaned_melt": {"CaO": 1.0}}
            if account is None:
                return {key: dict(value) for key, value in balances.items()}
            return dict(balances.get(account, {}))

    trace = _trace()
    delattr(trace, "terminal_rump_by_species_kg")
    trace.condensed_by_stage_species_delta = ({(3, "SiO"): 20.0},)
    trace.wall_deposit_by_segment_species_kg = {("hot_wall", "SiO2"): 0.75}
    trace.wall_zone_by_segment = {"hot_wall": "Hot"}
    profile = _composition_eval_profile(
        "terminal_rump_earned",
        target_id="pc-terminal-rump-earned",
        oxides={"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
    )
    target = profile["objectives"][0]["target"]
    target["species_vector"] = {"Ca": "retain", "Si": "extract"}
    target["extraction"] = {
        "basis": "input_element_mol",
        "captured_pool": "captured_stage_3_silica",
        "completeness_min": {"Si": 1.0e-12},
    }
    target["score_weights"] = {"extraction": 0.5, "composition": 0.5}
    profile["run"] = {**profile["run"], "backend_name": "alphamelts"}
    profile["fidelities"] = {"high": {"backend_name": "alphamelts", "hours": 1}}
    execution = _execution(
        trace=trace,
        backend_status="out_of_domain",
        backend_diagnostics=_crash_diagnostics(temperature_C=1100.0),
        freeze_curve=_kernel_curve(),
    )
    execution.simulator.atom_ledger = NoTerminalSlagLedger()
    execution.simulator.train.stages = (_Stage(), _Stage(), _Stage(), _Stage())

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=profile,
        executor=FakeExecutor(execution),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.INFEASIBLE_RECIPE
    assert result.objectives is None
    assert result.failing_gates == ("coating",)
    assert result.run_reference is not None
    assert result.run_reference.product_summary[
        "wall_deposit_kg_by_segment_species"
    ]["hot_wall"]["SiO2"] == pytest.approx(0.75)
    assert result.run_reference.product_summary[
        "wall_deposit_kg_by_zone_species"
    ]["Hot"]["SiO2"] == pytest.approx(0.75)


def test_kernel_liquidus_account_overrides_reach_alphamelts_provider() -> None:
    class RecordingAlphaMELTSBackend(AlphaMELTSBackend):
        def __init__(self) -> None:
            super().__init__()
            self._mode = "subprocess"
            self.finder_calls: list[dict[str, object]] = []

        def get_engine_version(self) -> str:
            return "fake-alphamelts subprocess"

        def find_liquidus_solidus(self, **kwargs: object) -> LiquidusSolidusResult:
            self.finder_calls.append(dict(kwargs))
            return LiquidusSolidusResult(
                liquidus_T_C=1400.0,
                solidus_T_C=1200.0,
                liquid_fraction=1.0,
                status="ok",
            )

    backend = RecordingAlphaMELTSBackend()
    provider = AlphaMELTSProvider(backend=backend)
    registry = ProviderRegistry()
    registry.register(provider, [ChemistryIntent.SILICATE_LIQUIDUS])
    kernel = ChemistryKernel(
        ledger=AtomLedger(
            initial_balances={"process.cleaned_melt": {"SiO2": 99.0}}
        ),
        registry=registry,
        species_formula_registry={},
    )

    overrides = {"process.cleaned_melt": {"SiO2": 1.0, "CaO": 2.0}}
    result = kernel.dispatch(
        ChemistryIntent.SILICATE_LIQUIDUS,
        temperature_C=1100.0,
        pressure_bar=1.0e-6,
        fO2_log=-9.0,
        account_mol_overrides=overrides,
    )

    assert result.status == "ok"
    assert backend.finder_calls
    provider_request = backend.finder_calls[-1]["composition_mol_by_account"]
    assert provider_request == overrides


def test_stalled_engine_slot_in_the_terminal_proof_aborts_instead_of_scoring() -> None:
    from simulator.melt_backend.magemin import MAGEMinSubprocessSlotWaitExceeded

    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }
    execution = _execution(
        backend_status="out_of_domain",
        backend_diagnostics=_crash_diagnostics(temperature_C=1100.0),
        freeze_curve=_kernel_curve(),
    )

    def stalled(*_args, **_kwargs):
        raise MAGEMinSubprocessSlotWaitExceeded("all slots stalled")

    execution.simulator._freeze_gate_curve_from_kernel_liquidus = stalled
    with pytest.raises(BackendUnavailableAbort):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=real_profile,
            executor=FakeExecutor(execution),
        )


@pytest.mark.parametrize(
    "curve_source",
    (
        "liquidus_solidus:kernel",
        "liquidus_solidus:kernel:parametric_dry_silicate_lower_bound",
    ),
)
def test_real_backend_out_of_domain_default_or_parametric_curve_cannot_earn(
    curve_source: str,
) -> None:
    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=real_profile,
        executor=FakeExecutor(
            _execution(
                backend_status="out_of_domain",
                backend_diagnostics=_crash_diagnostics(temperature_C=1100.0),
                freeze_curve=_kernel_curve(
                    source=curve_source,
                    composition_derived=False,
                ),
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.objectives is None
    assert any(
        "rump_terminal_unproven: kernel curve not composition-derived" in note
        for note in result.notes
    )
    assert result.run_reference is not None
    trace = result.run_reference.trace
    assert trace["rump_terminal"]["status"] == "not_earned"
    assert trace["rump_terminal"]["reason"] == "rump_terminal_unproven"
    assert trace["rump_terminal"]["curve_source"] == curve_source
    assert trace["rump_terminal"]["composition_derived"] is False
    assert trace["rump_terminal"]["proof_inputs"]["T_crash_C"] == pytest.approx(
        1100.0
    )


def test_real_backend_out_of_domain_same_temperature_keys_on_curve_provenance() -> None:
    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }

    parametric = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=real_profile,
        executor=FakeExecutor(
            _execution(
                backend_status="out_of_domain",
                backend_diagnostics=_crash_diagnostics(temperature_C=1100.0),
                freeze_curve=_kernel_curve(
                    source=(
                        "liquidus_solidus:kernel:"
                        "parametric_dry_silicate_lower_bound"
                    ),
                    composition_derived=False,
                ),
            )
        ),
    )
    derived = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=real_profile,
        executor=FakeExecutor(
            _execution(
                backend_status="out_of_domain",
                backend_diagnostics=_crash_diagnostics(temperature_C=1100.0),
                freeze_curve=_kernel_curve(),
            )
        ),
    )

    assert not parametric.feasible
    assert parametric.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert derived.feasible
    assert derived.failure_category is None


def test_real_backend_out_of_domain_above_solidus_disagrees_and_skips() -> None:
    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=real_profile,
        executor=FakeExecutor(
            _execution(
                backend_status="out_of_domain",
                backend_diagnostics=_crash_diagnostics(temperature_C=1300.0),
                freeze_curve=_kernel_curve(),
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.objectives is None
    assert any("kernel_liquidus_disagree" in note for note in result.notes)
    assert result.run_reference is not None
    assert result.run_reference.trace["rump_terminal"]["status"] == "not_earned"
    assert result.run_reference.trace["rump_terminal"]["liquid_fraction"] == pytest.approx(
        0.5
    )


def test_out_of_domain_crash_provenance_round_trips_results_store(tmp_path) -> None:
    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=real_profile,
        executor=FakeExecutor(
            _execution(
                backend_status="out_of_domain",
                backend_diagnostics=_crash_diagnostics(temperature_C=1300.0),
                freeze_curve=_kernel_curve(),
            )
        ),
    )
    assert result.eval_spec is not None
    assert result.feasible is False
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    store = ResultStore(
        tmp_path / "results.sqlite",
        current_code_version=result.eval_spec.code_version,
        current_data_digests=result.eval_spec.data_digests,
    )

    store.store(result.eval_spec, result, created_at="2026-06-09T00:00:00Z")

    loaded = store.lookup(result.eval_spec)
    assert loaded is not None
    assert loaded.feasible is False
    assert loaded.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert loaded.run_reference is not None
    assert loaded.run_reference.backend_status == "out_of_domain"


def test_real_backend_ok_but_non_authoritative_aborts_as_backend_unavailable() -> None:
    real_profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }

    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=real_profile,
            executor=FakeExecutor(
                _execution(
                    backend_status="ok",
                    backend_authoritative=False,
                )
            ),
        )

    assert raised.value.category is FailureCategory.BACKEND_UNAVAILABLE
    assert "backend_authoritative is not True" in str(raised.value)


def test_unknown_feedstock_is_input_error_not_backend_unavailable() -> None:
    with pytest.raises(EvaluationInputError, match="unknown feedstock_id"):
        evaluate(
            _valid_patch(),
            "not_a_feedstock",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(_execution()),
        )


def test_physics_refused_is_infeasible_trial_with_note() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(
            _execution(
                status="refused",
                snapshots=(),
                error_message="Knudsen refusal",
                reason="free molecular",
            )
        ),
    )

    assert not result.feasible
    assert result.failure_category is FailureCategory.PHYSICS_REFUSED
    assert result.objectives is None
    assert "free molecular" in result.notes


def test_physics_refusal_with_populated_mass_balance_breach_aborts() -> None:
    snapshot = _snapshot(mass_balance_error_pct=5.1e-12)

    with pytest.raises(EngineBugAbort, match="mass balance breach"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(
                _execution(
                    status="refused",
                    snapshots=(snapshot,),
                    reason="free molecular",
                )
            ),
        )


def _typed_refusal_execution(reason: str) -> SimpleNamespace:
    return _execution(
        status="refused",
        error_message=reason,
        reason=reason,
        backend_status="ok",
        backend_authoritative=True,
        refusal_diagnostic={
            "status": "refused",
            "diagnostic": {"reason_refused": reason},
        },
    )


def _typed_refusal_cases() -> tuple[tuple[str, str, Exception | None, object | None], ...]:
    campaign_pressure = CampaignPressureSetpointRefusal(
        {"status": "refused", "detail": "empty pN2 operating band"}
    )
    return (
        (
            "mre_raw_margin",
            MRE_RAW_MARGIN_REFUSAL,
            None,
            _typed_refusal_execution(MRE_RAW_MARGIN_REFUSAL),
        ),
        (
            "mre_multi_oxide_partition",
            MRE_MULTI_OXIDE_PARTITION_REFUSAL,
            None,
            _typed_refusal_execution(MRE_MULTI_OXIDE_PARTITION_REFUSAL),
        ),
        (
            "c6_static_window",
            C6_WINDOW_REFUSAL,
            None,
            _typed_refusal_execution(C6_WINDOW_REFUSAL),
        ),
        (
            "campaign_pressure",
            campaign_pressure.reason,
            campaign_pressure,
            None,
        ),
        (
            "knudsen",
            KnudsenRegimeRefusal.reason,
            KnudsenRegimeRefusal(
                {"status": "refused", "reason_refused": KnudsenRegimeRefusal.reason}
            ),
            None,
        ),
        (
            "vapor_pressure_range",
            "metal_vapor_pressure_out_of_source_certified_range",
            VaporPressureRangeError(
                "metal_vapor_pressure_out_of_source_certified_range: species=Mg"
            ),
            None,
        ),
        (
            "liquidus_authority",
            "liquidus_authority_refused",
            CertifiedPointRefusedError(
                "certified-point refused for ungrounded effect CI.liquidus"
            ),
            None,
        ),
        (
            "transport_regime",
            "invalid_transport_regime_input",
            TransportRegimeRefusal("invalid_transport_regime_input", "bad Kn"),
            None,
        ),
    )


@pytest.mark.parametrize(
    ("family", "expected_reason", "exc", "execution"),
    _typed_refusal_cases(),
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_typed_physics_refusals_are_infeasible_trials_with_reason(
    family: str,
    expected_reason: str,
    exc: Exception | None,
    execution: object | None,
) -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(execution=execution, exc=exc),
    )

    assert family
    assert not result.feasible
    assert result.failure_category is FailureCategory.PHYSICS_REFUSED
    assert result.run_reference is not None
    assert result.run_reference.status == "refused"
    assert result.run_reference.reason == expected_reason
    assert expected_reason in result.notes
    assert result.failing_gates == ("physics_refusal",)
    assert result.feasibility_margins["physics_refusal"].detail == expected_reason


def test_untyped_executor_exception_still_aborts_as_engine_bug() -> None:
    with pytest.raises(EngineBugAbort, match="oxide ledger exploded") as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(exc=RuntimeError("oxide ledger exploded")),
        )

    assert raised.value.category is FailureCategory.ENGINE_BUG


def test_evalspec_cache_key_and_scored_result_are_deterministic() -> None:
    first = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(_execution()),
    )
    second = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(_execution()),
    )

    assert first.cache_key == second.cache_key
    assert first.eval_spec == second.eval_spec
    assert first.objectives == second.objectives
    assert first.feasible == second.feasible


def test_strict_vaporock_unavailable_eval_fails_closed_with_vaporock_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = {
        "profile_id": "strict-vapor-runtime-profile",
        "profile_schema_version": "profile-schema-v1",
        "feedstock": "lunar_mare_low_ti",
        "objectives": PROFILE["objectives"],
        "constraints": {"gates": ["delivered_stream_purity"]},
        "seed_recipes": [{"id": "seed", "source_campaign": "C0", "patch": {}}],
        "run": {
            "campaign": "C0",
            "hours": 1,
            "mass_kg": 1000.0,
            "backend_name": "internal-analytical",
            "allow_fallback_vapor": False,
            "force_builtin_vapor_pressure": False,
        },
        "fidelities": {"fast": {"backend_name": "internal-analytical", "hours": 1}},
    }
    failed = _execution(
        status="failed",
        error_message="VapoRock provider unavailable",
        backend_status="unavailable",
    )
    failed.reason_code = BackendUnavailableError.reason_code
    executor = FakeExecutor(failed)

    monkeypatch.setattr(evaluate_module, "_vaporock_available", lambda: False)
    with pytest.raises(BackendUnavailableAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=profile,
            executor=executor,
        )

    kernel_config = executor.config.setpoints.get("chemistry_kernel", {})
    assert kernel_config.get("allow_fallback_vapor", False) is False
    assert executor.config.force_builtin_vapor_pressure is None
    assert raised.value.eval_spec is not None
    assert raised.value.eval_spec.vapor_pressure_provider_id == (
        DEFAULT_VAPOR_PRESSURE_PROVIDER_ID
    )
    assert raised.value.eval_spec.allow_fallback_vapor is False


def test_composition_target_evalspec_carries_target_digest() -> None:
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_composition_eval_profile(
            "residual_rump_at_stop",
            target_id="pc-glass-test",
            oxides={"Fe2O3": {"tier": "clear_container"}},
        ),
        executor=FakeExecutor(_execution()),
    )

    assert result.eval_spec is not None
    assert result.eval_spec.target_spec_id == "pc-glass-test"
    assert result.eval_spec.target_spec_digest
    assert result.eval_spec.target_maturity["campaign"] == "C2B"
    row = result.eval_spec.target_provenance["composition_window"]["oxides"]["Fe2O3"]
    assert row["tier"] == "clear_container"
    assert row["needs_experiment"] is True


def test_require_coating_gate_toggle_changes_target_digest_and_cache_key() -> None:
    default_profile = _composition_eval_profile(
        "residual_rump_at_stop",
        target_id="glass-clear-post-fe-v1",
    )
    opt_out_profile = _composition_eval_profile(
        "residual_rump_at_stop",
        target_id="glass-clear-post-fe-v1",
    )
    opt_out_profile["objectives"][0]["target"]["require_coating_gate"] = False

    default_result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=default_profile,
        executor=FakeExecutor(_execution()),
    )
    opt_out_result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=opt_out_profile,
        executor=FakeExecutor(_execution()),
    )

    assert default_result.eval_spec is not None
    assert opt_out_result.eval_spec is not None
    assert default_result.eval_spec.target_spec_digest != opt_out_result.eval_spec.target_spec_digest
    assert default_result.cache_key != opt_out_result.cache_key


def test_cached_real_profile_builds_honest_evalspec_and_cache_config(
    tmp_path,
) -> None:
    cache_config = {
        "db_path": str(tmp_path / "pt1-cache.db"),
        "miss_policy": "fail-loud",
        "authorized_backend_name": "alphamelts",
    }
    profile = {
        **PROFILE,
        "fidelities": {
            "high": {
                "backend_name": "cached-real",
                "hours": 1,
                "reduced_real_cache": cache_config,
            }
        },
    }
    executor = FakeExecutor(_execution(backend_status="ok", backend_authoritative=True))

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=profile,
        executor=executor,
    )

    assert result.eval_spec is not None
    assert result.eval_spec.backend_name == "cached-real"
    assert executor.config.backend_name == "cached-real"
    assert executor.config.reduced_real_cache == cache_config


def test_empty_cached_real_store_miss_still_aborts(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=False,
    )
    cache_config = {
        "db_path": str(tmp_path / "empty-pt0-cache.sqlite"),
        "miss_policy": "fail-loud",
        "authorized_backend_name": "alphamelts",
    }
    profile = copy.deepcopy(PROFILE)
    profile["fidelities"] = {
        "high": {
            "backend_name": "cached-real",
            "hours": 1,
            "reduced_real_cache": cache_config,
        }
    }

    with pytest.raises(EvaluationAbort) as raised:
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=profile,
        )

    assert "PT-0 cached replay miss" in str(raised.value)


def test_stub_fidelity_drops_inherited_cached_real_cache_config(tmp_path) -> None:
    cache_config = {
        "db_path": str(tmp_path / "pt1-cache.db"),
        "miss_policy": "fail-loud",
        "authorized_backend_name": "alphamelts",
    }
    profile = {
        **PROFILE,
        "run": {
            **PROFILE["run"],
            "backend_name": "cached-real",
            "reduced_real_cache": cache_config,
        },
        "fidelities": {"fast": {"backend_name": "internal-analytical", "hours": 1}},
    }
    executor = FakeExecutor(_execution(backend_status="ok"))

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=executor,
    )

    assert result.eval_spec is not None
    assert result.eval_spec.backend_name == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    assert executor.config.backend_name == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    assert executor.config.reduced_real_cache is None


def test_cached_real_fidelity_inherits_run_level_cache_config(tmp_path) -> None:
    cache_config = {
        "db_path": str(tmp_path / "pt1-cache.db"),
        "miss_policy": "fail-loud",
        "authorized_backend_name": "alphamelts",
    }
    profile = {
        **PROFILE,
        "run": {
            **PROFILE["run"],
            "backend_name": "cached-real",
            "reduced_real_cache": cache_config,
        },
        "fidelities": {"high": {"backend_name": "cached-real", "hours": 1}},
    }
    executor = FakeExecutor(_execution(backend_status="ok", backend_authoritative=True))

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=profile,
        executor=executor,
    )

    assert result.eval_spec is not None
    assert result.eval_spec.backend_name == "cached-real"
    assert executor.config.backend_name == "cached-real"
    assert executor.config.reduced_real_cache == cache_config


def test_cache_trace_payload_binds_adapter_engine_stamp() -> None:
    execution = SimpleNamespace(
        simulator=SimpleNamespace(
            _last_backend_diagnostics={
                "backend_name": "alphamelts",
                "engine_version": "petthermotools 1.2.3",
            }
        ),
        session=SimpleNamespace(_config=SimpleNamespace(backend_name="alphamelts")),
    )

    payload = evaluate_module._cache_trace_payload(execution, None)

    assert payload["backend_name"] == "alphamelts"
    assert payload["engine_version"] == "petthermotools 1.2.3"
    assert payload["diagnostics"]["backend_name"] == "alphamelts"
    assert payload["diagnostics"]["engine_version"] == "petthermotools 1.2.3"


def test_cache_trace_payload_does_not_bind_a_foreign_engine_version() -> None:
    execution = SimpleNamespace(
        simulator=SimpleNamespace(
            _last_backend_diagnostics={
                "backend_name": "magemin",
                "engine_version": "MAGEMin 1.7.0",
            }
        ),
        session=SimpleNamespace(_config=SimpleNamespace(backend_name="alphamelts")),
    )

    payload = evaluate_module._cache_trace_payload(execution, None)

    assert payload["backend_name"] == "alphamelts"
    assert "engine_version" not in payload
    assert payload["diagnostics"]["backend_name"] == "magemin"
    assert payload["diagnostics"]["engine_version"] == "MAGEMin 1.7.0"


def test_cache_trace_payload_keeps_a_sentinel_adapter_version_unbound() -> None:
    execution = SimpleNamespace(
        simulator=SimpleNamespace(
            _last_backend_diagnostics={
                "backend_name": "alphamelts",
                "engine_version": "unavailable",
            },
            backend=SimpleNamespace(
                backend_name="alphamelts",
                get_engine_version=lambda: "petthermotools 9.9.9",
            ),
        ),
        session=SimpleNamespace(_config=SimpleNamespace(backend_name="alphamelts")),
    )

    payload = evaluate_module._cache_trace_payload(execution, None)

    assert "engine_version" not in payload
    assert "diagnostics" not in payload


def test_cache_trace_payload_falls_back_to_live_backend_when_unstamped() -> None:
    execution = SimpleNamespace(
        simulator=SimpleNamespace(
            _last_backend_diagnostics={"backend_status": "ok"},
            backend=SimpleNamespace(
                backend_name="unknown",
                name="magemin",
                get_engine_version=lambda: "MAGEMin 1.7.0",
            ),
        ),
        session=SimpleNamespace(_config=SimpleNamespace(backend_name="magemin")),
    )

    payload = evaluate_module._cache_trace_payload(execution, None)

    assert payload["backend_name"] == "magemin"
    assert payload["engine_version"] == "MAGEMin 1.7.0"
    assert payload["diagnostics"]["backend_name"] == "magemin"


def test_run_reference_derives_real_engine_canonical_class() -> None:
    reference = evaluate_module.RunReference(
        status="ok",
        trace={"backend_status": "ok", "backend_authoritative": True},
        backend_name="alphamelts",
    )

    assert reference.backend_status == "ok"
    assert reference.evidence_class == "melts"
    assert reference.runtime_status == "ok"
    assert reference.backend_real_active is True
    assert reference.certification_allowed is True


def test_run_reference_folds_legacy_alias_to_canonical_analytical_token() -> None:
    """Acceptance boundaries fold legacy ``stub`` to ``internal-analytical``."""
    aliased = evaluate_module.RunReference(
        status="ok",
        trace={"backend_status": "unavailable"},
        backend_name="internal-analytical",
    )
    legacy = evaluate_module.RunReference(
        status="ok",
        trace={"backend_status": "unavailable"},
        backend_name="stub",
    )

    assert aliased.backend_name == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    assert legacy.backend_name == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    assert aliased.evidence_class == legacy.evidence_class
    assert aliased.certification_allowed == legacy.certification_allowed


def test_run_reference_migrates_legacy_no_compared_results_status() -> None:
    reference = evaluate_module.RunReference(
        status="ok",
        trace={"backend_status": "no_compared_results"},
    )

    assert reference.backend_status == "no_compared_results"
    assert reference.runtime_status == "not_run"
    assert reference.degradation_reason == "not_run"
    assert reference.degraded_from == ("not_run",)


def test_run_reference_refuses_spoofed_stub_certification() -> None:
    with pytest.raises(FidelityVocabularyTranslationError):
        evaluate_module.RunReference(
            status="ok",
            backend_name="stub",
            backend_status="ok",
            backend_authoritative=True,
            certification_allowed=True,
        )


def test_run_reference_refuses_conflicting_runtime_status() -> None:
    with pytest.raises(FidelityVocabularyTranslationError):
        evaluate_module.RunReference(
            status="ok",
            backend_name="alphamelts",
            backend_status="ok",
            runtime_status="not_run",
        )


def test_run_reference_unknown_backend_status_fails_closed() -> None:
    with pytest.raises(UnknownFidelityVocabularyTokenError):
        evaluate_module.RunReference(
            status="failed",
            trace={"backend_status": "opaque-status"},
        )
def test_empty_production_named_crash_point_does_not_prune_the_recipe() -> None:
    """The production field name, through the real evaluator path.

    The sibling test above covers the "crash_point" ALIAS. This one covers
    "out_of_domain_crash_point", which is the name every producer actually
    writes (diagnostic_helpers/alphamelts_volatility.py,
    melt_backend/alphamelts.py, engines/alphamelts/provider.py) and the name
    the direct predicate keys on first.

    Before the fix this returned feasible=False with
    failure_category=OUT_OF_DOMAIN while backend_status stayed "ok" -- a
    permanent prune of the candidate, justified by a mapping containing
    nothing. An empty placeholder is not evidence of a domain excursion.
    """
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _available_real_backend_execution(
                backend_diagnostics={
                    "backend_status": "ok",
                    "out_of_domain_crash_point": {},
                },
            )
        ),
    )

    assert result.feasible
    assert result.failure_category is None
    assert result.run_reference is not None
    assert result.run_reference.backend_status == "ok"
    assert "melts_domain_out_of_domain" not in result.notes


def test_populated_crash_point_still_marks_the_recipe_out_of_domain() -> None:
    """The other direction, so the fix cannot pass by disabling the signal.

    Without this, a change that made the predicate always return None would
    satisfy the test above and silently stop reporting REAL domain excursions.
    A guard that only checks the permissive direction is half a guard.
    """
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _available_real_backend_execution(
                backend_diagnostics={
                    "backend_status": "ok",
                    "out_of_domain_crash_point": {
                        "temperature_C": 1400.0,
                        "pressure_bar": 0.01,
                        "fO2_log": -9.0,
                        "composition_mol": {"SiO2": 1.0},
                    },
                },
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is not None


def test_promoted_out_of_domain_reaches_the_trace_not_only_the_reference() -> None:
    """The stored trace must not contradict the reference it ships inside.

    A PROMOTED verdict is reached by the evaluator's gate, not stated outright
    by the engine, so a walker re-reading the run execution still sees the
    engine's own "ok". The reference honours the decision, but its trace was
    built by a separate re-derivation, so the same artifact carried
    out_of_domain on the reference and ok on the trace at once -- and the trace
    is the carrier downstream consumers walk, so the flattering answer was the
    one they got.

    Verified by counterfactual, not by construction: with the decided-status
    preference removed from the trace builder, this asserts ok here.
    """
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _available_real_backend_execution(
                backend_diagnostics={
                    # The engine's OWN answer stays "ok" -- the promotion is the
                    # gate's, which is exactly why the two sinks could disagree.
                    "backend_status": "ok",
                    "out_of_domain_crash_point": {
                        "temperature_C": 1400.0,
                        "pressure_bar": 0.01,
                        "fO2_log": -9.0,
                        "composition_mol": {"SiO2": 1.0},
                    },
                },
            )
        ),
    )

    reference = result.run_reference
    assert reference is not None
    assert reference.backend_status == "out_of_domain"
    assert dict(reference.trace)["backend_status"] == "out_of_domain"


def test_empty_placeholder_does_not_mask_a_populated_alias() -> None:
    """The one deliberate behaviour change in the P1-a fix, pinned where it shows.

    The old extractor fell back from the canonical key to the alias only when
    the canonical key was literally ABSENT. So a carrier holding an empty
    canonical key beside a populated alias returned the EMPTY one -- a
    placeholder masking a real excursion recorded one key over. Skipping
    empties at each key fixes that.

    ★ THIS IS A UNIT ASSERTION ON PURPOSE, and the reason is worth stating.
    A first draft tested it through evaluate() and asserted feasible is False.
    That test PASSED BOTH BEFORE AND AFTER the fix, because both versions
    prune -- the old one on the empty placeholder, the new one on the real
    alias evidence. Same verdict, different reason, so the integration path
    cannot see the change at all. A test that cannot fail against the defect
    it names is decorative, so it asserts on the extractor, which is where the
    two versions actually differ:

        old -> {}                                  (the empty canonical key)
        new -> {"temperature_C": ..., ...}         (the populated alias)
    """
    populated = {"temperature_C": 1400.0, "pressure_bar": 0.01}
    masked_carrier = {
        "out_of_domain_crash_point": {},
        "crash_point": populated,
    }

    extracted = _crash_point_from_diagnostics(masked_carrier)

    assert extracted is not None
    assert extracted.get("temperature_C") == 1400.0
    assert extracted != {}


# --- b-264: the status owner is authoritative, not advisory -------------------

_B264_CRASH = {
    "temperature_C": 1400.0,
    "pressure_bar": 0.01,
    "fO2_log": -9.0,
    "composition_mol": {"SiO2": 1.0},
}


def test_unavailable_is_not_overruled_by_a_retained_crash_point() -> None:
    """A missing engine must route to retry, not to a permanent physics verdict.

    Reproduced independently by three reviews before the fix: with a top-level
    status of `unavailable` and diagnostics carrying `out_of_domain` plus a
    POPULATED crash point, evaluate() pruned the candidate as OUT_OF_DOMAIN
    while the stored RunReference still read `unavailable` -- the candidate
    disposition and the artifact disagreeing about the same run.

    It matters because the prune is permanent and silent. `out_of_domain` is a
    verdict about the RECIPE, so the candidate leaves the search space and is
    never revisited once the engine is fixed; `unavailable` is a verdict about
    the TOOLING and deserves a retry. And the crash point driving it can be
    STALE -- core writes `_last_out_of_domain_diagnostics` only on an
    out-of-domain result and never clears it on a later `unavailable` one, so
    the evidence outlives the status that produced it.
    """
    with pytest.raises(BackendUnavailableAbort):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "high",
            profile=_real_backend_profile(),
            executor=FakeExecutor(
                _execution(
                    backend_status="unavailable",
                    backend_authoritative=True,
                    backend_diagnostics={
                        "backend_status": "out_of_domain",
                        "out_of_domain_crash_point": dict(_B264_CRASH),
                    },
                )
            ),
        )


def test_a_real_domain_excursion_is_still_reported() -> None:
    """The other direction, so the gate cannot pass by silencing the signal.

    Without this, gating the crash clause on "did the engine answer" could be
    satisfied by never firing it at all, and real excursions would stop being
    reported. Same carrier as above; only the whole-run status differs.
    """
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _available_real_backend_execution(
                backend_diagnostics={
                    "backend_status": "ok",
                    "out_of_domain_crash_point": dict(_B264_CRASH),
                },
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is not None


def test_out_of_domain_result_does_not_store_itself_as_healthy() -> None:
    """The stored artifact must not contradict the disposition that produced it.

    ★ THIS IS THE REGRESSION THAT MOVED RATHER THAN DIED. An earlier fix stopped
    `unavailable + crash` being pruned as out-of-domain while the artifact said
    `unavailable`. Moving crash synthesis out of the status walker then created
    the mirror image at `ok + crash`: the gate correctly promoted the run to
    OUT_OF_DOMAIN, while `_run_reference` called the raw walker again and
    persisted `ok`.

    That is not cosmetic. The stored status feeds fidelity canonicalisation and
    the operator's backend badge, so a candidate the optimizer had just
    fail-closed on was serialized as healthy and authoritative and rendered
    green. Fail-closed disposition, flattering artifact.

    The gated verdict is now what gets persisted.
    """
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "high",
        profile=_real_backend_profile(),
        executor=FakeExecutor(
            _available_real_backend_execution(
                backend_diagnostics={
                    "backend_status": "ok",
                    "out_of_domain_crash_point": {
                        "temperature_C": 1400.0,
                        "pressure_bar": 0.01,
                        "fO2_log": -9.0,
                        "composition_mol": {"SiO2": 1.0},
                    },
                },
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.OUT_OF_DOMAIN
    assert result.run_reference is not None
    # the artifact agrees with the decision, rather than reporting the engine's
    # unqualified `ok` beside a pruned candidate
    assert result.run_reference.backend_status == "out_of_domain"
    assert result.run_reference.backend_status != "ok"


def test_overdraw_classifier_agrees_at_both_call_sites_regardless_of_formatting():
    """b-281: the same failure must classify the same way at both consumers.

    The predicate is asked of two differently-formatted strings. evaluate.py
    passes ``str(exc)`` -- the raw message. The run-executor path passes
    ``run_execution.error_message``, which ``_safe_exception_text`` builds as
    ``f"{type(exc).__name__}: {message}"``. Any clause testing a CLASS NAME
    therefore answers differently at the two sites, and since the planner wraps
    every apply failure in ProposalRejected, the old leading clause answered
    True unconditionally on the second path.

    The invariant is the point, not the individual verdicts: AGREEMENT ACROSS
    FORMATTING. Asserting only "an account-policy failure is not an overdraw"
    would pass again the moment someone reintroduces a class-name clause that
    happens to miss that one message. Requiring both spellings to agree fails on
    any class-name test, including one nobody has written yet.
    """

    from simulator.chemistry.kernel.planner import ProposalRejected
    from simulator.optimize.evaluate import _is_inventory_overdraw_message
    from simulator.run_executor import _safe_exception_text

    not_overdraw = (
        "account 'oxygen_cistern_liquid_inventory' only accepts species: O2; got 'N2'",
        "could not resolve origin lot for species SiO",
        "projected conservation failed for element Fe",
        "ZeroDivisionError: division by zero",
    )
    for message in not_overdraw:
        exc = ProposalRejected(message)
        raw = _is_inventory_overdraw_message(str(exc))
        prefixed = _is_inventory_overdraw_message(_safe_exception_text(exc))
        assert raw is False, f"{message!r} is not an overdraw"
        assert prefixed is raw, (
            "classification must not depend on whether the caller prepended the "
            f"exception class name; {message!r} split raw={raw} prefixed={prefixed}"
        )

    # The genuine case, which the content clause must still catch under both
    # spellings - deleting the class-name clause must not cost a real overdraw.
    real = ProposalRejected(
        "insufficient available 'Fe' in normal account 'process.cleaned_melt': "
        "balance would be -3.2 kg"
    )
    assert _is_inventory_overdraw_message(str(real)) is True
    assert _is_inventory_overdraw_message(_safe_exception_text(real)) is True


def test_overdraft_error_class_name_clause_is_deliberately_kept():
    """b-281 companion: OverdrafError's name DOES carry the condition.

    This passes both before and after the b-281 fix, and that is deliberate - it
    is not covering that change. It exists so that a later cleanup which reads
    "class-name tests were the bug, remove them" and deletes this clause too goes
    red. The two clauses share a syntactic shape and have opposite correct
    verdicts: ProposalRejected is a broad wrapper that says nothing about
    overdraw, OverdraftError IS the overdraw family.
    """

    from simulator.optimize.evaluate import _is_inventory_overdraw_message

    assert _is_inventory_overdraw_message("OverdraftError: some overdraw detail") is True


def test_direct_proposal_rejected_that_is_not_an_overdraw_aborts_as_engine_bug() -> None:
    """b-285: the direct-exception branch must discriminate, like the returned-run one.

    b-281 fixed the message classifier, which corrected the RETURNED-RUN
    consumer. This branch caught (ProposalRejected, OverdraftError) directly and
    never called the classifier, so it still returned INVALID_RECIPE with
    failing_gates=("inventory_overdraw",) for any failure the planner wrapped.

    The planner wraps arbitrary apply failures, so identical underlying failures
    were receiving OPPOSITE trust treatment based only on which executor boundary
    carried them. That asymmetry is the defect, and it is why fixing a predicate
    is not the same as fixing its consumers.

    The pre-existing direct-exception test supplies only a genuine overdraw, so
    it stayed green throughout and could not have caught this.
    """

    for message in (
        "projected conservation failed for element Fe",
        "account 'oxygen_cistern_liquid_inventory' only accepts species: O2; got 'N2'",
        "could not resolve origin lot for species SiO",
    ):
        with pytest.raises(EngineBugAbort) as excinfo:
            evaluate(
                _valid_patch(),
                "lunar_mare_low_ti",
                "fast",
                profile=PROFILE,
                executor=FakeExecutor(exc=ProposalRejected(message)),
            )
        # Name what aborted. Accepting any raise would pass on an unrelated
        # error and prove nothing about the discrimination.
        assert message in str(excinfo.value)


def test_returned_non_overdraw_proposal_rejection_aborts_as_engine_bug() -> None:
    message = "projected conservation failed for element Fe"
    execution = _execution(
        status="failed",
        error_message=f"ProposalRejected: {message}",
        backend_status="ok",
    )
    execution.failure_exception = ProposalRejected(message)

    with pytest.raises(EngineBugAbort, match=message):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(execution=execution),
        )


def test_direct_genuine_overdraw_is_still_an_invalid_recipe() -> None:
    """b-285 companion: narrowing the branch must not cost the real overdraw.

    Deliberately overlaps test_proposal_rejected_direct_exception_is_invalid_recipe.
    That test is the reason this fix is safe, so the assertion is restated next
    to the change that could break it rather than left three thousand lines away.
    """

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(
            exc=ProposalRejected(
                "insufficient available 'FeO' in normal account "
                "'process.cleaned_melt': balance would be -7.87e-05 kg"
            )
        ),
    )

    assert result.feasible is False
    assert result.failure_category is FailureCategory.INVALID_RECIPE
    assert result.failing_gates == ("inventory_overdraw",)


def test_returned_run_genuine_overdraw_keeps_inventory_overdraw_gate() -> None:
    message = (
        "insufficient available 'FeO' in normal account "
        "'process.cleaned_melt': balance would be -0.125 kg"
    )
    execution = _execution(
        status="failed",
        error_message=f"ProposalRejected: {message}",
        backend_status="ok",
    )
    execution.failure_exception = ProposalRejected(message)

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(execution=execution),
    )

    assert result.failure_category is FailureCategory.INVALID_RECIPE
    assert result.failing_gates == ("inventory_overdraw",)


# --- authority verdict off a JSON carrier (bool-coercion sweep, 2026-08-31) ---

def test_a_trace_saying_not_authoritative_does_not_read_as_authoritative():
    """bool("false") is True, on the flag that decides whether a result is trusted.

    The named field already refuses this: _translate_backend_authoritative
    raises for a non-bool. The trace fallback ran ahead of that check and
    coerced first, so the guard was reading a value already made valid-looking.
    Fail-open, on an authority flag, from stored JSON.
    """
    from simulator.optimize.evaluate import _backend_authoritative_from_carrier as f
    from types import SimpleNamespace

    # BOTH carrier shapes. The function has two branches -- a mapping form and a
    # getattr form four lines apart -- and the first version of this test drove
    # only the mapping. It passed while the object branch still coerced.
    for spelling in ("false", "no", "off", "0", "maybe", "true", 1, 0, []):
        assert f({"backend_authoritative": spelling}) is False, f"mapping {spelling!r}"
        assert f(SimpleNamespace(backend_authoritative=spelling)) is False, f"object {spelling!r}"


def test_absent_authority_stays_None_and_a_real_bool_survives():
    """The three-way distinction, and the middle case is the load-bearing one.

    A schema-invalid verdict must NOT read as missing: returning None for it
    would let it fall through to the next carrier as though the field had never
    been written. Absent is None; present-but-invalid is False.
    """
    from simulator.optimize.evaluate import _backend_authoritative_from_carrier as f
    from types import SimpleNamespace
    assert f({}) is None
    assert f({"backend_authoritative": None}) is None
    assert f({"backend_authoritative": True}) is True
    assert f({"backend_authoritative": False}) is False
    # and the object branch, which is where the first fix did not reach
    assert f(SimpleNamespace()) is None
    assert f(SimpleNamespace(backend_authoritative=None)) is None
    assert f(SimpleNamespace(backend_authoritative=True)) is True
    assert f(SimpleNamespace(backend_authoritative=False)) is False


def test_the_run_execution_authority_reader_also_refuses_a_string():
    """Third site of the same fail-open, in a different function.

    _backend_authoritative(run_execution) is the most-used of the three readers
    (five call sites, including a `is not True` gate) and it carried the same
    bare bool(). The first fix reached neither this one nor the getattr branch
    of its neighbour -- the class was three instances wide and the first pass
    found one.
    """
    from types import SimpleNamespace
    from simulator.optimize.evaluate import _backend_authoritative as f

    for spelling in ("false", "no", "off", "0", "maybe", "true", 1, 0, []):
        assert f(SimpleNamespace(backend_authoritative=spelling)) is False, spelling
    assert f(SimpleNamespace()) is None
    assert f(SimpleNamespace(backend_authoritative=None)) is None
    assert f(SimpleNamespace(backend_authoritative=True)) is True
    assert f(SimpleNamespace(backend_authoritative=False)) is False


def test_plain_c0_evaluation_drives_later_steps_and_keeps_authored_hours() -> None:
    """A C0 pyrolysis start follows the controller through later steps.

    Authored hours stay on EvalSpec when nothing rewrites them. A C0
    temperature-range seed may rewrite the first step's hour count and
    still continues: the bakeout is not the whole evaluation. A non-C0
    campaign stays on its own hour budget.
    """

    plain = copy.deepcopy(PROFILE)
    # A seed is required. This one does not set C0 temp_range_C, so the
    # run is not a thermal window and the authored hour count stays.
    plain["seed_recipes"] = [
        {
            "id": "plain-c0-seed",
            "source_campaign": "C0",
            "patch": {
                # Nominal ramp. Not temp_range_C, so this is not a thermal
                # window and the authored hour count stays.
                "campaigns": {"C0": {"dT_dt_C_per_hr": 50}},
            },
        }
    ]
    plain_executor = FakeExecutor(_execution())
    plain_result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=plain,
        executor=plain_executor,
    )
    assert plain_result.eval_spec is not None
    assert plain_result.eval_spec.campaign == "C0"
    assert plain_result.eval_spec.hours == 1
    assert plain_executor.config.until_campaign_complete is True
    assert plain_executor.config.hours == 1

    thermal_executor = FakeExecutor(_execution())
    thermal_result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=thermal_executor,
    )
    assert thermal_result.eval_spec is not None
    assert thermal_result.eval_spec.campaign == "C0"
    assert thermal_executor.config.until_campaign_complete is True
    assert thermal_executor.config.hours == thermal_result.eval_spec.hours

    c2a_executor = FakeExecutor(_execution())
    c2a_result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=_product_claiming_profile(),
        executor=c2a_executor,
    )
    assert c2a_result.eval_spec is not None
    assert c2a_result.eval_spec.campaign == "C2A_continuous"
    assert c2a_result.eval_spec.hours == 1
    assert c2a_executor.config.until_campaign_complete is False


def _c6_refusal_reasons_the_engine_can_record() -> tuple[str, ...]:
    """Every reason a stored C6 refusal diagnostic can carry.

    Sources are the campaign constants, the C6 thermite dispatch methods,
    and feedstock static windows. A new reason in those sources joins this
    tuple without a hand-written case.
    """

    from engines.builtin.metallothermic_step import BuiltinMetallothermicStepProvider
    import simulator.campaigns as campaigns

    reasons: set[str] = set()
    for name, value in vars(campaigns).items():
        if (
            name.startswith("C6_")
            and name.endswith("_REFUSAL_REASON")
            and isinstance(value, str)
            and value
        ):
            reasons.add(value)
    crossover = BuiltinMetallothermicStepProvider.C6_ABOVE_CROSSOVER_REFUSAL
    if isinstance(crossover, str) and crossover:
        reasons.add(crossover)
    for method_name in (
        "_dispatch_c6_mg_primary",
        "_dispatch_c6_back_reduction",
    ):
        source = textwrap.dedent(
            inspect.getsource(
                getattr(BuiltinMetallothermicStepProvider, method_name)
            )
        )
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "reason_refused"
                    and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                    and value.value
                ):
                    reasons.add(value.value)
    windows = (
        load_config_bundle(DEFAULT_DATA_DIR)
        .setpoints["campaigns"]["C6"]
        .get("static_window_by_feedstock", {})
    )
    for window in windows.values():
        if not isinstance(window, Mapping):
            continue
        if str(window.get("status") or "") != "refused":
            continue
        reason = window.get("reason_refused")
        if isinstance(reason, str) and reason:
            reasons.add(reason)
    return tuple(sorted(reasons))


def _c6_priced_unavailable_cases() -> tuple[tuple[str, str], ...]:
    reasons = _c6_refusal_reasons_the_engine_can_record()
    cases = [
        (reason, carrier)
        for reason in reasons
        for carrier in ("execution", "simulator")
    ]
    # A reason that is not in the engine list still refuses. The chokepoint
    # is not a whitelist.
    cases.append(("c6_unlisted_campaign_refusal", "execution"))
    cases.append(("c6_unlisted_campaign_refusal", "simulator"))
    cases.append(("", "execution"))
    return tuple(cases)


def _c6_ok_execution(reason: str, carrier: str):
    """Batch status stays ok. That is the executor's C6 behaviour."""

    diagnostic = {
        "status": "refused",
        "reaction_family": "c6_mg_thermite",
        "campaign": "C6",
        "diagnostic": {"reason_refused": reason} if reason else {},
    }
    if carrier == "execution":
        return _execution(status="ok", refusal_diagnostic=diagnostic)
    execution = _execution(status="ok", refusal_diagnostic={})
    execution.simulator._last_c6_refusal_diagnostic = diagnostic
    return execution


def test_c6_refusal_reason_discovery_includes_every_recorded_class() -> None:
    """The generative grid is the engine's reasons, not one counterexample."""

    reasons = set(_c6_refusal_reasons_the_engine_can_record())
    assert C6_WINDOW_REFUSAL in reasons
    assert "c6_hold_target_not_acquired" in reasons
    assert "c6_hold_target_nonfinite" in reasons
    assert "no_liquid_phase" in reasons
    assert "c6_mg_thermite_above_crossover_requires_local_support" in reasons
    assert "c6_unlisted_campaign_refusal" not in reasons


@pytest.mark.parametrize(
    ("reason", "carrier"),
    _c6_priced_unavailable_cases(),
    ids=lambda value: value or "missing-reason",
)
def test_every_c6_campaign_refusal_is_priced_unavailable(
    reason: str,
    carrier: str,
) -> None:
    """A C6 refusal with batch status ok is never a numeric score.

    The executor preserves the diagnostic and leaves status ok. Pricing
    uses the recorded reason, including CI's empty static window.
    """

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(_c6_ok_execution(reason, carrier)),
    )
    expected = reason or "c6_campaign_refused"

    assert result.feasible is False
    assert result.failure_category is FailureCategory.PHYSICS_REFUSED
    assert result.objectives is None
    assert result.run_reference is not None
    assert result.run_reference.reason == expected
    assert f"priced_unavailable:{expected}" in result.run_reference.error_message
    assert f"priced_unavailable:{expected}" in result.notes


def test_ok_execution_without_c6_refusal_keeps_a_numeric_score() -> None:
    """The refusal gate does not unscored an ordinary ok batch."""

    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(_execution(status="ok")),
    )

    assert result.objectives is not None
    assert result.failure_category is not FailureCategory.PHYSICS_REFUSED


def test_c4_refusal_diagnostic_is_not_priced_as_a_c6_refusal() -> None:
    """C4 already stops the batch. This gate is the C6 status-ok hole."""

    execution = _execution(
        status="ok",
        refusal_diagnostic={
            "status": "refused",
            "campaign": "C4",
            "reaction_family": "c4_mg_selective_pyrolysis",
            "diagnostic": {
                "reason_refused": "c4_target_window_not_acquired",
            },
        },
    )
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=PROFILE,
        executor=FakeExecutor(execution),
    )

    assert result.objectives is not None
    assert result.failure_category is not FailureCategory.PHYSICS_REFUSED
    assert "priced_unavailable:" not in " ".join(result.notes)


def _score_producing_functions(tree: ast.AST) -> set[str]:
    """Functions that can return a numeric objective vector."""

    producers: set[str] = set()
    for node in getattr(tree, "body", ()):
        if not isinstance(node, ast.FunctionDef):
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            func = call.func
            if not isinstance(func, ast.Name) or func.id != "ScoredResult":
                continue
            for keyword in call.keywords:
                if (
                    keyword.arg == "feasible"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is True
                ):
                    producers.add(node.name)
                if keyword.arg == "objectives" and not (
                    isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is None
                ):
                    producers.add(node.name)
    return producers


def _function_callees(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for call in ast.walk(node):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
            names.add(call.func.id)
    return names


def _reaches_score_producer(
    name: str,
    producers: set[str],
    graph: dict[str, set[str]],
    seen: set[str],
) -> bool:
    if name in seen:
        return False
    seen.add(name)
    if name in producers:
        return True
    return any(
        _reaches_score_producer(callee, producers, graph, seen)
        for callee in graph.get(name, ())
    )


def test_c6_refusal_chokepoint_dominates_every_score_producer() -> None:
    """A stored C6 refusal is priced before any numeric score.

    The grid is every function that builds a feasible vector or attaches
    objectives. The single ``_stored_c6_campaign_refusal_result`` call in
    ``evaluate`` dominates each of them. Environment-failure aborts stay
    ahead of that call.
    """

    tree = ast.parse(inspect.getsource(evaluate_module))
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }
    producers = _score_producing_functions(tree)
    assert {"evaluate", "_out_of_domain_result", "_infeasible_result"} <= producers
    graph = {name: _function_callees(node) for name, node in functions.items()}
    evaluate_fn = functions["evaluate"]
    post_execution: list[ast.stmt] = []
    saw_execute = False
    for statement in evaluate_fn.body:
        if saw_execute:
            post_execution.append(statement)
            continue
        if _function_callees(statement) & {"_execute_run"}:
            saw_execute = True
    assert saw_execute

    gate_at = None
    for index, statement in enumerate(post_execution):
        if "_stored_c6_campaign_refusal_result" in _function_callees(statement):
            gate_at = index
            break
    assert gate_at is not None
    gate_calls = [
        node
        for node in ast.walk(evaluate_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_stored_c6_campaign_refusal_result"
    ]
    assert len(gate_calls) == 1

    before = post_execution[:gate_at]
    assert any(
        "_run_execution_has_environment_failure_disposition" in _function_callees(statement)
        for statement in before
    )
    reached = sorted(
        callee
        for statement in before
        for callee in _function_callees(statement)
        if _reaches_score_producer(callee, producers, graph, set())
    )
    assert reached == []

    after_callees = set().union(
        *(_function_callees(statement) for statement in post_execution[gate_at + 1 :])
    )
    assert "_out_of_domain_result" in after_callees
    assert "_infeasible_result" in after_callees
    gate_line = gate_calls[0].lineno
    scored_returns = [
        call
        for call in ast.walk(evaluate_fn)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "ScoredResult"
        and any(
            keyword.arg == "feasible"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in call.keywords
        )
    ]
    assert scored_returns
    assert all(call.lineno > gate_line for call in scored_returns)


def _attach_stored_c6(execution, reason: str = "c6_hold_target_not_acquired"):
    execution.refusal_diagnostic = {
        "status": "refused",
        "reaction_family": "c6_mg_thermite",
        "campaign": "C6",
        "diagnostic": {"reason_refused": reason},
    }
    return execution


def _feasible_score_envelope():
    return PROFILE, _execution(), "fast", {}


def _ood_status_earned_rump_envelope():
    execution = _execution(
        backend_status="out_of_domain",
        backend_diagnostics=_crash_diagnostics(temperature_C=1100.0),
        freeze_curve=_kernel_curve(),
    )
    profile = {
        **PROFILE,
        "run": {**PROFILE["run"], "backend_name": "alphamelts"},
        "fidelities": {"high": {"backend_name": "alphamelts", "hours": 1}},
    }
    return profile, execution, "high", {}


def _ood_trace_earned_rump_envelope():
    trace = _trace()
    trace.backend_status = "out_of_domain"
    trace.backend_diagnostics = _crash_diagnostics(temperature_C=1100.0)
    execution = _execution(trace=trace, freeze_curve=_kernel_curve())
    profile = _composition_eval_profile(
        "terminal_rump_earned",
        target_id="pc-ceramic-test",
        oxides={"CaO": {"min": 0.0, "max": 100.0, "weight": 1.0}},
    )
    return profile, execution, "fast", {}


def _infeasible_retained_vector_envelope():
    return (
        _product_claiming_profile(),
        _execution(trace=_trace(mixed_stream=True)),
        "fast",
        {
            "constraints": PhysicsConstraintSet(
                active_gates=("delivered_stream_purity",),
                enforce_delivered_stream_purity=True,
            )
        },
    )


@pytest.mark.parametrize(
    "envelope",
    (
        _feasible_score_envelope,
        _ood_status_earned_rump_envelope,
        _ood_trace_earned_rump_envelope,
        _infeasible_retained_vector_envelope,
    ),
)
def test_stored_c6_refusal_prices_every_score_producing_envelope(envelope) -> None:
    """Each envelope scores without a C6 refusal and is unavailable with one.

    The out-of-domain earned rump is the combined case: batch status stays
    ok, the domain signal is present, and the refusal is still not a score.
    """

    profile, execution, fidelity, kwargs = envelope()
    scored = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        fidelity,
        profile=profile,
        executor=FakeExecutor(execution),
        **kwargs,
    )
    assert scored.objectives is not None

    profile, execution, fidelity, kwargs = envelope()
    refused = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        fidelity,
        profile=profile,
        executor=FakeExecutor(_attach_stored_c6(execution)),
        **kwargs,
    )
    assert refused.feasible is False
    assert refused.objectives is None
    assert refused.failure_category is FailureCategory.PHYSICS_REFUSED
    assert refused.run_reference is not None
    assert refused.run_reference.reason == "c6_hold_target_not_acquired"
    assert "priced_unavailable:c6_hold_target_not_acquired" in refused.notes


def test_environment_failure_aborts_before_c6_pricing() -> None:
    """An environment disposition stays an abort when a C6 refusal is also stored."""

    diagnostic = {
        "status": "refused",
        "campaign": "C6",
        "reaction_family": "c6_mg_thermite",
        "diagnostic": {"reason_refused": "c6_hold_target_not_acquired"},
        "provider_diagnostic": {
            "backend_diagnostics": {
                "projected_liquidus_diagnostics": {
                    "backend_failure_disposition": "environment",
                },
            },
        },
    }
    with pytest.raises(EngineBugAbort, match="environment"):
        evaluate(
            _valid_patch(),
            "lunar_mare_low_ti",
            "fast",
            profile=PROFILE,
            executor=FakeExecutor(
                _execution(
                    status="refused",
                    error_message="MAGEMin worker could not be restarted",
                    refusal_diagnostic=diagnostic,
                )
            ),
        )


def continuation_metal_delta(
    baseline_kg: float | None,
    capped_kg: float | None,
) -> float:
    """Both extracted-metal totals must be finite and unequal.

    A missing total, a non-finite total, or an unchanged total fails.
    There is no branch that passes without a numeric change.
    """

    if baseline_kg is None or capped_kg is None:
        raise AssertionError(
            "continuation pin requires both extracted-metal totals"
        )
    if not math.isfinite(baseline_kg) or not math.isfinite(capped_kg):
        raise AssertionError(
            "continuation pin requires finite extracted-metal totals"
        )
    if baseline_kg == capped_kg:
        raise AssertionError(
            "C4_HORIZON_RELATION: cap must change extracted metals "
            f"({baseline_kg} vs {capped_kg})"
        )
    return baseline_kg - capped_kg


@pytest.mark.parametrize(
    ("baseline_kg", "capped_kg", "message"),
    (
        (None, None, "both extracted-metal totals"),
        (1.0, None, "both extracted-metal totals"),
        (None, 1.0, "both extracted-metal totals"),
        (float("nan"), 1.0, "finite"),
        (1.0, float("inf"), "finite"),
        (3.0, 3.0, "C4_HORIZON_RELATION"),
    ),
)
def test_continuation_metal_delta_fails_closed(
    baseline_kg: float | None,
    capped_kg: float | None,
    message: str,
) -> None:
    with pytest.raises(AssertionError, match=message):
        continuation_metal_delta(baseline_kg, capped_kg)


def test_continuation_metal_delta_requires_a_numeric_change() -> None:
    assert continuation_metal_delta(4.0, 1.5) == pytest.approx(2.5)


def _later_campaign_names(result) -> list[str]:
    trace = result.run_reference.trace
    stops = trace["campaign_stops"] if "campaign_stops" in trace else ()
    return [
        str(stop["campaign"])
        for stop in stops
        if str(stop.get("campaign") or "") not in {"", "C0"}
    ]


def _engine_metals_kg(result) -> float:
    """Extracted metals from this evaluate() result, or a failed assertion.

    A physics refusal, a missing summary, or a non-finite total is not a
    yield. There is no branch that substitutes a synthetic number.
    """

    assert result.failure_category is not FailureCategory.PHYSICS_REFUSED, (
        getattr(result.run_reference, "reason", None)
    )
    assert result.run_reference is not None
    summary = result.run_reference.product_summary
    metals = float(
        summary["product_classes"]["metals_plus_O2"]["metals_total_kg"]
    )
    assert math.isfinite(metals)
    return metals


def _highland_profile_at_mass(mass_kg: float) -> dict:
    profile = copy.deepcopy(dict(load_profile("lunar_highland")))
    profile["run"]["hours"] = 24
    profile["run"]["mass_kg"] = mass_kg
    for fidelity_options in profile["fidelities"].values():
        fidelity_options["hours"] = 24
        fidelity_options["mass_kg"] = mass_kg
    return profile


@pytest.mark.nightly
@pytest.mark.xdist_group("serial")
@pytest.mark.cpu_budget(5000)
def test_lunar_highland_c0_horizon_changes_extracted_metals() -> None:
    """Authored hours stay 24. Later steps run, and metals come from them.

    Both totals are ``evaluate()`` with the production executor, on two
    charge masses of the same campaign. A 1200 C furnace cap cannot enter
    the C4 window and is ``c4_target_window_not_acquired``, so it is not a
    yield pair. Glass mass is not asserted: glass = 0 is the current
    classifier's route gate (b-1185) plus 96% SiO offgas loss (b-1184);
    not a physics yield.
    """

    def one(mass_kg: float):
        result = evaluate(
            RecipePatch({}),
            "lunar_highland",
            "fast",
            profile=_highland_profile_at_mass(mass_kg),
        )
        assert result.eval_spec is not None
        assert result.eval_spec.hours == 24
        assert result.eval_spec.mass_kg == pytest.approx(mass_kg)
        assert result.eval_spec.campaign == "C0"
        assert result.run_reference is not None
        names = _later_campaign_names(result)
        assert names, (
            f"did not leave C0; reason={result.run_reference.reason!r} "
            f"stops={list(result.run_reference.trace.get('campaign_stops', ()))}"
        )
        for stop in result.run_reference.trace["campaign_stops"]:
            assert stop["stop_reason"] in {
                "endpoint_met",
                "time_cap",
                "refused",
                "stop_reason_unrecorded",
            }
        return result

    full = one(1000.0)
    half = one(500.0)
    full_metals = _engine_metals_kg(full)
    half_metals = _engine_metals_kg(half)
    assert full_metals > 0.0, full_metals
    assert half_metals > 0.0, half_metals
    assert continuation_metal_delta(full_metals, half_metals) != 0.0


_EXECUTION_TRACKS = ("pyrolysis", "mre_baseline")
_EXECUTION_C5 = (False, True)


def _profile_with_execution(track: str, c5_enabled: bool) -> dict:
    profile = copy.deepcopy(PROFILE)
    selected = {
        **profile["fidelities"]["fast"],
        "track": track,
        "c5_enabled": c5_enabled,
    }
    if c5_enabled:
        selected["mre_max_voltage_V"] = 2.5
    profile["fidelities"]["fast"] = selected
    return profile


@pytest.mark.parametrize("track", _EXECUTION_TRACKS)
@pytest.mark.parametrize("c5_enabled", _EXECUTION_C5)
def test_claims_follow_resolved_execution_options(
    track: str,
    c5_enabled: bool,
) -> None:
    """Claims, gates, weights, and continuation are one execution triple.

    The grid is every track this ticket distinguishes, with c5 on and off.
    Study scoring, the spec stamp, and evaluate() agree. Glass stays only
    when the pyrolysis sequence still includes post-mg C2A.
    """

    profile = _profile_with_execution(track, c5_enabled)
    identity = resolved_execution_identity(profile, "fast")
    assert dict(identity) == {
        "campaign": "C0",
        "track": track,
        "c5_enabled": c5_enabled,
    }
    options = evaluate_module._run_options(profile, "fast")
    assert options["campaign"] == identity["campaign"]
    assert options["track"] == identity["track"]
    assert options["c5_enabled"] is identity["c5_enabled"]
    assert evaluate_module._c0_pyrolysis_continues_through_later_steps(
        options,
        stop_at_stage0_exit=False,
    ) is (track == "pyrolysis")
    stamped = profile_scored_at_fidelity(profile, "fast")
    assert profile["run"].get("track") is None
    assert profile["run"].get("c5_enabled") is None
    defined = tuple(item.metric for item in objective_definitions(stamped))
    assert len(unrenormalized_study_scalar_weights(stamped)) == len(defined)
    via_spec = evaluate_module._objective_profile_for_spec(
        profile,
        SimpleNamespace(
            campaign=identity["campaign"],
            track=identity["track"],
            c5_enabled=identity["c5_enabled"],
            hours=1,
            runtime_campaign_overrides={},
            lab_schedule={},
        ),
    )
    assert tuple(item.metric for item in objective_definitions(via_spec)) == defined
    glass = track == "pyrolysis" and not c5_enabled
    assert ("pure_silica_glass_kg" in defined) is glass
    executor = FakeExecutor(_execution())
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        executor=executor,
    )
    assert result.eval_spec is not None
    assert result.eval_spec.track == track
    assert result.eval_spec.c5_enabled is c5_enabled
    assert executor.config.track == track
    assert executor.config.c5_enabled is c5_enabled
    assert executor.config.until_campaign_complete is (track == "pyrolysis")
    assert result.objectives is not None
    assert ("pure_silica_glass_kg" in result.objectives.as_mapping()) is glass
    assert "oxygen_kg" in result.objectives.as_mapping()
    assert tuple(result.objectives.as_mapping()) == defined


def test_voltage_cap_c5_overrides_the_fidelity_for_scoring() -> None:
    """The cap rewrite is part of the triple scoring reads."""

    profile = _profile_with_execution("pyrolysis", False)
    enabled = RecipePatch({
        **_valid_patch().values,
        C5_ALLOW_MRE_VOLTAGE_CAP_PATH: 2.5,
    })
    disabled = RecipePatch({
        **_valid_patch().values,
        C5_ALLOW_MRE_VOLTAGE_CAP_PATH: 0.0,
    })
    on = evaluate(
        enabled,
        "lunar_mare_low_ti",
        "fast",
        profile=copy.deepcopy(profile),
        executor=FakeExecutor(_execution()),
    )
    off = evaluate(
        disabled,
        "lunar_mare_low_ti",
        "fast",
        profile=copy.deepcopy(profile),
        executor=FakeExecutor(_execution()),
    )
    assert on.eval_spec is not None and on.eval_spec.c5_enabled is True
    assert off.eval_spec is not None and off.eval_spec.c5_enabled is False
    assert on.objectives is not None
    assert "pure_silica_glass_kg" not in on.objectives.as_mapping()
    assert off.objectives is not None
    assert "pure_silica_glass_kg" in off.objectives.as_mapping()

    cleared = evaluate(
        disabled,
        "lunar_mare_low_ti",
        "fast",
        profile=_profile_with_execution("pyrolysis", True),
        executor=FakeExecutor(_execution()),
    )
    assert cleared.eval_spec is not None and cleared.eval_spec.c5_enabled is False
    assert cleared.objectives is not None
    assert "pure_silica_glass_kg" in cleared.objectives.as_mapping()


# Every rewrite that can change the execution triple, on every track this
# ticket distinguishes. pin-off is the conditional-pin writer. It is legal
# only when the parent state is already inactive; an active parent refuses
# the mask instead of scoring the pre-cap profile.
_EXECUTION_REWRITES = ("none", "cap-0", "cap-2.5", "pin-off")


class _RewriteStrategy:
    name = "rewrite"
    seed = 0

    def __init__(self, patch: RecipePatch, metadata: dict | None = None) -> None:
        self._pending = [
            study_module.Candidate(
                id="rewrite-000000",
                patch=patch,
                metadata=metadata or {},
            )
        ]

    def ask(self, n: int) -> list:
        batch = self._pending[:n]
        self._pending = self._pending[n:]
        return batch

    def tell(self, results) -> None:
        return None


def _rewrite_patch(rewrite: str) -> RecipePatch:
    values = dict(_valid_patch().values)
    if rewrite == "cap-0":
        values[C5_ALLOW_MRE_VOLTAGE_CAP_PATH] = 0.0
    elif rewrite == "cap-2.5":
        values[C5_ALLOW_MRE_VOLTAGE_CAP_PATH] = 2.5
    return RecipePatch(values)


def _rewrite_context(rewrite: str):
    if rewrite != "pin-off":
        return None
    return c5_sampler_context(RecipeSchema(), active=False)


def _executed_c5(fidelity_c5: bool, rewrite: str) -> bool:
    if rewrite in {"cap-0", "pin-off"}:
        return False
    if rewrite == "cap-2.5":
        return True
    return fidelity_c5


def _with_available_furnace(result):
    reference = result.run_reference
    if reference is None:
        return result
    summary = dict(reference.product_summary or {})
    summary["furnace_amortization_status"] = "available"
    summary["furnace_amortization_batch_cost_equivalents"] = 0.0
    return replace(result, run_reference=replace(reference, product_summary=summary))


def _executed_scoring_evaluator(
    patch: RecipePatch,
    feedstock: str,
    fidelity: str,
    *,
    profile,
    candidate_id: str | None = None,
    **kwargs,
):
    result = evaluate(
        patch,
        feedstock,
        fidelity,
        profile=profile,
        candidate_id=candidate_id,
        executor=FakeExecutor(_execution()),
        schema=kwargs.get("schema"),
        constraints=kwargs.get("constraints"),
        conditional_context=kwargs.get("conditional_context"),
    )
    return _with_available_furnace(result)


def _ask_time_scoring(profile):
    stamped = profile_scored_at_fidelity(profile, "fast")
    try:
        return (
            objective_definitions(stamped),
            unrenormalized_study_scalar_weights(stamped),
            stamped,
        )
    except ObjectiveProfileError:
        return (
            declared_objective_definitions(stamped),
            tuple(row.weight for row in objective_importance_evidence(stamped)),
            stamped,
        )


@pytest.mark.parametrize("track", _EXECUTION_TRACKS)
@pytest.mark.parametrize("c5_enabled", _EXECUTION_C5)
@pytest.mark.parametrize("rewrite", _EXECUTION_REWRITES)
def test_scoring_follows_the_executed_spec(
    track: str,
    c5_enabled: bool,
    rewrite: str,
    tmp_path,
) -> None:
    """Eligibility is the EvalSpec triple, for every track, c5, and rewrite.

    Study scoring, honest-result checks, Optuna metric extraction, and the
    staged score key read that triple. A missing withheld objective is not
    an abort and not a zero. Its weight stays out of the scalar.
    """

    from simulator.optimize.strategy.bayesian import OptunaTPEStrategy
    from simulator.optimize.strategy.genetic import OptunaNSGA2Strategy
    from simulator.optimize.strategy.staged import _score_key

    profile = _profile_with_execution(track, c5_enabled)
    patch = _rewrite_patch(rewrite)
    context = _rewrite_context(rewrite)
    schema = RecipeSchema()
    try:
        spec, _run_config = evaluate_module._build_eval_inputs(
            patch,
            "lunar_mare_low_ti",
            "fast",
            profile,
            schema,
            conditional_context=context,
        )
    except EvaluationInputError as exc:
        assert rewrite == "pin-off" and c5_enabled
        assert "conditional_mask" in str(exc)
        return
    assert spec.track == track
    assert spec.c5_enabled is _executed_c5(c5_enabled, rewrite)
    executed_profile = scoring_profile_for_executed_spec(profile, spec)
    executed_definitions = objective_definitions(executed_profile)
    executed_weights = unrenormalized_study_scalar_weights(executed_profile)
    executed_metrics = tuple(item.metric for item in executed_definitions)
    glass = track == "pyrolysis" and not spec.c5_enabled
    assert ("pure_silica_glass_kg" in executed_metrics) is glass
    direct = _executed_scoring_evaluator(
        patch,
        "lunar_mare_low_ti",
        "fast",
        profile=profile,
        schema=schema,
        conditional_context=context,
    )
    assert direct.eval_spec is not None
    assert direct.objectives is not None
    assert tuple(direct.objectives.as_mapping()) == executed_metrics
    ask_definitions, ask_weights, stamped = _ask_time_scoring(profile)
    study_module._assert_honest_result(
        direct,
        ask_definitions,
        profile=profile,
    )
    for strategy_type in (OptunaTPEStrategy, OptunaNSGA2Strategy):
        strategy = strategy_type(
            schema,
            seed=0,
            objective_profile=stamped,
            **({"budget": 4} if strategy_type is OptunaTPEStrategy else {}),
        )
        values = strategy._objective_values(direct)
        assert values is not None
        assert len(values) == len(executed_definitions)
    score_key = _score_key(
        study_module.Candidate(id="rewrite-000000", patch=patch),
        direct,
        ask_definitions,
        profile=stamped,
    )
    declared_metrics = tuple(
        item.metric for item in declared_objective_definitions(stamped)
    )
    executed_scores = cost_adjusted_objective_scores(
        direct.objectives,
        executed_definitions,
        product_summary=(
            direct.run_reference.product_summary if direct.run_reference else {}
        ),
    )
    # Slots follow the declared axis. A withheld metric is an absent slot,
    # not its name and not a dropped position.
    assert score_key == candidate_rank_key(
        declared_metrics,
        executed_metrics,
        executed_scores,
        cache_key=direct.cache_key or "",
        candidate_id="rewrite-000000",
        feasible=direct.feasible,
    )
    assert all(isinstance(slot, tuple) for slot in score_key[1:-2])
    assert not any(isinstance(item, str) for item in score_key[1:-2])
    metadata = conditional_context_metadata(context) if context is not None else {}
    result = study_module.run(
        profile,
        "lunar_mare_low_ti",
        _RewriteStrategy(patch, metadata),
        "fast",
        1,
        1,
        tmp_path,
        seed=0,
        evaluator=_executed_scoring_evaluator,
        schema=schema,
    )
    assert result.records
    record = result.records[0]
    assert tuple(record.objectives) == executed_metrics
    scalar, _signature = study_module._study_progress(
        result.records,
        ask_definitions,
        ask_weights,
        profile=profile,
    )
    scores = cost_adjusted_objective_scores(
        record.objectives,
        executed_definitions,
        product_summary=record.product_summary,
    )
    expected = math.fsum(
        weight * score
        for weight, score in zip(executed_weights, scores, strict=True)
    )
    assert scalar == expected
    if record.feasible:
        assert result.winner is not None


def _glass_only_profile(c5_enabled: bool) -> dict:
    profile = _profile_with_execution("pyrolysis", c5_enabled)
    profile["objectives"] = [
        row
        for row in profile["objectives"]
        if row["metric"] == "pure_silica_glass_kg"
    ]
    assert len(profile["objectives"]) == 1
    return profile


@pytest.mark.parametrize("c5_enabled", _EXECUTION_C5)
@pytest.mark.parametrize("rewrite", _EXECUTION_REWRITES)
def test_remaining_weight_follows_the_candidate_rewrite(
    c5_enabled: bool,
    rewrite: str,
) -> None:
    """A glass-only profile is admitted only after the candidate rewrite."""

    profile = _glass_only_profile(c5_enabled)
    from simulator.optimize.profiles import validate_profile

    validate_profile(
        copy.deepcopy(profile),
        expected_feedstock="lunar_mare_low_ti",
        scoring_fidelity="fast",
    )
    study_module.resolve_profile(
        copy.deepcopy(profile),
        expected_feedstock="lunar_mare_low_ti",
        scoring_fidelity="fast",
    )
    patch = _rewrite_patch(rewrite)
    context = _rewrite_context(rewrite)
    try:
        spec, _run_config = evaluate_module._build_eval_inputs(
            patch,
            "lunar_mare_low_ti",
            "fast",
            profile,
            RecipeSchema(),
            conditional_context=context,
        )
    except EvaluationInputError as exc:
        assert rewrite == "pin-off" and c5_enabled
        assert "conditional_mask" in str(exc)
        return
    except ProfileValidationError as exc:
        assert "no remaining objective weight" in str(exc)
        assert _executed_c5(c5_enabled, rewrite) is True
        return
    assert spec.c5_enabled is False
    assert _executed_c5(c5_enabled, rewrite) is False
    metrics = tuple(
        item.metric
        for item in objective_definitions(
            scoring_profile_for_executed_spec(profile, spec)
        )
    )
    assert metrics == ("pure_silica_glass_kg",)


def test_glass_only_cap_restores_the_study_scalar(tmp_path) -> None:
    """Cap 0 disables C5 and puts the restored glass weight back in the scalar."""

    from simulator.optimize.strategy.bayesian import OptunaTPEStrategy
    from simulator.optimize.strategy.genetic import OptunaNSGA2Strategy
    from simulator.optimize.strategy.staged import StagedStrategy

    profile = _glass_only_profile(True)
    stamped = profile_scored_at_fidelity(profile, "fast")
    with pytest.raises(ObjectiveProfileError, match="no remaining objective weight"):
        objective_definitions(stamped)
    schema = RecipeSchema()
    OptunaTPEStrategy(schema, seed=0, objective_profile=stamped, budget=4)
    OptunaNSGA2Strategy(schema, seed=0, objective_profile=stamped)
    StagedStrategy(schema, seed=0, objective_profile=stamped)
    patch = _rewrite_patch("cap-0")
    result = study_module.run(
        profile,
        "lunar_mare_low_ti",
        _RewriteStrategy(patch),
        "fast",
        1,
        1,
        tmp_path,
        seed=0,
        evaluator=_executed_scoring_evaluator,
        schema=schema,
    )
    assert result.records
    record = result.records[0]
    assert "pure_silica_glass_kg" in record.objectives
    _ask_definitions, ask_weights, _stamped = _ask_time_scoring(profile)
    # The ask-time fallback is the declared glass row. The executed triple
    # claims it, so the scalar uses that weight and no other.
    assert ask_weights == (0.4,)
    scalar, _signature = study_module._study_progress(
        result.records,
        _ask_definitions,
        ask_weights,
        profile=profile,
    )
    assert scalar is not None
    scores = cost_adjusted_objective_scores(
        record.objectives,
        objective_definitions(scoring_profile_for_executed_spec(profile, record.eval_spec)),
        product_summary=record.product_summary,
    )
    assert scalar == math.fsum(0.4 * score for score in scores)
    if record.feasible:
        assert result.winner is not None


def test_composition_constraints_refuse_a_partial_execution_identity() -> None:
    with pytest.raises(
        EvaluationInputError,
        match="campaign, track, and c5_enabled",
    ):
        _composition_target_constraints(PROFILE, None, campaign="C0")


def test_ranking_trace_keeps_each_step_stop_reason() -> None:
    execution = _execution()
    execution.campaign_stops = (
        {
            "campaign": "C0",
            "stop_reason": "endpoint_met",
            "duration_h": 1,
            "detail": "computed_exit",
        },
        {
            "campaign": "C4",
            "stop_reason": "time_cap",
            "duration_h": 62,
            "detail": "max_hold_no_signal",
        },
    )
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=copy.deepcopy(PROFILE),
        executor=FakeExecutor(execution),
    )
    assert result.run_reference is not None
    stops = result.run_reference.trace["campaign_stops"]
    assert [stop["stop_reason"] for stop in stops] == ["endpoint_met", "time_cap"]
    assert stops[1]["detail"] == "max_hold_no_signal"
    assert campaign_stop_record({"campaign": "C4", "duration_h": 1}) is None
    refused = campaign_stop_record(
        {
            "campaign": "C6",
            "stop_reason": "refused",
            "duration_h": 4,
            "stop_detail": "c6_hold_target_not_acquired",
        }
    )
    assert refused is not None
    assert refused["stop_reason"] == "refused"
    assert refused["detail"] == "c6_hold_target_not_acquired"


def _stop_reasons(stops) -> list[str]:
    return [str(stop["stop_reason"]) for stop in stops]


def test_every_rump_trace_projection_keeps_campaign_stops() -> None:
    """Every study trace allowlist that keeps rump evidence keeps step stops."""

    tree = ast.parse(inspect.getsource(study_module))
    projections = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Tuple, ast.List)):
            continue
        strings = [
            element.value
            for element in node.elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        ]
        starred = [
            element.value.id
            for element in node.elts
            if isinstance(element, ast.Starred) and isinstance(element.value, ast.Name)
        ]
        if "rump_terminal" not in strings:
            continue
        projections.append((strings, starred))
    assert len(projections) >= 2
    for strings, starred in projections:
        assert (
            "campaign_stops" in strings or "_CAMPAIGN_STOP_TRACE_KEYS" in starred
        )


def test_ranking_artifact_keeps_time_cap_after_continuation() -> None:
    """A C4 time_cap followed by a later step survives ranking serialization.

    Both study trace filters copy the stop records. The ranked record and
    its payload are the artifact written beside the leaderboard.
    """

    execution = _execution()
    execution.campaign_stops = (
        {
            "campaign": "C0",
            "stop_reason": "endpoint_met",
            "duration_h": 1,
            "detail": "computed_exit",
        },
        {
            "campaign": "C4",
            "stop_reason": "time_cap",
            "duration_h": 62,
            "detail": "max_hold_no_signal",
        },
        {
            "campaign": "C2A_continuous",
            "stop_reason": "endpoint_met",
            "duration_h": 82,
            "detail": "min_hold",
        },
    )
    result = evaluate(
        _valid_patch(),
        "lunar_mare_low_ti",
        "fast",
        profile=copy.deepcopy(PROFILE),
        executor=FakeExecutor(execution),
    )
    assert result.run_reference is not None
    expected_reasons = ["endpoint_met", "time_cap", "endpoint_met"]
    light = study_module._strip_heavy_result(result)
    assert light.run_reference is not None
    stripped = light.run_reference.trace["campaign_stops"]
    assert _stop_reasons(stripped) == expected_reasons
    assert stripped[1]["detail"] == "max_hold_no_signal"
    record = study_module._to_record(
        study_module.Candidate("stop-000000", _valid_patch()),
        result,
        cache_hit=False,
    )
    definitions = objective_definitions(PROFILE)
    leaderboard = tuple(
        sorted(
            (record,),
            key=lambda row: study_module._rank_key(
                row,
                definitions,
                profile=PROFILE,
            ),
        )
    )
    ranked = leaderboard[0]
    payload = study_module._record_payload(ranked, RecipeSchema(), PROFILE)
    for carrier in (
        ranked.trace_summary["campaign_stops"],
        payload["trace_summary"]["campaign_stops"],
        ranked.result_blob["campaign_stops"],
    ):
        assert _stop_reasons(carrier) == expected_reasons
        assert carrier[1]["campaign"] == "C4"
        assert carrier[1]["detail"] == "max_hold_no_signal"
        assert carrier[2]["campaign"] == "C2A_continuous"


class _LoopSession:
    def __init__(self, *, complete_after: int, phase: CampaignPhase) -> None:
        self.advanced = 0
        self.complete_after = complete_after
        self.simulator = SimpleNamespace(melt=SimpleNamespace(campaign=phase))

    def is_complete(self) -> bool:
        return self.advanced >= self.complete_after

    def pending_decision(self) -> None:
        return None

    def advance(self) -> SimpleNamespace:
        self.advanced += 1
        return SimpleNamespace(campaign_summary=None)


def test_drive_session_continues_until_the_controller_ends() -> None:
    """Authored hours are not the stop. A phase with no endpoint does not advance."""

    continuing = _LoopSession(complete_after=3, phase=CampaignPhase.C0)
    continued = list(
        drive_session(
            continuing,
            1,
            DecisionPolicy.AUTO_APPLY,
            until_campaign_complete=True,
        )
    )
    assert len(continued) == 3
    assert continuing.advanced == 3

    bounded = _LoopSession(complete_after=5, phase=CampaignPhase.C0)
    one_hour = list(
        drive_session(
            bounded,
            1,
            DecisionPolicy.AUTO_APPLY,
            until_campaign_complete=False,
        )
    )
    assert len(one_hour) == 1
    assert bounded.advanced == 1

    idle = _LoopSession(complete_after=5, phase=CampaignPhase.IDLE)
    with pytest.raises(CampaignEndCapMissing):
        list(
            drive_session(
                idle,
                1,
                DecisionPolicy.AUTO_APPLY,
                until_campaign_complete=True,
            )
        )
    assert idle.advanced == 0


def test_check_endpoint_is_the_only_phase_end_list() -> None:
    source = inspect.getsource(CampaignManager.check_endpoint)
    assert "return True" not in source
    assert not hasattr(CampaignManager, "_ENDPOINT_OWNED_PHASES")
    processing = [
        phase
        for phase in CampaignPhase
        if phase not in (CampaignPhase.IDLE, CampaignPhase.COMPLETE)
    ]
    for phase in processing:
        assert f"campaign == CampaignPhase.{phase.name}" in source
        assert CampaignManager.endpoint_can_end(phase) is True
    assert CampaignManager.endpoint_can_end(CampaignPhase.IDLE) is False
    assert CampaignManager.endpoint_can_end(CampaignPhase.COMPLETE) is False
    assert "CampaignEndCapMissing" in source


def test_activity_one_supply_uses_each_direct_congruent_wall_reaction() -> None:
    payload = yaml.safe_load(
        (DEFAULT_DATA_DIR / "vapor_pressures.yaml").read_text()
    )
    catalog = compile_vapour_rail_catalog(
        payload,
        emit_u0_request_rules=False,
    )
    direct_congruent_rows = []
    for family in payload["families"].values():
        for species, row in family["physical_properties"]["species"].items():
            wall_block = row.get("wall_reactions") or {}
            reactions = wall_block.get("reactions") or []
            if len(reactions) != 1:
                continue
            reaction = reactions[0]
            vapor = reaction.get("vapour") or {}
            products = reaction.get("products") or []
            if (
                reaction.get("vapour_stoichiometry") == 1
                and reaction.get("oxygen_stoichiometry") == 0
                and row.get("formula") == vapor.get("formula")
                and len(products) == 1
                and products[0].get("stoichiometry") == 1
                and products[0].get("formula") == vapor.get("formula")
            ):
                direct_congruent_rows.append((species, row))

    assert "FeO_association_gas" in {
        species for species, _row in direct_congruent_rows
    }
    for species, row in direct_congruent_rows:
        evaluator = catalog.evaluator_for_hot_train(species)
        for temperature_K in (1000.0, 1500.0):
            expected = resolve_wall_saturation(
                row,
                species_id=species,
                T_K=temperature_K,
            )
            assert all(
                participant.authority_level == "authoritative"
                for participant in expected.participants
            )
            pressure_Pa, evidence = _catalog_activity_one_ceiling_pa(
                catalog,
                species,
                temperature_K,
                hour_pO2_bar=None,
                recorded_pO2_bar=(),
                source_activity=1.0,
            )
            assert evidence == ""
            assert pressure_Pa == pytest.approx(
                expected.pressure_Pa, rel=1e-12, abs=0.0,
            ), species
            if evaluator.activity_exponent > 0.0:
                pressure_at_half_activity, _ = _catalog_activity_one_ceiling_pa(
                    catalog,
                    species,
                    temperature_K,
                    hour_pO2_bar=None,
                    recorded_pO2_bar=(),
                    source_activity=0.5,
                )
                assert pressure_at_half_activity == pytest.approx(
                    expected.pressure_Pa * 0.5 ** evaluator.activity_exponent,
                    rel=1e-12,
                    abs=0.0,
                ), species


def test_stalled_hour_reports_once_and_keeps_running(monkeypatch, caplog):
    from unittest.mock import Mock
    from simulator import engine_cache
    from tests._plugins.time_isolation import patch_module_time

    executor = evaluate_module.RunExecutor()
    now = 0
    patch_module_time(monkeypatch, evaluate_module, monotonic=lambda: now)
    threads = Mock()
    monkeypatch.setattr(evaluate_module, "threading", threads)
    monkeypatch.setattr(engine_cache, "_solve_starts", 12)

    def tick(timeout=None):
        nonlocal now
        now += timeout
        if now == 1800:
            assert not caplog.messages
        return now > 4000

    threads.Event.return_value.wait.side_effect = tick
    with evaluate_module._watch_hours(executor, "recipe-1"):
        now = 30
        executor._hour_progress = (7, now)
        with evaluate_module._watch_hours(executor, "other"):
            assert executor._hour_progress == (7, now)
        assert executor._hour_progress == (7, now)
        with engine_cache._without_engine_cache():
            for index in range(3):
                engine_cache.cached_engine_call("magemin", index, lambda: {})
        threads.Thread.call_args.kwargs["target"]()
        executor._hour_progress = (8, now)
    assert caplog.messages == [
        "optimizer candidate=recipe-1 hour=7 unchanged for 30 minutes, engine solves=3"
    ]
    threads.Event.return_value.set.assert_called_once()
    threads.Thread.return_value.join.assert_called_once()
