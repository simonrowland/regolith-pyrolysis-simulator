from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from engines.alphamelts import AlphaMELTSProvider
import simulator.reduced_real_determinism as rrd
from simulator.chemistry.kernel import ChemistryIntent
from simulator.chemistry.kernel.capabilities import CapabilityProfile
from simulator.chemistry.kernel.dto import IntentRequest, IntentResult
from simulator.chemistry.kernel.provider import ChemistryProvider
from simulator.corpus_version import current_corpus_version
from simulator.fe_redox import (
    KRESS91_FO2_KEY_REFERENCE_T_K,
    FE_FEO_BUFFER_STANDARD,
    REDOX_STATE_REFERENCE_T_K,
    RedoxState,
    kress91_referenced_log_fO2,
)
from simulator.config import (
    DEFAULT_ALPHAMELTS_MODEL,
    resolve_alphamelts_python_api_model,
)
from simulator.grind_preflight import GrindSourceGateError
from simulator.melt_backend.base import (
    EquilibriumResult,
    RealBackendAuthority,
    RealBackendFamily,
)
from simulator.melt_backend.magemin import MAGEMinBackend
from simulator.melt_backend.melt_envelope import (
    MeltEnvelopeValidationError,
    melt_extrapolation_diagnostic,
)
from simulator.optimize.determinism import deterministic_result_view
from simulator.reduced_real_determinism import (
    ControlQuantization,
    PT0CacheMiss,
    PT0DeterminismStore,
    PT0InvalidControls,
    PT0NonFinitePayload,
    PT1_EQUILIBRIUM_TABLE,
    PT1PersistentStoreCorrupt,
    canonical_physics_bucket_key_from_replay_key,
    canonical_json_bytes,
    canonical_replay_key,
)
from simulator.runner import _attach_composition_projected_liquidus_notice
from simulator.state import CampaignPhase
from tests.chemistry.conftest import _build_sim
from tests.chemistry.test_evaporation_freeze_gate import (
    _freeze_gate_redox_state_pair,
)
from tests.binding_admission_fixtures import (
    register_synthetic_gate_curve_producer,
    seed_gate_curve_memo_record,
)


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(autouse=True)
def _synthetic_binding_receipt_for_pt0_store_tests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Give replay mechanics a test-only receipt, never a real engine pin."""
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    if request.node.name == 'test_pt0_real_magemin_capped_replay_contract':
        source = DATA_DIR.parent / 'engines' / 'engines.local.toml'
        (tmp_path / source.name).write_bytes(source.read_bytes())
    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=False,
    )


def _load_yaml(name: str) -> dict:
    return yaml.safe_load((DATA_DIR / name).read_text())


def _pt0_setpoints() -> dict:
    setpoints = _load_yaml("setpoints.yaml")
    gate = dict(setpoints.get("freeze_gate", {}) or {})
    gate["enabled"] = True
    setpoints["freeze_gate"] = gate
    return setpoints


def _build_pt0_sim(store: PT0DeterminismStore | None, *, real_provider=False):
    sim = _build_sim(
        "lunar_mare_low_ti",
        _load_yaml("vapor_pressures.yaml"),
        _load_yaml("feedstocks.yaml"),
        _pt0_setpoints(),
        additives_kg={"K": 26.0, "Na": 12.0},
    )
    sim.configure_pt0_determinism_store(store)
    if not real_provider:
        sim._register_freeze_gate_liquid_fraction_providers()
        provider = sim._chem_registry.fallback_for(ChemistryIntent.GATE_LIQUID_FRACTION)
        # Startup availability is not backend identity. Synthetic curve
        # mechanics register their producer explicitly at the call site.
        provider._ensure_backend = lambda: SimpleNamespace(is_available=lambda: True)
    return sim


def _select_synthetic_gate_curve_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator import engine_binding_admission as admission
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    identity = admission.BindingIdentity(
        engine_id="magemin",
        model_id="ig",
        binding_revision="magemin-ig-r1",
        transport="subprocess",
    )
    provenance = {
        "binding_provenance_verifiable": True,
        "runtime_artifacts": {
            "magemin_selected_binary": {"sha256": "a" * 64},
        },
    }
    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
        identity_override=identity,
        provenance_override=provenance,
    )
    monkeypatch.setattr(
        admission,
        "selected_binding_identities",
        lambda _sim, *, artifact, provider_role=None: (
            (identity,) if artifact == "freeze_gate_curve" else ()
        ),
    )
    monkeypatch.setattr(
        admission,
        "selected_binding_provenance",
        lambda _identity, _sim: provenance,
    )


def _persistent_artifact_count(db_path: Path, artifact: str) -> int:
    if not db_path.exists():
        return 0
    with sqlite3.connect(db_path) as conn:
        table_exists = conn.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            (PT1_EQUILIBRIUM_TABLE,),
        ).fetchone()
        if table_exists is None:
            return 0
        return int(conn.execute(
            f"SELECT COUNT(*) FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE artifact = ?",
            (artifact,),
        ).fetchone()[0])


def _repair_notice_test_record() -> tuple[dict[str, str], dict[str, object]]:
    return (
        {
            "artifact": "freeze_gate_curve",
            "schema_version": "test",
            "tag": "notice-recapture",
            "namespace_id": "test:notice-recapture",
            "engine_chemistry_versions": {},
            "vapor_pressure_provider_selection": "test-vapor-provider",
            "sulfur_side": {},
            "model": {},
        },
        {"curve": {"status": "in_range", "tag": "notice-recapture"}},
    )


def _store_repair_notice_test_record(
    store: PT0DeterminismStore,
    *,
    notices: list[dict[str, str]],
) -> None:
    key, payload = _repair_notice_test_record()
    store._store("freeze_gate_curve", key, payload, repair_notices=notices)


def _replay_repair_notice_test_record(
    store: PT0DeterminismStore,
) -> tuple[dict[str, object], list[dict[str, str]]]:
    key, _payload = _repair_notice_test_record()
    sim = SimpleNamespace()
    entry = store._lookup("freeze_gate_curve", key, sim=sim)
    return entry, sim._reduced_real_repair_notices


class _CaptureDispatchKernel:
    def __init__(self) -> None:
        self.kwargs = None

    def dispatch(self, intent, **kwargs):
        self.kwargs = kwargs
        return IntentResult(intent=intent, status="ok", transition=None)


def test_json_ready_nonfinite_error_names_payload_path() -> None:
    with pytest.raises(PT0NonFinitePayload, match=r"\$\.outer\.inner\[0\]"):
        canonical_json_bytes({"outer": {"inner": [float("inf")]}})


def test_dispatch_only_quantizes_mre_melt_fo2_control_with_request() -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    raw_fO2_log = -7.123456789
    expected = store.quantized_controls(sim, fO2_log=raw_fO2_log)["fO2_log"]
    assert expected != raw_fO2_log
    kernel = _CaptureDispatchKernel()
    sim._chem_kernel = kernel

    sim._dispatch_only(
        ChemistryIntent.ELECTROLYSIS_STEP,
        control_inputs={
            "voltage_V": 1.0,
            "current_A": 10.0,
            "dt_hr": 1.0,
            "melt_fO2_log": raw_fO2_log,
        },
        fO2_log=raw_fO2_log,
        fe_redox_policy="kress91_live",
    )

    assert kernel.kwargs is not None
    assert kernel.kwargs["fO2_log"] == pytest.approx(expected)
    assert kernel.kwargs["control_inputs"]["melt_fO2_log"] == pytest.approx(
        expected
    )
    assert kernel.kwargs["fe_redox_policy"] == "kress91_live"


def test_dispatch_only_reanchors_redox_state_after_pt0_fO2_quantization() -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2)
    raw_reference = state.log_fO2_at(REDOX_STATE_REFERENCE_T_K)
    expected_reference = store.quantized_controls(
        sim,
        fO2_log=raw_reference,
    )["fO2_log"]
    kernel = _CaptureDispatchKernel()
    sim._chem_kernel = kernel

    sim._dispatch_only(
        ChemistryIntent.SILICATE_LIQUIDUS,
        control_inputs={},
        fO2_log=raw_reference,
        redox_state=state,
    )

    forwarded_state = kernel.kwargs["redox_state"]
    assert forwarded_state.log_fO2_at(REDOX_STATE_REFERENCE_T_K) == pytest.approx(
        expected_reference
    )
    assert forwarded_state.log_fO2_at(1900.0) == pytest.approx(
        state.log_fO2_at(1900.0) + expected_reference - raw_reference
    )


def test_pt0_supplied_finite_fo2_quantization_is_golden_neutral() -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)

    controls = store.quantized_controls(sim, fO2_log=-7.123456789)
    key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=-7.123456789,
        fe_redox_policy="intrinsic",
    )

    assert controls["fO2_log"] == -7.123
    assert key["controls"]["log_fO2"] == -7.123


def test_control_quantization_default_production_key_is_byte_identical() -> None:
    key = _freeze_gate_key()
    key_hash = _key_hash_without_engine_chemistry_versions(key)
    fine_key = _freeze_gate_key(control_quantization=ControlQuantization.PRODUCTION)

    # 2026-07-04: rebaselined for #89 — the reduced-real production key now hashes
    # the FUNCTIONAL parsed content of setpoints/vapor_pressures (canonical JSON),
    # not raw file bytes, so doc-annotation/formatting edits no longer move it (the
    # over-broad digest flagged on 2026-07-03 is now fixed). Deterministic (byte-
    # identical across runs) and PRODUCTION==default still hold; golden-neutral
    # (runner outputs unchanged) — only this cache-identity hash moved.
    # 2026-07-06: rebaselined for the bug-hunt fix wave — the Na/K pure-Antoine
    # `source:` provenance strings in data/vapor_pressures.yaml were corrected from
    # the REF-002 compilation id to their primary ids (REF-041 Rodebush & Walters,
    # REF-042 Fiock & Rodebush). Parsed-content digest moves on those metadata
    # strings; verified the embedded formulas and every coefficient are unchanged.
    # Provenance-only cache-identity move, not a physics move.
    # 2026-07-07 (t-141 epoch): reduced-real key moves with the K standard-term
    # data digest; value matches the worker enumeration in golden-deltas.json
    # (the interim 62a416... reading in the refutation pass was the stale one).
    # 2026-07-12 combined-main rebaseline: the C6 window fold moves both the
    # parsed setpoints digest and recipe.py source-module digest. These are
    # cache-identity version moves; the production key was rerun after all
    # wave-09 folds landed.
    # 2026-07-12 control-audit contract fix: fO2-independent intents no longer
    # receive fO2_log in the dispatched request (CapabilityProfile.consumes_fO2
    # filtering at request construction), so the canonical replay payload — and
    # this key — legitimately moved. Determinism verified: byte-identical
    # across repeated canonical-environment runs. Reviewer-sandbox keys differ
    # (the documented reduced-real sandbox-drift class); the canonical
    # interpreter on main is the authority for this pin.
    # 2026-07-12 v0.6.0 gate: the t-172 token flip moved the serialized backend
    # identity ('stub' -> 'internal-analytical'), which is a cache-key input —
    # this IS the corpus_version-gated key migration the flip was deferred
    # for. Determinism re-proven by repeated canonical runs.
    # 2026-07-13 campaign epoch: 3089546 added the canonical EvalSpec cost
    # block, then bbf0134 moved the functional setpoints/vapor-pressure digests
    # (Cr stage-2 geometry, strict alpha default, and pO2 reference). Final
    # move: the em-dash->ASCII '--' fix in data/feedstocks.yaml (latin1 guard,
    # push-regression cluster C) changed the feedstock data digest, an EvalSpec
    # identity input, so this digest-based production key advances once more.
    # Two in-repo runs produced this identical key; cross-process determinism holds.
    # 2026-07-14 t-194 Cr grounding: the functional vapor-pressure data digest
    # moves because Cr gains its cited tier-1 evaporation_alpha block. Key
    # schema and quantization are unchanged; value captured by full-suite run.
    # 2026-07-14 t-194 Mn grounding: the parsed Mn alpha block advances only the
    # functional data digest; replay schema and control quantization are unchanged.
    # 2026-07-18 outward mol projection completeness: PT0 now projects every
    # live ledger account before canonicalizing provider overrides, so the
    # source-module identity advances without changing quantization tolerances.
    # 2026-08-05 batch data fold (1a1ab47, 7e6bebc, d1b4f5d): the parsed
    # carrier/P catalogs and MC-1 feedstock payloads are deliberate key inputs.
    # Two in-process evaluations and the cross-process test pin determinism.
    # 2026-10-31 b-929: Studio-2 canonical bytes after gate replay identity
    # began embedding the owner freeze-gate key. The key now binds the submitted
    # post-inert composition and inert membership, plus water/formula identity.
    # The chemistry-version map is asserted separately; this pin keeps the
    # exact-request fields stable across the deliberate cache-epoch addition.
    assert key_hash == "4cee08747e68f2c46df68ef2fbbe4b5141cd1395c9345d8315daa83305d5a2df"
    backend_engine = key["namespace_id"].partition(":")[0]
    assert key["engine_chemistry_versions"] == {
        backend_engine: rrd.ENGINE_CHEMISTRY_VERSION[backend_engine]
    }
    assert canonical_json_bytes(fine_key) == canonical_json_bytes(key)
    assert _key_hash_without_engine_chemistry_versions(fine_key) == key_hash


def test_control_quantization_tiers_produce_distinct_key_hashes() -> None:
    hashes = {
        name: _key_hash(
            _freeze_gate_key(control_quantization=ControlQuantization.from_name(name))
        )
        for name in ("xx_coarse", "coarse", "fine")
    }

    assert len(set(hashes.values())) == 3
    assert ControlQuantization.from_name("XX-COARSE") == (
        ControlQuantization.from_name("xx_coarse")
    )


def test_control_quantization_is_session_scoped_not_module_global() -> None:
    coarse = PT0DeterminismStore(
        "capture",
        control_quantization=ControlQuantization.from_name("coarse"),
    )
    fine = PT0DeterminismStore(
        "capture",
        control_quantization=ControlQuantization.from_name("fine"),
    )
    coarse_sim = _build_pt0_sim(coarse)
    fine_sim = _build_pt0_sim(fine)

    assert coarse.quantized_controls(coarse_sim, fO2_log=-7.123456789) == {
        "temperature_C": pytest.approx(24.85),
        "pressure_bar": 0.0,
        "fO2_log": -7.12,
    }
    assert fine.quantized_controls(fine_sim, fO2_log=-7.123456789) == {
        "temperature_C": pytest.approx(25.0),
        "pressure_bar": 0.0,
        "fO2_log": -7.123,
    }


class _CountingSilicateEquilibriumProvider(ChemistryProvider):
    name = "alphamelts-write-through-test"

    def __init__(
        self,
        *,
        fail_live: bool = False,
        provider_id: str | None = None,
        engine_version: str = "alphamelts-authentic-test",
    ) -> None:
        self.calls = 0
        self.fail_live = fail_live
        self.provider_id = provider_id or "alphamelts-diagnostic"
        self.engine_version = engine_version

    def capability_profile(self) -> CapabilityProfile:
        intents = frozenset({ChemistryIntent.SILICATE_EQUILIBRIUM})
        return CapabilityProfile(
            provider_id=self.provider_id,
            intents=intents,
            is_authoritative_for=intents,
            declared_accounts=frozenset({"process.cleaned_melt"}),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        self.calls += 1
        if self.fail_live:
            raise AssertionError(
                "PT-2 cached AlphaMELTS run attempted live dispatch"
            )
        return IntentResult(
            intent=ChemistryIntent.SILICATE_EQUILIBRIUM,
            status="ok",
            transition=None,
            diagnostic={
                "phases_present": ("liquid",),
                "phase_masses_kg": {"liquid": 1.2345},
                "phase_modes_wt_pct": {"liquid": 100.0},
                "liquid_fraction": 1.0,
                "liquid_composition_wt_pct": {
                    "SiO2": 45.0,
                    "Al2O3": 15.0,
                    "FeO": 10.0,
                    "MgO": 10.0,
                    "CaO": 10.0,
                    "Na2O": 5.0,
                    "K2O": 5.0,
                },
                "fO2_log": request.fO2_log,
                "fe_redox_policy": request.fe_redox_policy,
                "mode": "equilibrate",
                "engine_version": self.engine_version,
                "backend_status": "ok",
            },
        )

    def _engine_version(self) -> str:
        return self.engine_version


def _run_authoritative_alphamelts_equilibrium(
    store: PT0DeterminismStore | None,
    provider: _CountingSilicateEquilibriumProvider,
    *,
    allow_internal_analytical_fallback: bool = True,
):
    sim = _build_pt0_sim(store)
    class AlphaMELTSBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS

        def is_available(self) -> bool:
            return True

        def get_engine_version(self) -> str:
            return provider.engine_version

    sim.backend = AlphaMELTSBackend()
    if not allow_internal_analytical_fallback:
        sim._backend_allows_internal_analytical_fallback = lambda: False

    def fail_backend_equilibrate(*_args, **_kwargs):
        raise AssertionError(
            "authoritative SILICATE_EQUILIBRIUM used backend.equilibrate"
        )

    sim.backend.equilibrate = fail_backend_equilibrate
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    return sim._get_equilibrium()


def test_pt2_alphamelts_diagnostic_no_store_bypasses_ledger_guard() -> None:
    provider = _CountingSilicateEquilibriumProvider()

    result = _run_authoritative_alphamelts_equilibrium(
        None,
        provider,
        allow_internal_analytical_fallback=False,
    )

    assert provider.calls == 1
    assert result.status == "ok"
    assert result.ledger_transition is None
    assert result.phase_masses_kg == {"liquid": 1.2345}
    assert (
        result.alphamelts_diagnostics["engine_version"]
        == "alphamelts-authentic-test"
    )


def test_pt2_db_path_none_keeps_write_through_inert() -> None:
    store = PT0DeterminismStore("capture", db_path=None)
    sim = _build_pt0_sim(store)

    assert store.persistent_path is None
    assert store.persistent_store is None
    assert store.write_through_enabled is False
    assert store.cached_equilibrium(sim) is None
    assert store.summary()["persistent_store"] is None


def test_malformed_receipt_identity_keeps_pt0_live_fill_cache_ineligible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator import engine_binding_admission as admission
    from simulator.engine_binding_admission import (
        BindingIdentity,
        binding_admission_run_notice,
    )

    identity = BindingIdentity(
        engine_id="synthetic-fake",
        model_id="fixture-model-v1",
        binding_revision="synthetic-r1",
        transport="subprocess",
    )
    receipt_path = admission.binding_receipt_path()
    receipt = json.loads(receipt_path.read_text())
    receipt["entries"][0]["identity"] = None
    receipt_path.write_text(json.dumps(receipt))
    monkeypatch.setattr(
        admission,
        "binding_identity_for_backend",
        lambda _backend: identity,
    )

    store = PT0DeterminismStore("capture", db_path=tmp_path / "malformed.db")
    sim = _build_pt0_sim(store)

    assert store.cached_equilibrium(sim) is None
    notice = binding_admission_run_notice(sim)
    assert notice is not None
    assert notice["notices"][0]["reason"] == "receipt invalid"


def _run_capped_c2a(
    store: PT0DeterminismStore,
    *,
    max_hours: int = 1,
    disable_live: bool = False,
) -> dict:
    sim = _build_pt0_sim(store, real_provider=True)
    if disable_live:
        _disable_live_providers(sim)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    snapshots = []
    for _ in range(max_hours):
        snapshots.append(sim.step())
    return _capped_trace(sim, store, snapshots)


def _run_capped_c2a_with_equilibrium_counter(
    store: PT0DeterminismStore,
    *,
    max_hours: int = 1,
    fail_live: bool = False,
) -> tuple[dict, int]:
    sim = _build_pt0_sim(store)
    sim.backend.is_available = lambda: True
    freeze_curve = {
        "source": "unit-test",
        "status": "ok",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            _classified_gate_curve_for_test(sim, freeze_curve)
        )
    )
    original_equilibrate = sim.backend.equilibrate
    calls = 0

    def counted_equilibrate(*args, **kwargs):
        nonlocal calls
        calls += 1
        if fail_live:
            raise AssertionError(
                "PT-2 cached live run attempted backend.equilibrate"
            )
        return original_equilibrate(*args, **kwargs)

    sim.backend.equilibrate = counted_equilibrate
    sim.backend.find_liquidus_solidus = lambda **_kwargs: SimpleNamespace(
        status="ok",
        solidus_T_C=1000.0,
        liquidus_T_C=1300.0,
    )
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    snapshots = []
    for _ in range(max_hours):
        snapshots.append(sim.step())
    return _capped_trace(sim, store, snapshots), calls


def _classified_gate_curve_for_test(sim: Any, curve: dict[str, Any]) -> dict[str, Any]:
    outcome = rrd.gate_curve_provider_outcome_for_status("ok")
    rrd.record_gate_curve_provider_outcome(sim, outcome)
    return dict(curve)


def _capped_trace(sim, store: PT0DeterminismStore, snapshots: list) -> dict:
    snapshot = snapshots[-1]
    curves = [
        entry["payload"]["curve"]
        for entry in store.entries.values()
        if entry["artifact"] == "freeze_gate_curve"
    ]
    liquid_fraction_path = []
    if curves:
        liquid_fraction_path = list(curves[0]["path"])
    return {
        "campaign_hours": float(sim.melt.campaign_hour),
        "temperature_C": float(snapshot.temperature_C),
        "mass_balance_error_pct": float(snapshot.mass_balance_error_pct),
        "products": sim.product_ledger(),
        "liquid_fraction_path": liquid_fraction_path,
        "snapshot_count": len(snapshots),
    }


def _disable_live_providers(sim) -> None:
    def disabled(*_args, **_kwargs):
        raise AssertionError("PT-0 replay attempted a live provider call")

    sim.backend.equilibrate = disabled
    sim.backend.find_liquidus_solidus = disabled
    sim._register_freeze_gate_liquid_fraction_providers()
    provider = sim._chem_registry.fallback_for(ChemistryIntent.GATE_LIQUID_FRACTION)
    if provider is not None:
        provider.dispatch = disabled


def _freeze_gate_key(
    *,
    control_quantization: ControlQuantization | None = None,
) -> dict:
    store = PT0DeterminismStore(
        "capture",
        control_quantization=control_quantization,
    )
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    return canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        fe_redox_policy="intrinsic",
        control_quantization=control_quantization,
    )


def _silicate_equilibrium_key(
    provider: _CountingSilicateEquilibriumProvider,
) -> dict:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    class AlphaMELTSBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS

        _model = getattr(provider, "_test_model", "MELTSv1.0.2")
        _mode = getattr(provider, "_test_mode", "subprocess")

        def is_available(self):
            return True

    typed_backend = AlphaMELTSBackend()
    sim.backend = typed_backend
    provider._backend = typed_backend
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    return store._equilibrium_key(sim)


def _pt0_equilibrium_capture_context(
    store: PT0DeterminismStore,
) -> tuple[Any, EquilibriumResult]:
    class AlphaMELTSBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS

        def get_engine_version(self) -> str:
            return "non-stub-test"

    provider = _CountingSilicateEquilibriumProvider(
        provider_id="alphamelts-diagnostic",
        engine_version="alpha-v1",
    )
    sim = _build_pt0_sim(store)
    sim.backend = AlphaMELTSBackend()
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    result = EquilibriumResult(
        temperature_C=float(sim.melt.temperature_C),
        pressure_bar=float(sim.melt.p_total_mbar) / 1000.0,
        phases_present=["liquid"],
        phase_masses_kg={"liquid": 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={"SiO2": 45.0, "FeO": 10.0},
        vapor_pressures_Pa={"SiO": 1.0},
        vapor_pressures_source={"SiO": "test"},
        fO2_log=sim._compute_intrinsic_melt_fO2(),
    )
    return sim, result


def _consumer_activity_alias_groups() -> tuple[tuple[str, tuple[str, ...]], ...]:
    from engines.alphamelts.domain import (
        MELTS_LIQUID_OXIDE_ENDMEMBERS,
        _OXIDE_ALIASES,
        canonical_melt_activity_species_name,
    )

    bases = set(_OXIDE_ALIASES) | set(_OXIDE_ALIASES.values())
    bases.update(MELTS_LIQUID_OXIDE_ENDMEMBERS)
    groups: dict[str, set[str]] = {}
    for base in bases:
        for label in (
            base,
            f"{base}_Liq",
            f"a({base})",
            f"activity({base})",
            f"a({base}_Liq)",
        ):
            identity = canonical_melt_activity_species_name(label)
            if identity is not None:
                groups.setdefault(identity, set()).add(label)

    return tuple(
        (identity, tuple(sorted(labels)))
        for identity, labels in sorted(groups.items())
    )


_ALPHA_ACTIVITY_PRODUCER_CASES = (
    ("suffix_first", {"SiO2_Liq": 0.6, "SiO2": 0.4}),
    ("canonical_first", {"SiO2": 0.4, "SiO2_Liq": 0.6}),
    ("wrapped_first", {"a(SiO2)": 0.6, "SiO2": 0.4}),
    ("zero_then_positive", {"SiO2_Liq": 0.0, "SiO2": 0.4}),
    ("positive_then_zero", {"SiO2": 0.4, "SiO2_Liq": 0.0}),
    ("all_zero", {"SiO2_Liq": 0.0, "SiO2": 0.0}),
    ("empty", {}),
    ("water_aliases", {"H2O_Liq": 0.6, "H2O": 0.4}),
    ("water_single", {"H2O": 0.4}),
)


def _production_cell_from_recorded_alphamelts_result(
    result: EquilibriumResult,
    *,
    temperature_K: float,
) -> object:
    """Run the production result-to-cell scorer extraction on a fixture result."""
    from simulator.diagnostic_helpers.binary_pot_battery import (
        BinaryPot,
        EngineHandle,
        Po2Request,
        _equilibrate_cell_uncached,
    )

    class RecordedBackend:
        def equilibrate(self, **_kwargs: object) -> EquilibriumResult:
            return result

    handle = EngineHandle(
        name="alphamelts",
        backend=RecordedBackend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    pot = BinaryPot(
        pot_id="recorded-alphamelts-activity",
        kato_1993_table4_system=None,
        why="Run the real result-to-cell extraction on a recorded result.",
        composition_wt_pct={"SiO2": 100.0},
    )
    return _equilibrate_cell_uncached(
        handle,
        pot,
        temperature_K=temperature_K,
        po2=Po2Request(mode="engine_default", po2_bar=None),
        isolated=False,
        _cache_engine_call=False,
    )


_ALPHA_ACTIVITY_PRODUCER_PATHS = (
    "melt_oxide_activities",
    "activities_table_lower",
    "activities_table",
    "gamma_times_x",
    "phase_activity_fields",
    "chemical_potentials",
    "subprocess_activity_table",
)


def _produce_alphamelts_result_from_reported_map(
    backend: object,
    producer_path: str,
    raw_activities: Mapping[str, float],
    *,
    temperature_C: float,
    pressure_bar: float,
    fO2_log: float,
    liquid_composition_wt_pct: Mapping[str, float],
) -> EquilibriumResult:
    """Pass a reported map through one actual AlphaMELTS producer parser."""
    import math

    from simulator.physical_constants import (
        CELSIUS_TO_KELVIN_OFFSET,
        GAS_CONSTANT,
    )

    run_result: dict[str, object] = {
        "Conditions": {"mass": 100.0},
        "liquid1": dict(liquid_composition_wt_pct),
        "liquid1_prop": {"mass": 100.0},
    }
    if producer_path == "melt_oxide_activities":
        run_result[producer_path] = raw_activities
    elif producer_path == "activities_table_lower":
        run_result["activities"] = {"liquid1": raw_activities}
    elif producer_path == "activities_table":
        run_result["Activities"] = {"liquid1": raw_activities}
    elif producer_path == "gamma_times_x":
        run_result["activity_coefficients"] = raw_activities
    elif producer_path == "phase_activity_fields":
        run_result["liquid1_prop"].update(
            {f"{label}_activity": value for label, value in raw_activities.items()}
        )
    elif producer_path == "chemical_potentials":
        temperature_K = temperature_C + CELSIUS_TO_KELVIN_OFFSET
        run_result["chemical_potentials"] = {
            label: (
                GAS_CONSTANT * temperature_K * math.log(value)
                if value > 0.0
                else float("-inf")
            )
            for label, value in raw_activities.items()
        }
        run_result["pure_chemical_potentials"] = {
            label: 0.0 for label in raw_activities
        }
    elif producer_path == "subprocess_activity_table":
        from tests.test_alphamelts_backend import _parse_subprocess_fixture

        activity_table = ""
        if raw_activities:
            activity_table = (
                "Liquid activities:\n"
                + " ".join(raw_activities)
                + "\n"
                + " ".join(str(value) for value in raw_activities.values())
                + "\n"
            )
        return _parse_subprocess_fixture(
            backend,
            f"""
<> Stable phase assemblage achieved.
Initial alphaMELTS calculation at: P {pressure_bar:.6f} (bars), T {temperature_C:.6f} (C)
liquid: SiO2 Al2O3 FeO Na2O
100.0 g 50.0 15.0 10.0 5.0
Melt fraction = 1.0
{activity_table}
""",
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            total_input_kg=1.0,
            fO2_log=fO2_log,
        )
    else:
        raise AssertionError(f"unknown activity producer: {producer_path}")

    return backend._parse_petthermotools_result(
        (run_result, {}),
        temperature_C=temperature_C,
        pressure_bar=pressure_bar,
        fO2_log=fO2_log,
        comp_wt=dict(liquid_composition_wt_pct),
        total_input_kg=1.0,
    )


@pytest.mark.parametrize(
    "producer_path",
    _ALPHA_ACTIVITY_PRODUCER_PATHS,
)
@pytest.mark.parametrize(
    ("activity_case", "raw_activities"),
    _ALPHA_ACTIVITY_PRODUCER_CASES,
    ids=[case[0] for case in _ALPHA_ACTIVITY_PRODUCER_CASES],
)
def test_activity_alias_precedence_survives_all_producers_and_replays(
    tmp_path: Path,
    producer_path: str,
    activity_case: str,
    raw_activities: dict[str, float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EquilibrateCell,
        extract_reported_quantities,
        reported_activity_coefficients,
    )
    from simulator.battery.score import _component_wt, match_reported_species
    from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
    from simulator import engine_cache

    db_path = tmp_path / (
        f"activity-alias-replay-{producer_path}-{activity_case}.sqlite"
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, _ = _pt0_equilibrium_capture_context(capture)
    backend = AlphaMELTSBackend()
    temperature_C = float(sim.melt.temperature_C)
    pressure_bar = float(sim.melt.p_total_mbar) / 1000.0
    fO2_log = sim._compute_intrinsic_melt_fO2()
    liquid_composition = {"SiO2": 100.0}
    live = _produce_alphamelts_result_from_reported_map(
        backend,
        producer_path,
        raw_activities,
        temperature_C=temperature_C,
        pressure_bar=pressure_bar,
        fO2_log=fO2_log,
        liquid_composition_wt_pct=liquid_composition,
    )

    from engines.alphamelts.domain import (
        _canonical_oxide_activity_projection,
        canonical_melt_oxide_activity_name,
    )

    expected_activity_map, _conflicts, _invalid = (
        _canonical_oxide_activity_projection(
            raw_activities,
            include_liquid_endmembers=True,
            include_unrecognized=True,
        )
    )
    if producer_path == "gamma_times_x":
        expected_activity_map = {
            name: value
            for name, value in expected_activity_map.items()
            if name != "H2O"
        }
    assert live.activity_coefficients == pytest.approx(expected_activity_map)
    raw_provenance = live.diagnostics.get("diagnostic_reported_activities", {})
    expected_raw_provenance = (
        {
            name: value
            for name, value in raw_activities.items()
            if value > 0.0
            and canonical_melt_oxide_activity_name(name) == "SiO2"
        }
        if producer_path == "gamma_times_x"
        else {
            name: value
            for name, value in raw_activities.items()
            if value > 0.0
        }
    )
    assert raw_provenance == pytest.approx(
        expected_raw_provenance
    )
    expected_gammas = (
        expected_activity_map if producer_path == "gamma_times_x" else {}
    )
    assert reported_activity_coefficients(live) == pytest.approx(
        expected_gammas
    )

    def result_scorer_view(value: EquilibriumResult) -> tuple[object, ...]:
        activities, _pressures, _invalid = extract_reported_quantities(value)
        gammas = reported_activity_coefficients(value)
        phase_map = (
            dict(value.phase_compositions.get("liquid", {}))
            or dict(value.liquid_composition_wt_pct or {})
        )
        return (
            match_reported_species("SiO2", activities, oxide_activity=True),
            match_reported_species("SiO2", gammas, oxide_activity=True),
            _component_wt(
                "SiO2", phase_map, oxide=True, phase="liquid"
            ),
        )

    def cell_scorer_view(value: EquilibrateCell) -> tuple[object, ...]:
        return (
            match_reported_species(
                "SiO2", value.melt_activities, oxide_activity=True
            ),
            match_reported_species(
                "SiO2", value.melt_activity_coefficients, oxide_activity=True
            ),
            _component_wt(
                "SiO2",
                value.liquid_composition_wt_pct,
                oxide=True,
                phase="liquid",
            ),
        )

    live_scorer_view = result_scorer_view(live)

    compact = EquilibriumResult.from_hot(
        live.to_engine_cache_value(engine_id="alphamelts"),
        engine_id="alphamelts",
    )
    assert compact.activity_coefficients == live.activity_coefficients
    assert reported_activity_coefficients(compact) == pytest.approx(
        expected_gammas
    )
    assert result_scorer_view(compact) == live_scorer_view
    cell = _production_cell_from_recorded_alphamelts_result(
        live,
        temperature_K=live.temperature_C + CELSIUS_TO_KELVIN_OFFSET,
    )
    compact_cell = EquilibrateCell.from_engine_cache_value(
        cell.to_engine_cache_value()
    )
    assert compact_cell.melt_activities == live.activity_coefficients
    assert compact_cell.melt_activity_coefficients == pytest.approx(
        expected_gammas
    )
    assert cell_scorer_view(cell) == live_scorer_view
    assert cell_scorer_view(compact_cell) == live_scorer_view
    json_cell = EquilibrateCell.from_cache_payload(cell.to_cache_payload())
    assert cell_scorer_view(json_cell) == live_scorer_view

    monkeypatch.setenv(
        "REGOLITH_ENGINE_CACHE",
        str(tmp_path / "activity-engine-cache.sqlite"),
    )
    monkeypatch.setenv("REGOLITH_ENGINE_CACHE_BOX", "laptop")
    sqlite_request = {
        "composition": {"SiO2": float(len(activity_case) + 1)},
        "native_activity_formula": "SiO2",
    }
    engine_cache._MEMORY_CACHE.clear()
    engine_cache.cached_engine_call(
        "alphamelts", sqlite_request, cell.to_hot
    )
    engine_cache._MEMORY_CACHE.clear()
    sqlite_hot = engine_cache.cached_engine_call(
        "alphamelts",
        sqlite_request,
        lambda: pytest.fail("engine-cache SQLite hit should not solve again"),
    )
    sqlite_cell = EquilibrateCell.from_hot(sqlite_hot)
    assert cell_scorer_view(sqlite_cell) == live_scorer_view

    capture.capture_equilibrium(sim, live)
    assert capture.capture_sequence
    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim, _ = _pt0_equilibrium_capture_context(replay)
    replayed = replay.replay_equilibrium(replay_sim)

    assert replayed.activity_coefficients == live.activity_coefficients
    assert reported_activity_coefficients(replayed) == pytest.approx(
        expected_gammas
    )
    assert result_scorer_view(replayed) == live_scorer_view
    assert replayed.diagnostics.get("diagnostic_reported_activities", {}) == pytest.approx(
        expected_raw_provenance
    )


@pytest.mark.parametrize(
    "producer_path",
    _ALPHA_ACTIVITY_PRODUCER_PATHS,
)
@pytest.mark.parametrize(
    ("canonical_name", "aliases"),
    _consumer_activity_alias_groups(),
    ids=[group[0] for group in _consumer_activity_alias_groups()],
)
def test_activity_alias_value_resolution_property_survives_all_serializers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    producer_path: str,
    canonical_name: str,
    aliases: tuple[str, ...],
) -> None:
    from engines.alphamelts.domain import (
        canonical_melt_oxide_activity_name,
        canonical_melt_activity_species_name,
        melts_endmember_to_parent_oxide_activity,
    )
    from simulator import engine_cache
    from simulator.battery.score import _component_wt, match_reported_species
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EquilibrateCell,
        extract_reported_quantities,
        reported_activity_coefficients,
    )
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    preferred_aliases = (
        canonical_name,
        f"{canonical_name}_Liq",
        f"a({canonical_name})",
    )
    selected_aliases = tuple(alias for alias in preferred_aliases if alias in aliases)
    if len(selected_aliases) < 3:
        selected_aliases += tuple(
            alias for alias in aliases if alias not in selected_aliases
        )[: 3 - len(selected_aliases)]
    assert len(selected_aliases) == 3
    canonical_alias, liquid_alias, wrapped_alias = selected_aliases
    cases = [
        ("canonical-first", {canonical_alias: 0.4, liquid_alias: 0.6}),
        ("suffix-first", {liquid_alias: 0.6, canonical_alias: 0.4}),
        ("zero-first", {liquid_alias: 0.0, canonical_alias: 0.4}),
        ("zero-last", {canonical_alias: 0.4, liquid_alias: 0.0}),
        ("nan-first", {wrapped_alias: float("nan"), canonical_alias: 0.4}),
        ("negative-first", {wrapped_alias: -0.2, canonical_alias: 0.4}),
        ("nan-last", {canonical_alias: 0.4, wrapped_alias: float("nan")}),
        ("negative-last", {canonical_alias: 0.4, wrapped_alias: -0.2}),
        ("all-zero", {liquid_alias: 0.0, canonical_alias: 0.0}),
        ("empty", {}),
        (
            "gamma_x_zero_from_zero_mole_fraction",
            {liquid_alias: 0.6, canonical_alias: 0.4},
        ),
        (
            "triple-first",
            {wrapped_alias: 0.6, liquid_alias: 0.5, canonical_alias: 0.4},
        ),
        (
            "triple-last",
            {canonical_alias: 0.4, liquid_alias: 0.5, wrapped_alias: 0.6},
        ),
    ]
    if canonical_name == "H2O":
        cases.append(("water-single", {canonical_alias: 0.4}))

    db_path = tmp_path / f"activity-alias-{canonical_name}.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    replay = PT0DeterminismStore("replay", db_path=db_path)
    sim, _ = _pt0_equilibrium_capture_context(capture)
    replay_sim, _ = _pt0_equilibrium_capture_context(replay)
    backend = AlphaMELTSBackend()
    start_temperature_C = float(sim.melt.temperature_C)
    target_oxide = canonical_melt_oxide_activity_name(canonical_name)
    liquid_composition = (
        {target_oxide: 100.0}
        if target_oxide is not None
        else {"SiO2": 100.0}
    )
    monkeypatch.setenv(
        "REGOLITH_ENGINE_CACHE",
        str(tmp_path / f"activity-gamma-{canonical_name}.sqlite"),
    )
    monkeypatch.setenv("REGOLITH_ENGINE_CACHE_BOX", "laptop")
    case_views: dict[str, tuple[object, ...]] = {}

    def consume_activity(values: Mapping[str, float]) -> tuple[str, object]:
        value, reason = melts_endmember_to_parent_oxide_activity(
            values, canonical_name
        )
        return ("matched", value) if value is not None else ("refused", reason)

    def consume_gamma(values: Mapping[str, float]) -> tuple[str, object]:
        match = match_reported_species(
            canonical_name, values, oxide_activity=True
        )
        return ("matched", match[1]) if match is not None else (
            "refused", "species_unmatched"
        )

    def result_view(value: EquilibriumResult) -> tuple[object, ...]:
        activities, _pressures, _invalid = extract_reported_quantities(value)
        gammas = reported_activity_coefficients(value)
        phase_map = (
            dict(value.phase_compositions.get("liquid", {}))
            or dict(value.liquid_composition_wt_pct or {})
        )
        return (
            consume_activity(activities),
            consume_gamma(gammas),
            _component_wt("SiO2", phase_map, oxide=True, phase="liquid"),
        )

    def cell_view(value: EquilibrateCell) -> tuple[object, ...]:
        return (
            consume_activity(value.melt_activities),
            consume_gamma(value.melt_activity_coefficients),
            _component_wt(
                "SiO2",
                value.liquid_composition_wt_pct,
                oxide=True,
                phase="liquid",
            ),
        )

    for index, (case_id, raw) in enumerate(cases, start=1):
        temperature_C = start_temperature_C + index * 0.1
        sim.melt.temperature_C = temperature_C
        replay_sim.melt.temperature_C = temperature_C
        pressure_bar = float(sim.melt.p_total_mbar) / 1000.0
        fO2_log = sim._compute_intrinsic_melt_fO2()
        first_qualifying_value = None
        for name, value in raw.items():
            if canonical_melt_activity_species_name(name) != canonical_name:
                continue
            if (
                isinstance(value, (int, float))
                and math.isfinite(value)
                and value > 0.0
            ):
                first_qualifying_value = float(value)
                break
        activity_value = first_qualifying_value
        if producer_path == "gamma_times_x" and (
            target_oxide is None
            or case_id == "gamma_x_zero_from_zero_mole_fraction"
        ):
            activity_value = None
        expected_map = (
            {} if activity_value is None else {canonical_name: activity_value}
        )
        expected_gamma_map = (
            {canonical_name: first_qualifying_value}
            if producer_path == "gamma_times_x"
            and target_oxide is not None
            and first_qualifying_value is not None
            else {}
        )
        expected_activity = (
            consume_activity(expected_map)
            if expected_map
            else consume_activity({})
        )
        expected_gamma = consume_gamma(expected_gamma_map)
        case_liquid_composition = liquid_composition
        if (
            producer_path == "gamma_times_x"
            and target_oxide is not None
            and case_id == "gamma_x_zero_from_zero_mole_fraction"
        ):
            background_oxide = "Al2O3" if target_oxide != "Al2O3" else "SiO2"
            case_liquid_composition = {
                target_oxide: 0.0,
                background_oxide: 100.0,
            }
        live = _produce_alphamelts_result_from_reported_map(
            backend,
            producer_path,
            raw,
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            liquid_composition_wt_pct=case_liquid_composition,
        )
        live_view = result_view(live)
        case_views[case_id] = live_view
        assert live.activity_coefficients == pytest.approx(expected_map)
        assert reported_activity_coefficients(live) == pytest.approx(
            expected_gamma_map
        )
        if producer_path == "gamma_times_x" and expected_gamma_map:
            assert live.diagnostics.get(
                "reported_activity_coefficients", {}
            ) == pytest.approx(expected_gamma_map)
            assert live.diagnostics.get(
                "diagnostic_reported_activity_coefficients", {}
            ) == pytest.approx(
                {
                    name: value
                    for name, value in raw.items()
                    if isinstance(value, (int, float))
                    and math.isfinite(value)
                    and value > 0.0
                    and canonical_melt_oxide_activity_name(name) == target_oxide
                }
            )
        assert live_view[0][0] == expected_activity[0]
        if expected_activity[0] == "matched":
            assert live_view[0][1] == pytest.approx(expected_activity[1])
        else:
            assert live_view[0][1] == expected_activity[1]
        assert live_view[1][0] == expected_gamma[0]
        if expected_gamma[0] == "matched":
            assert live_view[1][1] == pytest.approx(expected_gamma[1])
        else:
            assert live_view[1][1] == expected_gamma[1]

        compact_result = EquilibriumResult.from_hot(
            live.to_engine_cache_value(engine_id="alphamelts"),
            engine_id="alphamelts",
        )
        assert result_view(compact_result) == live_view

        cell = _production_cell_from_recorded_alphamelts_result(
            live,
            temperature_K=temperature_C + 273.15,
        )
        assert cell_view(cell) == live_view
        json_cell = EquilibrateCell.from_cache_payload(cell.to_cache_payload())
        assert cell_view(json_cell) == live_view

        sqlite_request = {
            "composition": {"SiO2": float(index)},
            "native_activity_formula": canonical_name,
        }
        engine_cache._MEMORY_CACHE.clear()
        engine_cache.cached_engine_call("alphamelts", sqlite_request, cell.to_hot)
        engine_cache._MEMORY_CACHE.clear()
        sqlite_hot = engine_cache.cached_engine_call(
            "alphamelts",
            sqlite_request,
            lambda: pytest.fail("engine-cache SQLite hit should not solve again"),
        )
        sqlite_cell = EquilibrateCell.from_hot(sqlite_hot)
        assert cell_view(sqlite_cell) == live_view

        capture.capture_equilibrium(sim, live)
        replayed = replay.replay_equilibrium(replay_sim)
        assert result_view(replayed) == live_view

    assert case_views["all-zero"] == case_views["empty"]
    if canonical_name == "H2O" and producer_path != "gamma_times_x":
        assert case_views["water-single"][0][0] == "matched"
        assert case_views["water-single"][0][1] == pytest.approx(0.4)


def test_gamma_times_x_zero_metadata_does_not_admit_cell_activity() -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import (
        extract_reported_quantities,
    )

    result = SimpleNamespace(
        activity_coefficients={"SiO2": 0.0},
        diagnostics={
            "backend_name": "alphamelts",
            "diagnostic_activity_source": (
                "activity_coefficients_times_oxide_mole_fraction"
            ),
        },
        vapor_pressures_Pa={},
    )
    activities, _pressures, _invalid = extract_reported_quantities(result)
    assert activities == {}


def _alphamelts_silicate_equilibrium_key(
    *,
    model: str = "MELTSv1.0.2",
    mode: str = "subprocess",
    engine_version: str = "alphamelts-authentic-test",
) -> dict:
    provider = _CountingSilicateEquilibriumProvider(
        provider_id="alphamelts-diagnostic",
        engine_version=engine_version,
    )
    provider._test_model = model
    provider._test_mode = mode
    return _silicate_equilibrium_key(provider)


def _key_hash(key: dict) -> str:
    return hashlib.sha256(canonical_json_bytes(key)).hexdigest()


def _key_hash_without_engine_chemistry_versions(key: dict) -> str:
    request = copy.deepcopy(key)
    request.pop("engine_chemistry_versions", None)
    return _key_hash(request)


def _physics_bucket_hash(key: dict) -> str:
    return _key_hash(canonical_physics_bucket_key_from_replay_key(key))


def _physics_ladder_hash(key: dict, rung_tag: str) -> str:
    return _key_hash(rrd.canonical_physics_ladder_bucket_key_from_replay_key(key, rung_tag))


def test_interpolation_diagnostics_do_not_enter_replay_key() -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    fO2_log = sim._compute_intrinsic_melt_fO2()
    before = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=fO2_log,
        fe_redox_policy="intrinsic",
    )

    sim.reduced_real_cache = {
        "interpolation_uncertainty_ranked_table_drain": {
            "schema_version": "interpolation_uncertainty_ranked_tables.v1",
            "selected": [{"point_id": "a", "uncertainty": {"large": "blob"}}],
        }
    }
    sim._last_backend_diagnostics = {
        "interpolation_feasibility_verdict": {
            "schema_version": "interpolation_feasibility_verdict.v1",
            "verdict": "indeterminate",
        }
    }
    after = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=fO2_log,
        fe_redox_policy="intrinsic",
    )

    assert after == before
    assert b"interpolation_uncertainty" not in canonical_json_bytes(after)
    assert b"interpolation_feasibility" not in canonical_json_bytes(after)


def test_alphamelts_provider_key_partitions_mode_not_engine_version() -> None:
    base = _alphamelts_silicate_equilibrium_key()
    thermoengine = _alphamelts_silicate_equilibrium_key(mode="thermoengine")
    next_engine = _alphamelts_silicate_equilibrium_key(
        engine_version="alphamelts-authentic-test-2"
    )

    with pytest.raises(ValueError, match="no verified ALPHAMELTS_CALC_MODE"):
        _alphamelts_silicate_equilibrium_key(model="pMELTS")

    assert base["model"] == {
        "model": "MELTSv1.0.2",
        "mode": "subprocess",
        "magemin_database": None,
    }
    # Studio-2 canonical bytes at 35c987e96 after the equilibrium key was
    # narrowed to the submitted inert-filtered composition and its formulas.
    # The chemistry-version map is separately pinned to its single owner below.
    assert _key_hash_without_engine_chemistry_versions(base) == (
        "79d74e79f9f00d458f048acbcd1da25f19cad645d0d0efc8f060cba22dd9373d"
    )
    assert base["engine_chemistry_versions"]["alphamelts"] == (
        rrd.ENGINE_CHEMISTRY_VERSION["alphamelts"]
    )
    assert thermoengine["model"]["mode"] == "thermoengine"
    assert "engine_version" not in next_engine["model"]
    assert _key_hash_without_engine_chemistry_versions(base) != (
        _key_hash_without_engine_chemistry_versions(thermoengine)
    )
    assert _key_hash_without_engine_chemistry_versions(base) == (
        _key_hash_without_engine_chemistry_versions(next_engine)
    )


def test_pt1_replay_indexes_expire_when_a_producer_chemistry_version_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    composite_versions = rrd._pt1_engine_chemistry_versions(
        "alphamelts:equilibrium-composite",
        artifact="equilibrium_post_record",
        vapor_provider_id="builtin-vapor-pressure",
        non_backend_producers=("builtin-vapor-pressure", "openimcc"),
    )
    assert composite_versions == {
        "alphamelts": rrd.ENGINE_CHEMISTRY_VERSION["alphamelts"],
        "internal-analytical": rrd.ENGINE_CHEMISTRY_VERSION[
            "internal-analytical"
        ],
        "openimcc": rrd.ENGINE_CHEMISTRY_VERSION["openimcc"],
    }
    assert rrd._pt1_engine_chemistry_versions(
        "internal-analytical:equilibrium-composite",
        artifact="equilibrium_post_record",
        vapor_provider_id="builtin-vapor-pressure",
        non_backend_producers=("sulfsat",),
    ) == {
        "internal-analytical": rrd.ENGINE_CHEMISTRY_VERSION[
            "internal-analytical"
        ],
    }

    db_path = tmp_path / "producer-chemistry-version.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    before = capture._equilibrium_key(sim)
    before_bucket = canonical_physics_bucket_key_from_replay_key(before)
    before_ladder = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        before,
        "h40",
    )
    previous_version = before["engine_chemistry_versions"]["alphamelts"]
    assert previous_version == rrd.ENGINE_CHEMISTRY_VERSION["alphamelts"]
    capture._store(
        "equilibrium_post_record",
        before,
        rrd.equilibrium_payload(sim, result),
    )

    monkeypatch.setitem(
        rrd.ENGINE_CHEMISTRY_VERSION,
        "alphamelts",
        previous_version + 1,
    )
    after = capture._equilibrium_key(sim)
    after_bucket = canonical_physics_bucket_key_from_replay_key(after)
    after_ladder = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        after,
        "h40",
    )

    assert after["engine_chemistry_versions"]["alphamelts"] == (
        previous_version + 1
    )
    assert after != before
    assert after_bucket["physics_bucket"]["engine_chemistry_versions"] != (
        before_bucket["physics_bucket"]["engine_chemistry_versions"]
    )
    assert after_bucket["replay_scope"]["engine_chemistry_versions"] != (
        before_bucket["replay_scope"]["engine_chemistry_versions"]
    )
    assert after_ladder != before_ladder
    assert not rrd.replay_dependency_vectors_match(after, before)
    legacy_row_key = copy.deepcopy(before)
    legacy_row_key.pop("engine_chemistry_versions")
    assert not rrd.replay_dependency_vectors_match(after, legacy_row_key)
    replay = PT0DeterminismStore("replay", db_path=db_path)
    assert replay._lookup_optional(
        "equilibrium_post_record",
        after,
        physics_bucket_key=after_bucket,
    ) is None


def test_pt1_chemistry_versions_reject_unknown_producer() -> None:
    with pytest.raises(rrd.PT1UnknownChemistryProducer, match="unregistered"):
        rrd._pt1_engine_chemistry_versions(
            "unregistered:equilibrium",
            artifact="freeze_gate_curve",
            vapor_provider_id=None,
            non_backend_producers=(),
        )


def test_equilibrium_key_tracks_inert_and_refuses_cross_replay() -> None:
    capture = PT0DeterminismStore("capture")
    sodium_sim, result = _pt0_equilibrium_capture_context(capture)
    sodium_sim.inventory.inert_melt_components_kg.clear()
    sodium_sim.inventory.inert_melt_components_kg["Na2O"] = 1.0
    sodium_key = capture._equilibrium_key(sodium_sim)
    capture._store(
        "equilibrium_post_record",
        sodium_key,
        rrd.equilibrium_payload(sodium_sim, result),
        repair_notices=(),
    )

    replay = capture._clone_for_context("replay", persistent_cache=False)
    silica_sim, _ = _pt0_equilibrium_capture_context(replay)
    silica_sim.inventory.inert_melt_components_kg.clear()
    silica_sim.inventory.inert_melt_components_kg["SiO2"] = 1.0
    silica_key = replay._equilibrium_key(silica_sim)

    assert sodium_key != silica_key
    replay._authorize_cached_real_replay = lambda *args, **kwargs: None
    with pytest.raises(PT0CacheMiss):
        replay.replay_equilibrium(silica_sim)


def test_equilibrium_key_ignores_absent_species_formula_changes() -> None:
    from simulator.accounting.formulas import SpeciesFormula

    store = PT0DeterminismStore("capture")
    sim, _result = _pt0_equilibrium_capture_context(store)
    cleaned_mol = sim.atom_ledger.project_account_mol("process.cleaned_melt")
    assert float(cleaned_mol.get("CoO", 0.0)) <= 0.0
    baseline_key = store._equilibrium_key(sim)
    formula_species = {
        species for species, _elements in baseline_key["submitted_formula_identity"]
    }
    assert "SiO2" in formula_species
    assert "CoO" not in formula_species

    sim.species_formula_registry = dict(sim.species_formula_registry)
    sim.species_formula_registry["CoO"] = SpeciesFormula.from_atoms(
        "CoO",
        {"Co": 1, "O": 2},
    )

    assert store._equilibrium_key(sim) == baseline_key

    sim.species_formula_registry["SiO2"] = SpeciesFormula.from_atoms(
        "SiO2",
        {"Si": 1, "O": 1},
    )
    assert store._equilibrium_key(sim) != baseline_key


def test_equilibrium_key_uses_submitted_amount_when_inert_amount_changes() -> None:
    from simulator.accounting.ledger import AtomLedger

    store = PT0DeterminismStore("capture")
    first, _first_result = _pt0_equilibrium_capture_context(store)
    second, _second_result = _pt0_equilibrium_capture_context(store)
    cleaned_account = "process.cleaned_melt"

    for sim, na2o_mol in ((first, 1.0), (second, 2.0)):
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            cleaned_account,
            {"SiO2": 1.0, "FeO": 2.0, "Na2O": na2o_mol},
            source="b-929 inert amount identity",
            material_origin="feedstock",
        )
        sim.atom_ledger = ledger
        sim.inventory.inert_melt_components_kg.clear()
        sim.inventory.inert_melt_components_kg["Na2O"] = (
            ledger.project_account_kg(cleaned_account)["Na2O"]
        )

    first_na2o_kg = first.atom_ledger.project_account_kg(
        cleaned_account
    )["Na2O"]
    second_na2o_kg = second.atom_ledger.project_account_kg(
        cleaned_account
    )["Na2O"]

    first_mol = first.atom_ledger.project_account_mol(cleaned_account)
    second_mol = second.atom_ledger.project_account_mol(cleaned_account)
    first_payload = first._silicate_provider_melt_inputs(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        first_mol,
    )
    second_payload = second._silicate_provider_melt_inputs(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        second_mol,
    )
    assert first_payload == second_payload
    assert first_na2o_kg != second_na2o_kg
    assert store._equilibrium_key(first) == store._equilibrium_key(second)


def test_gate_replay_key_uses_pt0_quantized_pressure_for_provider_identity() -> None:
    def key_at(pressure_bar: float) -> dict[str, Any]:
        store = PT0DeterminismStore("capture")
        sim = _build_pt0_sim(store)
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        sim.melt.p_total_mbar = pressure_bar * 1000.0
        return canonical_replay_key(
            sim,
            artifact="freeze_gate_curve",
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            fO2_log=-9.0,
            fe_redox_policy="intrinsic",
            control_quantization=store._control_quantization,
        )

    lower = key_at(0.014999)
    upper = key_at(0.015001)

    assert (
        lower["controls"]["pressure_bar"]
        == upper["controls"]["pressure_bar"]
    )
    assert lower["freeze_gate_cache_key"] == upper["freeze_gate_cache_key"]
    assert lower == upper


def test_gate_replay_key_uses_pt0_quantized_fO2_for_provider_identity() -> None:
    def key_at(fO2_log: float) -> dict[str, Any]:
        store = PT0DeterminismStore("capture")
        sim = _build_pt0_sim(store)
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        return canonical_replay_key(
            sim,
            artifact="freeze_gate_curve",
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            fO2_log=fO2_log,
            fe_redox_policy="intrinsic",
            control_quantization=store._control_quantization,
        )

    lower = key_at(-9.500001)
    upper = key_at(-9.499999)

    assert lower["controls"]["log_fO2"] == upper["controls"]["log_fO2"]
    assert lower["freeze_gate_cache_key"] == upper["freeze_gate_cache_key"]
    assert lower == upper


def _thermoengine_pt0_identity(model: str) -> tuple[dict, dict]:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)

    class ThermoEngineBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.THERMOENGINE
        _model = model
        _mode = None

        def is_available(self) -> bool:
            return True

    backend = ThermoEngineBackend()
    provider = AlphaMELTSProvider(backend=backend)
    sim.backend = backend
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )

    key = store._equilibrium_key(sim)
    authority = rrd._equilibrium_record_authority(
        sim,
        ChemistryIntent.SILICATE_EQUILIBRIUM,
    )

    return key, authority


def _alphamelts_pt0_identity(
    model: str,
    *,
    mode: str = "subprocess",
) -> tuple[dict, dict]:
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    backend = AlphaMELTSBackend(model_name=model)
    backend._mode = mode
    if mode == "python_api":
        backend._python_api_model = resolve_alphamelts_python_api_model(model)
    provider = AlphaMELTSProvider(backend=backend)
    sim.backend = backend
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )

    key = store._equilibrium_key(sim)
    authority = rrd._equilibrium_record_authority(
        sim,
        ChemistryIntent.SILICATE_EQUILIBRIUM,
    )
    return key, authority


def test_blank_alphamelts_subprocess_model_resolves_to_default():
    key, authority = _alphamelts_pt0_identity("")

    assert key["model"]["model"] == DEFAULT_ALPHAMELTS_MODEL
    assert authority["provider"]["model"] == DEFAULT_ALPHAMELTS_MODEL


def test_explicit_default_alphamelts_subprocess_model_is_in_pt0_identity():
    key, authority = _alphamelts_pt0_identity(DEFAULT_ALPHAMELTS_MODEL)

    assert key["model"]["model"] == DEFAULT_ALPHAMELTS_MODEL
    assert authority["provider"]["model"] == DEFAULT_ALPHAMELTS_MODEL


def test_blank_and_explicit_default_alphamelts_identity_match_field_by_field():
    blank_key, blank_authority = _alphamelts_pt0_identity("")
    explicit_key, explicit_authority = _alphamelts_pt0_identity(
        DEFAULT_ALPHAMELTS_MODEL
    )

    assert blank_key == explicit_key
    assert blank_authority == explicit_authority

    blank_non_model_key = copy.deepcopy(blank_key)
    explicit_non_model_key = copy.deepcopy(explicit_key)
    del blank_non_model_key["model"]["model"]
    del explicit_non_model_key["model"]["model"]
    assert blank_non_model_key == explicit_non_model_key

    blank_non_model_provider = dict(blank_authority["provider"])
    explicit_non_model_provider = dict(explicit_authority["provider"])
    del blank_non_model_provider["model"]
    del explicit_non_model_provider["model"]
    assert blank_non_model_provider == explicit_non_model_provider


@pytest.mark.parametrize(
    ("model", "expected_identity"),
    [
        ("", "alphamelts-diagnostic"),
        (DEFAULT_ALPHAMELTS_MODEL, DEFAULT_ALPHAMELTS_MODEL),
        ("pMELTS", "pMELTS"),
    ],
)
def test_python_api_identity_pins_current_model_and_provider_fields(
    model: str,
    expected_identity: str,
) -> None:
    key, authority = _alphamelts_pt0_identity(model, mode="python_api")

    assert key["model"] == {
        "model": expected_identity,
        "mode": "python_api",
        "magemin_database": None,
    }
    assert authority["provider"]["resolved_provider_id"] == (
        "alphamelts-diagnostic"
    )
    assert authority["provider"]["model"] == expected_identity


@pytest.mark.parametrize(
    ("model", "expected_hash"),
    [
        (None, "aba38d237aa4c4e57ce0b1d4331e646e5f224e7baa349354b085aacff441637e"),
        ("", "20a65e05d5acf3303c5ac794dc455d45359c34f61602ddd7e10ecb5b06b6ce76"),
        (DEFAULT_ALPHAMELTS_MODEL, "250646f69b23a91fe5d1f0904fdeab2f206432e6f28f9472bff84ee032b54cb3"),
        ("pMELTS", "7b50ed0b4168c94d12ca1ae38e7a64b2e049942f16757765ea359ad52106eef1"),
        ("MELTSv1.1.0", "238d7c7582835a6d4983861344fbc8fa8cc05dbdb96c45eec242f58f5b83614d"),
        ("MELTSv1.2.0", "70ed32461ba7e9755beb1e95a34b356837e7ae09f3090b1ca150a08f4e39b273"),
    ],
)
def test_python_api_accepted_replay_key_hashes_include_provider_input_identity(
    model: str | None,
    expected_hash: str,
) -> None:
    # Studio-2 exact-request hashes at 35c987e96; chemistry versions have
    # separate assertions because they now form an additional cache-key field.
    key, _authority = _alphamelts_pt0_identity(model, mode="python_api")

    actual_hash = _key_hash_without_engine_chemistry_versions(key)
    assert actual_hash == expected_hash
    assert key["engine_chemistry_versions"]["alphamelts"] == (
        rrd.ENGINE_CHEMISTRY_VERSION["alphamelts"]
    )


@pytest.mark.parametrize(
    ("model", "expected_hash"),
    [
        (None, "70082de80468f7c4239446ac453e340ccc53c58e7f06d30ed4340a97abf9dae1"),
        ("", "f2804f1dfd4bcb2835d0ab1e33a8b3f2ba2fced471d81ce21cbafe03de3da88c"),
        (DEFAULT_ALPHAMELTS_MODEL, "f2804f1dfd4bcb2835d0ab1e33a8b3f2ba2fced471d81ce21cbafe03de3da88c"),
        ("pMELTS", "bba92d10ca74b54a58eb5457558079a5c5ce4e196bac55dbeab2937ecf2afd97"),
        ("MELTSv1.1.0", "4a6ccd886a196e09ad376cb783b9c689d5210e5d5e797409355dccd13e8cdfb5"),
        ("MELTSv1.2.0", "771a9c502a0e0b789ca0f2fc1ccb95015cfcf7015d972777a6469adf02a9611f"),
    ],
)
def test_cached_real_python_api_replay_key_hashes_include_provider_input_identity(
    tmp_path: Path,
    model: str | None,
    expected_hash: str,
) -> None:
    from simulator.backends import CachedRealBackend, normalize_cached_real_config

    config = normalize_cached_real_config(
        {
            "db_path": str(tmp_path / "identity.db"),
            "miss_policy": "fail-loud",
            "authorized_backend_name": "alphamelts",
            "authorized_mode": "python_api",
            "authorized_model": model,
        }
    )
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(None)
    sim.backend = CachedRealBackend(config=config)
    sim._chem_registry._authoritative.pop(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        None,
    )

    key = store._equilibrium_key(sim)
    actual_hash = _key_hash_without_engine_chemistry_versions(key)

    # Studio-2 exact-request hashes at 35c987e96 after identity was narrowed to
    # submitted provider inputs. Chemistry versions have a separate assertion.
    # The cached-real fixture has no PT-0 store,
    # while the live fixture uses fine PT-0 quantization; their submitted oxide
    # values differ by a few last-place digits, so those replay identities must
    # differ even though their backend model fields match.
    assert actual_hash == expected_hash
    assert key["engine_chemistry_versions"]["alphamelts"] == (
        rrd.ENGINE_CHEMISTRY_VERSION["alphamelts"]
    )
    if model is None:
        live_key, _authority = _alphamelts_pt0_identity(
            model,
            mode="python_api",
        )
        assert key["model"] == live_key["model"]
        assert key["composition_mol_fraction"] != (
            live_key["composition_mol_fraction"]
        )
        payload = {"authority": _alphamelts_record_authority()}
        store._store("equilibrium_post_record", live_key, payload)
        with pytest.raises(PT0CacheMiss):
            store._lookup("equilibrium_post_record", key)


def test_blank_thermoengine_model_resolves_to_default_in_pt0_identity() -> None:
    key, authority = _thermoengine_pt0_identity("")

    assert key["model"]["model"] == "MELTSv1.0.2"
    assert authority["provider"]["model"] == "MELTSv1.0.2"


@pytest.mark.parametrize("model", ["MELTSv1.0.2", "pMELTS"])
def test_nonblank_thermoengine_model_passes_through_pt0_identity(model: str) -> None:
    key, authority = _thermoengine_pt0_identity(model)

    assert key["model"]["model"] == model
    assert authority["provider"]["model"] == model


def test_blank_and_explicit_default_thermoengine_identity_are_equal() -> None:
    blank_key, blank_authority = _thermoengine_pt0_identity("")
    explicit_key, explicit_authority = _thermoengine_pt0_identity("MELTSv1.0.2")

    assert blank_key == explicit_key
    assert blank_authority == explicit_authority


def test_non_alphamelts_magemin_shadow_key_identity_stays_byte_identical() -> None:
    key = _freeze_gate_key()

    assert key["namespace_id"] == "magemin:freeze-gate-curve"
    assert "provider_selection" not in key
    assert key["model"] == {
        "model": "magemin-shadow",
        "mode": "subprocess",
        "magemin_database": None,
    }
    # No engine_version key is folded into the non-alphamelts model identity (the exact dicts
    # above assert that — the BH-055/056 folding is alphamelts-only). The FULL-key byte-identity
    # of this same _freeze_gate_key() is anchored by the sibling
    # test_control_quantization_default_production_key_is_byte_identical hash pin; we do NOT
    # duplicate that hardcoded hash here (it rebaselines on legitimate data/corpus moves, and a
    # stale second copy would spuriously re-break this test).
    assert "engine_version" not in key["model"]
    assert "engine_version" not in key
    assert "total_submitted_amount_kg" not in key


def test_amount_is_present_only_for_extensive_alphamelts_composite() -> None:
    extensive = _alphamelts_silicate_equilibrium_key()
    intensive_magemin = _freeze_gate_key()

    assert extensive["namespace_id"] == "alphamelts:equilibrium-composite"
    assert extensive["total_submitted_amount_kg"] > 0.0
    assert intensive_magemin["namespace_id"] == "magemin:freeze-gate-curve"
    assert "total_submitted_amount_kg" not in intensive_magemin


def test_magemin_database_identity_splits_intensive_gate_keys() -> None:
    def key_for(database: str) -> dict:
        store = PT0DeterminismStore("capture")
        sim = _build_pt0_sim(store)
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        sim._register_freeze_gate_liquid_fraction_providers()
        provider = sim._chem_registry.fallback_for(
            ChemistryIntent.GATE_LIQUID_FRACTION
        )
        provider._backend = SimpleNamespace(_database=database)
        return canonical_replay_key(
            sim,
            artifact="freeze_gate_curve",
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            fO2_log=sim._compute_intrinsic_melt_fO2(),
            fe_redox_policy="intrinsic",
        )

    ig = key_for("ig")
    igad = key_for("igad")

    assert ig["model"]["magemin_database"] == "ig"
    assert igad["model"]["magemin_database"] == "igad"
    assert _key_hash(ig) != _key_hash(igad)


def test_silicate_dispatch_excludes_explicit_inert_species_from_mol_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = _build_pt0_sim(PT0DeterminismStore("capture"))
    from simulator.accounting.ledger import AtomLedger

    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        "process.cleaned_melt",
        {"SiO2": 1.0, "FeO": 2.0, "Na2O": 4.0},
        source="b-929 dispatch identity pin",
        material_origin="feedstock",
    )
    sim.atom_ledger = ledger
    sim.inventory.inert_melt_components_kg.clear()
    sim.inventory.inert_melt_components_kg["Na2O"] = 1.0
    observed: dict[str, Any] = {}

    class CapturingKernel:
        def dispatch(self, _intent, **kwargs):
            observed.update(kwargs)
            return None

    monkeypatch.setattr(sim, "_require_chem_kernel", lambda: CapturingKernel())
    sim._dispatch_only(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        control_inputs={},
        fO2_log=-9.0,
    )

    submitted_mol = observed["account_mol_overrides"]["process.cleaned_melt"]
    # Literal values captured from the base 952e7730f dispatch path: PT-0
    # canonicalizes the whole ledger before excluding inert Na2O.
    assert submitted_mol == {
        "FeO": 1.9999700000000002,
        "SiO2": 1.00002,
    }
    assert "Na2O" not in submitted_mol


def test_current_magemin_and_internal_analytical_replay_key_bytes() -> None:
    # Studio-2 exact-request bytes at 35c987e96 before PT-1 began embedding
    # engine chemistry owner versions. Full key pins below cover the new map.
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim._register_freeze_gate_liquid_fraction_providers()
    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    provider._backend = MAGEMinBackend()
    provider._backend._database = "ig"
    magemin_key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        fe_redox_policy="intrinsic",
    )
    assert magemin_key["engine_chemistry_versions"]["magemin"] == (
        rrd.ENGINE_CHEMISTRY_VERSION["magemin"]
    )
    magemin_bytes = canonical_json_bytes(magemin_key)
    assert len(magemin_bytes) == 1322
    assert hashlib.sha256(magemin_bytes).hexdigest() == (
        "e21e8a8395198f266fd2e8df18808aae65ebf1cb2fc915d11cac4a6a7c4249c5"
    )

    generic_store = PT0DeterminismStore("capture")
    generic_sim = _build_pt0_sim(generic_store)
    generic_key = generic_store._equilibrium_key(generic_sim)
    assert generic_key["engine_chemistry_versions"]["internal-analytical"] == (
        rrd.ENGINE_CHEMISTRY_VERSION["internal-analytical"]
    )
    generic_bytes = canonical_json_bytes(generic_key)
    assert generic_key["namespace_id"] == "internal-analytical:equilibrium-composite"
    assert len(generic_bytes) == 1741
    assert hashlib.sha256(generic_bytes).hexdigest() == (
        "8a1b2f385ace29c63dd8781c3c993b6a4a238eca8365d23d7a489d60b3e62f44"
    )


def test_gate_replay_key_uses_freeze_gate_provider_input_identity() -> None:
    from simulator.accounting.formulas import SpeciesFormula
    from simulator.evaporation import _FREEZE_GATE_COMPOSITION_SPECIES

    class AlphaMELTSKeyBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS
        _model = "MELTSv1.0.2"
        _mode = "subprocess"

        def is_available(self):
            return True

    def build_sim():
        sim = _build_pt0_sim(PT0DeterminismStore("capture"))
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        return sim

    def gate_key(sim):
        return canonical_replay_key(
            sim,
            artifact="freeze_gate_curve",
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            fO2_log=-9.0,
            fe_redox_policy="intrinsic",
        )

    def legacy_identity(key):
        return {
            name: value
            for name, value in key.items()
            if name != "freeze_gate_cache_key"
        }

    inert_sim = build_sim()
    cleaned_before = inert_sim.atom_ledger.project_account_mol(
        "process.cleaned_melt"
    )
    inert_sim.inventory.inert_melt_components_kg.clear()
    inert_sim.inventory.inert_melt_components_kg["Na2O"] = 1.0
    sodium_inert_key = gate_key(inert_sim)
    assert gate_key(inert_sim) == sodium_inert_key

    inert_sim.inventory.inert_melt_components_kg.clear()
    inert_sim.inventory.inert_melt_components_kg["SiO2"] = 1.0
    silica_inert_key = gate_key(inert_sim)
    assert inert_sim.atom_ledger.project_account_mol(
        "process.cleaned_melt"
    ) == cleaned_before
    assert legacy_identity(sodium_inert_key) != legacy_identity(
        silica_inert_key
    )
    assert sodium_inert_key != silica_inert_key
    assert (
        sodium_inert_key["freeze_gate_cache_key"]
        != silica_inert_key["freeze_gate_cache_key"]
    )
    legacy_sim = build_sim()
    legacy_sim.inventory.inert_melt_components_kg.clear()
    legacy_key = legacy_identity(gate_key(legacy_sim))
    legacy_store = PT0DeterminismStore("capture")
    legacy_store._store(
        "freeze_gate_curve",
        legacy_key,
        {
            "curve": {
                "source": "gate_liquid_fraction:legacy",
                "status": "in_range",
                "solidus_T_C": 1000.0,
                "liquidus_T_C": 1200.0,
            }
        },
        repair_notices=(),
    )
    legacy_replay = legacy_store._clone_for_context(
        "replay",
        persistent_cache=False,
    )
    legacy_replay._authorize_cached_real_replay = lambda *args, **kwargs: None
    replay_sim = build_sim()
    replay_sim.inventory.inert_melt_components_kg.clear()
    replay_sim.inventory.inert_melt_components_kg["Na2O"] = 1.0
    assert legacy_identity(gate_key(replay_sim)) != legacy_key
    with pytest.raises(PT0CacheMiss):
        legacy_replay.replay_gate_curve(replay_sim, fO2_log=-9.0)

    current_store = PT0DeterminismStore("capture")
    sodium_curve = {
        "source": "gate_liquid_fraction:test-sodium-inert",
        "solidus_T_C": 1000.0,
        "liquidus_T_C": 1200.0,
    }
    current_store._store(
        "freeze_gate_curve",
        sodium_inert_key,
        {"curve": sodium_curve},
        repair_notices=(),
    )
    current_replay = current_store._clone_for_context(
        "replay",
        persistent_cache=False,
    )
    current_replay._authorize_cached_real_replay = lambda *args, **kwargs: None
    silica_replay_sim = build_sim()
    silica_replay_sim.inventory.inert_melt_components_kg.clear()
    silica_replay_sim.inventory.inert_melt_components_kg["SiO2"] = 1.0
    assert legacy_identity(gate_key(silica_replay_sim)) != legacy_identity(
        sodium_inert_key
    )
    with pytest.raises(PT0CacheMiss):
        current_replay.replay_gate_curve(
            silica_replay_sim,
            fO2_log=-9.0,
        )
    assert len(current_replay.misses) == 1

    water_sim = build_sim()
    water_sim._chem_registry = None
    water_sim._register_freeze_gate_liquid_fraction_providers = lambda: None
    water_sim.backend = AlphaMELTSKeyBackend()
    dry_key = gate_key(water_sim)
    cleaned_mol = water_sim.atom_ledger.project_account_mol(
        "process.cleaned_melt"
    )
    oxide_total_mol = sum(
        float(cleaned_mol.get(species, 0.0))
        for species in _FREEZE_GATE_COMPOSITION_SPECIES
    )
    water_sim.atom_ledger.load_external_mol(
        "process.cleaned_melt",
        {"H2O": oxide_total_mol * 0.004 / 100.0},
        source="b-929 replay key water identity",
        material_origin="feedstock",
    )
    wet_key = gate_key(water_sim)
    assert wet_key != dry_key
    assert wet_key["freeze_gate_cache_key"] != dry_key["freeze_gate_cache_key"]

    formula_sim = build_sim()
    formula_sim._chem_registry = None
    formula_sim._register_freeze_gate_liquid_fraction_providers = lambda: None
    formula_sim.backend = None
    baseline_formula_key = gate_key(formula_sim)
    formula_sim.species_formula_registry = dict(
        formula_sim.species_formula_registry
    )
    formula_sim.species_formula_registry["SiO2"] = (
        SpeciesFormula.from_atoms("SiO2", {"Si": 1, "O": 1})
    )
    changed_formula_key = gate_key(formula_sim)
    assert changed_formula_key != baseline_formula_key
    assert (
        changed_formula_key["freeze_gate_cache_key"]
        != baseline_formula_key["freeze_gate_cache_key"]
    )


def test_magemin_shadow_fallback_under_alphamelts_config_excludes_engine_version(
    monkeypatch,
) -> None:
    # A magemin-shadow gate fallback can resolve UNDER an alphamelts-authorized cached-real
    # config (the real alphamelts backend is unavailable, so the gate falls back to the
    # magemin shadow). engine_version must NOT be folded into the shadow provider's cache key:
    # the shadow identity must not depend on the alphamelts binary version, else an alphamelts
    # version bump spuriously invalidates the magemin-shadow cache. Regression for the
    # BH-055/056 config-misclassification path — a RESOLVED non-alphamelts provider is not an
    # alphamelts key identity even when the authorized backend is alphamelts.
    sim = SimpleNamespace(backend=SimpleNamespace())
    monkeypatch.setattr(
        rrd,
        "_cached_real_config",
        lambda _sim: SimpleNamespace(authorized_backend_name="alphamelts"),
    )
    magemin_identity = {
        "resolved_provider_id": "magemin-shadow",
        "authoritative_provider_id": None,
    }
    # Even though the cached-real config authorizes alphamelts, the resolved shadow provider
    # is NOT an alphamelts key identity.
    assert rrd._is_alphamelts_key_identity(sim, magemin_identity) is False
    # ...so no engine_version is folded into its cache key.
    assert (
        rrd._cache_key_engine_version(
            sim,
            ChemistryIntent.GATE_LIQUID_FRACTION,
            provider_identity=magemin_identity,
            provider_role="fallback",
        )
        is None
    )


def test_failed_version_getter_is_typed_pt1_provenance() -> None:
    class BrokenVersionBackend:
        def get_engine_version(self) -> str:
            raise RuntimeError("version unavailable")

    provenance = json.loads(
        rrd._backend_version_for_key(BrokenVersionBackend())
    )

    assert provenance == {
        "tag": "unknown",
        "value": None,
        "reason": "version getter failed: RuntimeError",
    }


def _c3a_ladder_key(
    label: str,
    *,
    feo_fraction: float,
    temperature_K: float,
) -> dict:
    key = _silicate_equilibrium_key(
        _CountingSilicateEquilibriumProvider(
            provider_id="alphamelts-diagnostic-cache-c3a",
            engine_version="alpha-v1",
        )
    )
    key["backend"] = {
        "backend_name": "AlphaMELTSBackend",
        "backend_class": "simulator.melt_backend.alphamelts.AlphaMELTSBackend",
        "backend_version": "alpha-v1",
    }
    key["composition_mol_fraction"] = [
        ["FeO", feo_fraction],
        ["SiO2", 1.0 - feo_fraction],
    ]
    key["controls"]["T_K"] = temperature_K
    return key


def _put_c3a_payload(db_path: Path, key: dict, label: str) -> None:
    payload = {
        "authority": _alphamelts_record_authority(),
        "equilibrium_result": {"status": "ok"},
        "label": label,
    }
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    rrd.PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=hashlib.sha256(key_bytes).hexdigest(),
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )


def _strict_vapor_key() -> dict:
    return {
        "namespace_id": "alphamelts:equilibrium-composite",
        "composition_mol_fraction": [["Na2O", 0.1], ["SiO2", 0.9]],
        "controls": {"T_K": 1473.15, "log_fO2": -8.0, "pressure_bar": 0.001},
        "redox": {"fe_redox_policy": "intrinsic", "fe_split": {}},
        "vapor_pressure_provider_selection": "builtin-vapor-pressure",
        "sulfur_side": {"S_input_ppm": 0.0, "stage0_inventory_digest": "test"},
        "model": {"model": "alphamelts-diagnostic", "mode": "AlphaMELTSProvider"},
    }


def _alphamelts_record_authority() -> dict:
    return {
        "schema": "reduced-real-authority-v1",
        "evidence_class": "melts",
        "backend_family": "alphamelts",
        "backend": {
            "backend_name": "AlphaMELTSBackend",
            "backend_class": "simulator.melt_backend.alphamelts.AlphaMELTSBackend",
        },
        "provider": {
            "resolved_provider_id": "alphamelts-diagnostic",
            "resolved_role": "authoritative",
            "authoritative_provider_id": "alphamelts-diagnostic",
            "fallback_provider_id": None,
        },
        "vapor_pressure": {
            "resolved_provider_id": "builtin-vapor-pressure",
            "resolved_role": "authoritative",
            "authoritative_provider_id": "builtin-vapor-pressure",
            "fallback_provider_id": None,
            "fallback_allowed": False,
        },
    }


def test_equilibrium_payload_hash_ignores_melt_regime_divergence_diagnostics():
    result = EquilibriumResult(
        temperature_C=1600.0,
        pressure_bar=1.0e-6,
        liquid_fraction=0.5,
    )
    base_diagnostic = {
        "status": "ok",
        "vapor_pressures_Pa": {"Na": 1.0},
    }
    base_sim = SimpleNamespace(
        _last_vapor_pressures_source={"Na": "builtin_authoritative"},
        _last_vapor_pressure_diagnostic=dict(base_diagnostic),
    )
    live_diagnostic = {
        **base_diagnostic,
        "melt_regime_predicate_divergences": [
            {
                "site": "core.vapor_pressure.no_liquid_phase",
                "effective_regime": "partial",
                "canonical_error": "liquid_fraction must be finite",
                "liquid_fraction_repr": "nan",
            }
        ],
        "future_melt_regime_divergences": [
            {"liquid_fraction": float("nan")},
        ],
    }
    diverged_sim = SimpleNamespace(
        _last_vapor_pressures_source={"Na": "builtin_authoritative"},
        _last_vapor_pressure_diagnostic=live_diagnostic,
    )

    base_payload = rrd.equilibrium_payload(base_sim, result)
    diverged_payload = rrd.equilibrium_payload(diverged_sim, result)

    assert canonical_json_bytes(diverged_payload) == canonical_json_bytes(
        base_payload
    )
    assert (
        "melt_regime_predicate_divergences"
        not in diverged_payload["last_vapor_pressure_diagnostic"]
    )
    assert (
        "future_melt_regime_divergences"
        not in diverged_payload["last_vapor_pressure_diagnostic"]
    )
    assert "melt_regime_predicate_divergences" in live_diagnostic
    assert "future_melt_regime_divergences" in live_diagnostic


def test_equilibrium_replay_restores_requested_fo2_not_printed_echo(
    tmp_path: Path,
):
    requested_fO2_log = -4.05594164298
    printed_echo_fO2_log = -4.056
    payload = {
        "equilibrium_result": {
            "temperature_C": 1526.85,
            "pressure_bar": 1.0,
            "fO2_log": printed_echo_fO2_log,
            "requested_fO2_log": requested_fO2_log,
            "printed_fO2_echo_log": printed_echo_fO2_log,
            "liquid_fraction": 1.0,
            "status": "ok",
        },
        "last_vapor_pressures_source": {},
        "last_vapor_pressure_diagnostic": {},
    }
    store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "requested-fo2-replay.sqlite",
    )
    store.last_cache_state = "cached_exact"
    sim = SimpleNamespace(
        melt=SimpleNamespace(
            fO2_log=-9.0,
            melt_fO2_log=-9.0,
        ),
    )

    replayed = store._equilibrium_from_payload(sim, payload)

    assert replayed.fO2_log == printed_echo_fO2_log
    assert replayed.requested_fO2_log == requested_fO2_log
    assert replayed.printed_fO2_echo_log == printed_echo_fO2_log
    assert sim.melt.fO2_log == requested_fO2_log
    assert sim.melt.melt_fO2_log == requested_fO2_log


def test_unset_alphamelts_fo2_fields_do_not_change_other_cache_payloads():
    result = EquilibriumResult(
        temperature_C=1600.0,
        pressure_bar=1.0e-6,
        liquid_fraction=0.5,
    )
    sim = SimpleNamespace(
        _last_vapor_pressures_source={},
        _last_vapor_pressure_diagnostic={},
    )

    payload = rrd.equilibrium_payload(sim, result)

    assert "requested_fO2_log" not in payload["equilibrium_result"]
    assert "printed_fO2_echo_log" not in payload["equilibrium_result"]


def test_equilibrium_envelope_is_cache_inert_and_attached_on_legacy_replay(
    tmp_path: Path,
):
    legacy_result = EquilibriumResult(
        temperature_C=1600.0,
        pressure_bar=1.0e-6,
        phase_assemblage_available=False,
        status="ok",
        diagnostics={"existing_diagnostic": "unchanged"},
    )
    instrumented_result = copy.deepcopy(legacy_result)
    expected_diagnostic = melt_extrapolation_diagnostic(
        1600.0 + 273.15,
        "MELTS-v1.0",
    )
    instrumented_result.diagnostics.update(expected_diagnostic)
    legacy_result.alphamelts_diagnostics = {"transport": "subprocess"}
    instrumented_result.alphamelts_diagnostics = {
        "transport": "subprocess",
        **expected_diagnostic,
    }
    legacy_sim = SimpleNamespace(
        _last_vapor_pressure_diagnostic={"backend_status": "ok"},
    )
    instrumented_sim = SimpleNamespace(
        _last_vapor_pressure_diagnostic={
            "backend_status": "ok",
            **expected_diagnostic,
        },
    )
    legacy_payload = rrd.equilibrium_payload(legacy_sim, legacy_result)
    instrumented_payload = rrd.equilibrium_payload(
        instrumented_sim,
        instrumented_result,
    )
    legacy_payload["authority"] = copy.deepcopy(_alphamelts_record_authority())
    instrumented_payload["authority"] = copy.deepcopy(
        _alphamelts_record_authority()
    )

    assert canonical_json_bytes(instrumented_payload) == canonical_json_bytes(
        legacy_payload
    )

    unchanged_key = {
        "namespace_id": "alphamelts:equilibrium-composite",
        "composition_mol_fraction": [["SiO2", 1.0]],
        "controls": {"T_K": 1873.15, "pressure_bar": 1.0e-6},
        "model": {},
        "vapor_pressure_provider_selection": {},
    }
    store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "h2-cache-inert.sqlite",
    )
    store._store("equilibrium_post_record", unchanged_key, legacy_payload)
    store._store("equilibrium_post_record", unchanged_key, instrumented_payload)

    replayed = rrd.equilibrium_from_payload(legacy_payload)
    assert {
        field: replayed.diagnostics[field]
        for field in expected_diagnostic
    } == expected_diagnostic
    assert {
        field: replayed.alphamelts_diagnostics[field]
        for field in expected_diagnostic
    } == expected_diagnostic

    partial_payload = copy.deepcopy(legacy_payload)
    partial_payload["alphamelts_diagnostics"] = {
        "melt_model_id": "MELTS-v1.0"
    }
    with pytest.raises(MeltEnvelopeValidationError, match="partial H2"):
        rrd.equilibrium_from_payload(partial_payload)


@pytest.mark.parametrize(
    "carrier",
    (
        "equilibrium_result.diagnostics",
        "last_vapor_pressure_diagnostic",
        "alphamelts_diagnostics",
    ),
)
def test_marker_only_melt_envelope_is_rejected_on_every_cache_carrier(
    carrier: str,
):
    result = EquilibriumResult(
        temperature_C=1600.0,
        pressure_bar=1.0e-6,
        phase_assemblage_available=False,
        status="ok",
        diagnostics={"existing_diagnostic": "unchanged"},
    )
    result.alphamelts_diagnostics = {"transport": "subprocess"}
    sim = SimpleNamespace(
        _last_vapor_pressure_diagnostic={"backend_status": "ok"},
    )
    marker = {"instrument_status": "status_bearing_non_authoritative"}
    if carrier == "equilibrium_result.diagnostics":
        result.diagnostics.update(marker)
    elif carrier == "last_vapor_pressure_diagnostic":
        sim._last_vapor_pressure_diagnostic.update(marker)
    else:
        result.alphamelts_diagnostics.update(marker)

    with pytest.raises(MeltEnvelopeValidationError, match="partial H2"):
        rrd.equilibrium_payload(sim, result)


@pytest.mark.parametrize(
    "carrier",
    (
        "equilibrium_result.diagnostics",
        "last_vapor_pressure_diagnostic",
        "alphamelts_diagnostics",
    ),
)
def test_marker_only_melt_envelope_is_rejected_before_replay_reconstruction(
    carrier: str,
):
    result = EquilibriumResult(
        temperature_C=1600.0,
        pressure_bar=1.0e-6,
        phase_assemblage_available=False,
        status="ok",
        diagnostics={"existing_diagnostic": "unchanged"},
    )
    sim = SimpleNamespace(
        _last_vapor_pressure_diagnostic={"backend_status": "ok"},
    )
    payload = rrd.equilibrium_payload(sim, result)
    payload["authority"] = copy.deepcopy(_alphamelts_record_authority())
    marker = {"instrument_status": "status_bearing_non_authoritative"}
    if carrier == "equilibrium_result.diagnostics":
        payload["equilibrium_result"]["diagnostics"] = marker
        replay = lambda: rrd.equilibrium_from_payload(payload)
    elif carrier == "last_vapor_pressure_diagnostic":
        payload["last_vapor_pressure_diagnostic"] = marker
        store = PT0DeterminismStore("capture")
        replay_sim = SimpleNamespace()
        replay = lambda: store._equilibrium_from_payload(replay_sim, payload)
    else:
        payload["alphamelts_diagnostics"] = marker
        replay = lambda: rrd.equilibrium_from_payload(payload)

    with pytest.raises(MeltEnvelopeValidationError, match="partial H2"):
        replay()


def test_strict_pt1_put_rejects_builtin_fallback_vapor_source(
    tmp_path: Path,
) -> None:
    key = _strict_vapor_key()
    payload = {
        "authority": _alphamelts_record_authority(),
        "equilibrium_result": {"status": "ok"},
        "last_vapor_pressures_source": {"Na": "builtin_fallback"},
    }
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    db_path = tmp_path / "strict-pt1.sqlite"
    store = rrd.PT1PersistentEquilibriumStore(db_path, strict_vapor_gate=True)

    with pytest.raises(GrindSourceGateError, match="builtin_fallback"):
        store.put(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=hashlib.sha256(key_bytes).hexdigest(),
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
        )

    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 0


def _lookup_c3a_payload(db_path: Path, key: dict) -> tuple[dict, PT0DeterminismStore]:
    store = PT0DeterminismStore("capture", db_path=db_path)
    payload = store._lookup_optional(
        "equilibrium_post_record",
        key,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(key),
    )
    assert payload is not None
    return payload, store


def test_pt1_physics_ladder_reemits_source_notices_and_approximation_notice(
    tmp_path: Path,
) -> None:
    query_key = _c3a_ladder_key(
        "query",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    source_key = _c3a_ladder_key(
        "source",
        feo_fraction=0.123444,
        temperature_K=1234.44,
    )
    db_path = tmp_path / "ladder-repair-notices.sqlite"
    _put_c3a_payload(db_path, source_key, "ladder-source")
    notice = {"kind": "ladder_repair", "field": "SiO2"}
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET repair_notices_json = ?",
            (canonical_json_bytes([notice]).decode("utf-8"),),
        )

    replay_sim = SimpleNamespace()
    store = PT0DeterminismStore("capture", db_path=db_path)
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query_key,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query_key),
        sim=replay_sim,
    )

    assert payload is not None
    assert replay_sim._reduced_real_repair_notices == [
        notice,
        {
            "kind": "reduced_real_cache_approximation",
            "cache_state": "cached_physics_bucket",
        },
    ]


def _real_magemin_available() -> bool:
    backend = MAGEMinBackend()
    backend.initialize({"python_bridge": "subprocess", "warm_worker": False})
    return backend.is_available()


def test_pt0_canonical_key_contains_required_identity_fields() -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)

    key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        fe_redox_policy="intrinsic",
    )

    assert key["composition_mol_fraction"]
    assert set(key["controls"]) == {
        "T_K", "log_fO2", "pressure_bar", "pO2_bar", "vapor_transport_pO2_bar"
    }
    assert "provider_selection" not in key
    assert "vapor_pressure_provider_selection" in key
    assert "inventory" in key["sulfur_side"]
    assert "sulfsat_package_version" not in key["sulfur_side"]
    assert "sulfsat_calibration_version" not in key["sulfur_side"]
    assert "code_version" not in key
    assert "corpus_version" not in key
    assert "engine_version" not in key
    assert "source_module_digest" not in key
    assert "data_digests" not in key


def test_pt0_gate_replay_separates_buffers_at_same_scalar_fO2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.engine_binding_admission import write_gate_curve_memo_record

    _select_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    scalar_fO2_log = -9.0
    state_a, state_b = _freeze_gate_redox_state_pair(
        distinct_buffers=True,
        monkeypatch=monkeypatch,
    )
    assert state_a.log_fO2_at(REDOX_STATE_REFERENCE_T_K) == pytest.approx(
        scalar_fO2_log
    )
    assert state_b.log_fO2_at(REDOX_STATE_REFERENCE_T_K) == pytest.approx(
        scalar_fO2_log
    )

    db_path = tmp_path / "pt1-redox-state.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = _build_pt0_sim(capture)
    capture_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(capture_sim)
    capture_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = scalar_fO2_log
    capture_sim.melt.oxygen_reservoir.reference_T_K = (
        REDOX_STATE_REFERENCE_T_K
    )
    capture_sim._sync_oxygen_reservoir_mirror()
    curve = {
        "source": "gate_liquid_fraction:fallback:magemin-shadow",
        "status": "ok",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
    }
    record = write_gate_curve_memo_record(
        capture_sim,
        curve,
        redox_state=state_a,
        provider_outcome=rrd.gate_curve_provider_outcome_for_status("ok"),
    )
    local_key = capture_sim._freeze_gate_cache_key(
        pressure_bar=float(capture_sim.melt.p_total_mbar) / 1000.0,
        fO2_log=capture_sim._freeze_gate_redox_key_fO2_log(
            fO2_log=scalar_fO2_log,
        ),
        redox_state=state_a,
    )
    capture_sim._freeze_gate_liquid_fraction_cache = {
        **record,
        "key": local_key,
    }
    capture.capture_gate_curve(
        capture_sim,
        fO2_log=scalar_fO2_log,
        curve=curve,
        redox_state=state_a,
    )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)
    replay_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = scalar_fO2_log
    replay_sim.melt.oxygen_reservoir.reference_T_K = (
        REDOX_STATE_REFERENCE_T_K
    )
    replay_sim._sync_oxygen_reservoir_mirror()

    same_state_curve = replay.replay_gate_curve(
        replay_sim,
        fO2_log=scalar_fO2_log,
        redox_state=state_a,
    )
    assert same_state_curve["source"] == curve["source"]
    assert same_state_curve["solidus_T_C"] == curve["solidus_T_C"]
    assert same_state_curve["liquidus_T_C"] == curve["liquidus_T_C"]

    with pytest.raises(PT0CacheMiss):
        replay.replay_gate_curve(
            replay_sim,
            fO2_log=scalar_fO2_log,
            redox_state=state_b,
        )


def test_physics_bucket_replay_scope_keeps_nonabsolute_redox_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scalar_fO2_log = -9.0
    state_a, state_b = _freeze_gate_redox_state_pair(
        distinct_buffers=True,
        monkeypatch=monkeypatch,
    )
    sim = _build_pt0_sim(None)
    keys = [
        canonical_replay_key(
            sim,
            artifact="freeze_gate_curve",
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            fO2_log=scalar_fO2_log,
            fe_redox_policy="intrinsic",
            redox_state=state,
        )
        for state in (state_a, state_b)
    ]
    buckets = [
        canonical_physics_bucket_key_from_replay_key(key) for key in keys
    ]

    assert buckets[0]["physics_bucket"] == buckets[1]["physics_bucket"]
    assert buckets[0]["replay_scope"]["redox_state_identity"] == (
        state_a.cache_identity()
    )
    assert buckets[1]["replay_scope"]["redox_state_identity"] == (
        state_b.cache_identity()
    )
    assert buckets[0]["replay_scope"] != buckets[1]["replay_scope"]


def test_pt0_gate_curve_key_is_tstd_aligned_across_isochemical_ramp(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt1-gate-tstd.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    seed_gate_curve_memo_record(
        sim,
        {"source": "test", "solidus_T_C": 1000.0, "liquidus_T_C": 1300.0},
        key=("test",),
    )
    sim.melt.temperature_C = 1450.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = 1450.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    curve = {
        "source": "unit-test",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }

    seed_gate_curve_memo_record(sim, curve)
    capture.capture_gate_curve(
        sim,
        fO2_log=sim._current_melt_redox_fO2_log(),
        curve=curve,
    )
    capture_key = capture.capture_sequence[-1]["key"]
    assert capture_key["controls"]["T_K"] == pytest.approx(298.15)

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    replay_sim._freeze_gate_liquid_fraction_cache = sim._freeze_gate_liquid_fraction_cache
    replay_sim.melt.temperature_C = 1450.0
    replay_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    replay_sim.melt.oxygen_reservoir.reference_T_K = 1450.0 + 273.15
    replay_sim._sync_oxygen_reservoir_mirror()
    replay_sim.melt.temperature_C = 1600.0
    replay_sim._re_reference_melt_fO2_to_temperature(1600.0 + 273.15)

    assert replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._current_melt_redox_fO2_log(),
    ) == curve
    replay_key = replay.replay_sequence[-1]["key"]
    assert replay_key == capture_key

    capacity = replay_sim._melt_redox_capacity_mol_per_ln_fO2(
        fO2_log=replay_sim._current_melt_redox_fO2_log(),
        T_K=1600.0 + 273.15,
    )
    replay_sim._apply_oxygen_reservoir_redox_source_terms(
        {"pt0_real_redox_step": capacity * math.log(10.0) * 0.25},
        temperature_K=1600.0 + 273.15,
    )
    redox_key = canonical_replay_key(
        replay_sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=replay_sim._current_melt_redox_fO2_log(),
        fe_redox_policy="intrinsic",
    )

    assert redox_key != capture_key
    assert redox_key["controls"]["log_fO2"] != capture_key["controls"]["log_fO2"]


def test_pt0_production_gate_curve_cold_replays_across_isochemical_ramp(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt1-production-gate-ramp.db"
    curve = {
        "source": "unit-test",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = _build_pt0_sim(capture)
    capture_sim.start_campaign(CampaignPhase.C2A_STAGED)
    capture_sim.melt.temperature_C = 1450.0
    capture_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    capture_sim.melt.oxygen_reservoir.reference_T_K = 1723.15
    capture_sim._sync_oxygen_reservoir_mirror()
    capture_redox_key_fO2_log = capture_sim._freeze_gate_redox_key_fO2_log()
    capture_local_key = capture_sim._freeze_gate_cache_key(
        pressure_bar=capture_sim.melt.p_total_mbar / 1000.0,
        fO2_log=capture_redox_key_fO2_log,
    )
    seed_gate_curve_memo_record(capture_sim, curve, key=capture_local_key)

    assert capture_sim._freeze_gate_curve() == curve
    capture_key = capture.capture_sequence[-1]["key"]
    capture_controls = capture_key["controls"]
    assert capture_controls["T_K"] == pytest.approx(298.15)
    assert capture_redox_key_fO2_log == pytest.approx(
        capture_controls["log_fO2"],
        abs=ControlQuantization.PRODUCTION.log_fo2_quantum / 2.0,
        rel=0.0,
    )
    assert capture_local_key[2] == round(capture_redox_key_fO2_log)

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    replay_sim.melt.temperature_C = 1450.0
    replay_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    replay_sim.melt.oxygen_reservoir.reference_T_K = 1723.15
    replay_sim._sync_oxygen_reservoir_mirror()
    assert replay_sim._freeze_gate_curve() == curve
    replay_controls = replay.replay_sequence[-1]["key"]["controls"]
    assert replay_controls == capture_controls

    replay_sim.melt.temperature_C = 1600.0
    replay_sim._re_reference_melt_fO2_to_temperature(1873.15)
    replay_redox_key_fO2_log = replay_sim._freeze_gate_redox_key_fO2_log()
    replay_local_key = replay_sim._freeze_gate_cache_key(
        pressure_bar=replay_sim.melt.p_total_mbar / 1000.0,
        fO2_log=replay_redox_key_fO2_log,
    )
    replay_sim._freeze_gate_liquid_fraction_cache = None
    replay_sim._freeze_gate_liquid_fraction_curve_memo = {}

    assert replay_sim._melt_redox_liquidus_gate_curve() == curve
    replay_key = replay.replay_sequence[-1]["key"]
    replay_controls = replay_key["controls"]
    assert replay_controls == capture_controls
    assert replay_redox_key_fO2_log == pytest.approx(
        replay_controls["log_fO2"],
        abs=ControlQuantization.PRODUCTION.log_fo2_quantum / 2.0,
        rel=0.0,
    )
    assert replay_local_key == capture_local_key
    assert replay_local_key[2] == round(replay_redox_key_fO2_log)


def test_pt0_gate_curve_rekeys_from_live_fo2_after_first_liquid_seed(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt1-preseed-gate-rekey.db"
    curve = {
        "source": "unit-test",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = _build_pt0_sim(capture)
    capture_sim.start_campaign(CampaignPhase.C2A_STAGED)
    capture_sim.melt.temperature_C = 1450.0
    capture_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    capture_sim.melt.oxygen_reservoir.reference_T_K = None
    capture_sim._sync_oxygen_reservoir_mirror()
    preseed_redox_key_fO2_log = capture_sim._freeze_gate_redox_key_fO2_log()
    preseed_local_key = capture_sim._freeze_gate_cache_key(
        pressure_bar=capture_sim.melt.p_total_mbar / 1000.0,
        fO2_log=preseed_redox_key_fO2_log,
    )
    seed_gate_curve_memo_record(capture_sim, curve, key=preseed_local_key)

    assert capture_sim._freeze_gate_curve() == curve
    preseed_controls = capture.capture_sequence[-1]["key"]["controls"]
    assert preseed_controls["log_fO2"] == pytest.approx(-9.0)
    assert preseed_controls["T_K"] == pytest.approx(298.15)
    assert preseed_redox_key_fO2_log == pytest.approx(
        preseed_controls["log_fO2"],
        abs=ControlQuantization.PRODUCTION.log_fo2_quantum / 2.0,
        rel=0.0,
    )
    assert preseed_local_key[2] == round(preseed_redox_key_fO2_log)

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    replay_sim.melt.temperature_C = 1450.0
    replay_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    replay_sim.melt.oxygen_reservoir.reference_T_K = None
    replay_sim._sync_oxygen_reservoir_mirror()
    assert replay_sim._freeze_gate_curve() == curve
    assert replay.replay_sequence[-1]["key"]["controls"] == preseed_controls

    replay_sim._re_reference_melt_fO2_to_temperature(1723.15)
    postseed_redox_key_fO2_log = replay_sim._freeze_gate_redox_key_fO2_log()
    postseed_local_key = replay_sim._freeze_gate_cache_key(
        pressure_bar=replay_sim.melt.p_total_mbar / 1000.0,
        fO2_log=postseed_redox_key_fO2_log,
    )
    replay_sim._freeze_gate_liquid_fraction_cache = None
    replay_sim._freeze_gate_liquid_fraction_curve_memo = {}

    with pytest.raises(PT0CacheMiss):
        replay_sim._melt_redox_liquidus_gate_curve()

    postseed_controls = replay.replay_sequence[-1]["key"]["controls"]
    expected_postseed_fO2 = kress91_referenced_log_fO2(
        -9.0,
        reference_T_K=1723.15,
        target_T_K=KRESS91_FO2_KEY_REFERENCE_T_K,
    )
    assert postseed_controls["log_fO2"] == pytest.approx(
        expected_postseed_fO2,
        abs=ControlQuantization.PRODUCTION.log_fo2_quantum / 2.0,
        rel=0.0,
    )
    assert postseed_redox_key_fO2_log == pytest.approx(
        postseed_controls["log_fO2"],
        abs=ControlQuantization.PRODUCTION.log_fo2_quantum / 2.0,
        rel=0.0,
    )
    assert postseed_local_key[2] == round(postseed_redox_key_fO2_log)
    assert postseed_controls["log_fO2"] != preseed_controls["log_fO2"]


def test_pt2_equilibrium_provider_id_is_namespace_metadata_only() -> None:
    first = _silicate_equilibrium_key(
        _CountingSilicateEquilibriumProvider(
            provider_id="alphamelts-diagnostic-a",
            engine_version="alpha-v1",
        )
    )
    different_provider = _silicate_equilibrium_key(
        _CountingSilicateEquilibriumProvider(
            provider_id="alphamelts-diagnostic-b",
            engine_version="alpha-v1",
        )
    )
    different_version = _silicate_equilibrium_key(
        _CountingSilicateEquilibriumProvider(
            provider_id="alphamelts-diagnostic-a",
            engine_version="alpha-v2",
        )
    )

    assert first["namespace_id"] == "alphamelts:equilibrium-composite"
    assert "provider_selection" not in first
    assert _key_hash(different_provider) == _key_hash(first)
    assert _key_hash(different_version) == _key_hash(first)


def test_pt2_physics_bucket_ignores_static_data_fingerprints() -> None:
    provider = _CountingSilicateEquilibriumProvider(
        provider_id="alphamelts-diagnostic-cache-c1",
        engine_version="alpha-v1",
    )
    store = PT0DeterminismStore("capture")

    def build_sim():
        sim = _build_pt0_sim(store)
        sim.backend.is_available = lambda: True
        sim._chem_registry.register(
            provider,
            [ChemistryIntent.SILICATE_EQUILIBRIUM],
        )
        return sim

    baseline_key = store._equilibrium_key(build_sim())
    unchanged_key = store._equilibrium_key(build_sim())

    setpoints_changed = build_sim()
    setpoints_changed.setpoints["optimizer_candidate_patch"] = {
        "mre_target_species": ["FeO"],
        "temperature_C": 1275.0,
    }
    setpoints_key = store._equilibrium_key(setpoints_changed)

    feedstocks_changed = build_sim()
    feedstocks_changed.feedstocks = copy.deepcopy(feedstocks_changed.feedstocks)
    feedstocks_changed.feedstocks["lunar_mare_high_ti"]["sc37_digest_probe"] = (
        "feedstock-drift"
    )
    feedstocks_key = store._equilibrium_key(feedstocks_changed)

    baseline_hash = _physics_bucket_hash(baseline_key)
    assert _physics_bucket_hash(unchanged_key) == baseline_hash
    assert _key_hash(setpoints_key) == _key_hash(baseline_key)
    assert _physics_bucket_hash(setpoints_key) == baseline_hash
    assert _key_hash(feedstocks_key) == _key_hash(baseline_key)
    assert _physics_bucket_hash(feedstocks_key) == baseline_hash


def test_pt2_physics_bucket_partitions_real_determinants() -> None:
    key = _silicate_equilibrium_key(
        _CountingSilicateEquilibriumProvider(
            provider_id="alphamelts-diagnostic-cache-c1",
            engine_version="alpha-v1",
        )
    )
    baseline = _physics_bucket_hash(key)

    composition_changed = copy.deepcopy(key)
    composition_changed["composition_mol_fraction"] = list(
        composition_changed["composition_mol_fraction"]
    )
    composition_changed["composition_mol_fraction"].append(("Fe2O3", 1.0e-5))

    temperature_changed = copy.deepcopy(key)
    temperature_changed["controls"]["T_K"] += 0.01

    pressure_changed = copy.deepcopy(key)
    pressure_changed["controls"]["pressure_bar"] += 0.00001

    redox_changed = copy.deepcopy(key)
    redox_changed["controls"]["log_fO2"] -= 0.001

    po2_changed = copy.deepcopy(key)
    po2_changed["controls"]["pO2_bar"] *= 10.0

    solver_version_changed = copy.deepcopy(key)

    assert _physics_bucket_hash(composition_changed) != baseline
    assert _physics_bucket_hash(temperature_changed) != baseline
    assert _physics_bucket_hash(pressure_changed) != baseline
    assert _physics_bucket_hash(redox_changed) != baseline
    assert _physics_bucket_hash(po2_changed) != baseline
    assert _physics_bucket_hash(solver_version_changed) == baseline


def test_pt2_physics_bucket_key_ignores_schema_version(monkeypatch) -> None:
    key = _c3a_ladder_key(
        "schema-version",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    monkeypatch.setattr(rrd, "PHYSICS_BUCKET_SCHEMA_VERSION", "test-bucket-v1")
    first = canonical_physics_bucket_key_from_replay_key(key)
    first_ladder = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key, "h40"
    )

    monkeypatch.setattr(rrd, "PHYSICS_BUCKET_SCHEMA_VERSION", "test-bucket-v2")
    second = canonical_physics_bucket_key_from_replay_key(key)
    second_ladder = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key, "h40"
    )

    assert first == second
    assert first_ladder == second_ladder


def test_pt2_physics_bucket_partitions_stage0_inventory_values() -> None:
    key = _silicate_equilibrium_key(
        _CountingSilicateEquilibriumProvider(
            provider_id="alphamelts-diagnostic-cache-c1",
            engine_version="alpha-v1",
        )
    )
    sulfur_key = copy.deepcopy(key)
    sulfur_key["sulfur_side"]["S_input_ppm"] = 1000.0
    sulfur_key["sulfur_side"]["inventory"] = {"salt_phase": {"CaSO4": 1.0}}
    bucket = canonical_physics_bucket_key_from_replay_key(sulfur_key)

    assert bucket["physics_bucket"]["sulfur"]["S_input_ppm"] == 1000.0
    assert (
        bucket["physics_bucket"]["sulfur"]["inventory"]
        == {"salt_phase": {"CaSO4": 1.0}}
    )

    history_changed = copy.deepcopy(sulfur_key)
    history_changed["sulfur_side"]["inventory"] = {"salt_phase": {"CaSO4": 2.0}}
    assert _physics_bucket_hash(history_changed) != _physics_bucket_hash(sulfur_key)


def test_pt2_physics_ladder_snaps_composition_and_temperature_only() -> None:
    key = _c3a_ladder_key(
        "snap",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    c1 = canonical_physics_bucket_key_from_replay_key(key)
    h40 = rrd.canonical_physics_ladder_bucket_key_from_replay_key(key, "h40")
    h30 = rrd.canonical_physics_ladder_bucket_key_from_replay_key(key, "h30")

    assert h40["physics_bucket"]["composition_mol_fraction"] == [
        ["FeO", 0.1235],
        ["SiO2", 0.8765],
    ]
    assert h40["physics_bucket"]["controls"]["T_K"] == 1235.0
    assert h30["physics_bucket"]["composition_mol_fraction"] == [
        ["FeO", 0.123],
        ["SiO2", 0.877],
    ]
    assert h30["physics_bucket"]["controls"]["T_K"] == 1230.0
    for rung in (h40, h30):
        assert rung["replay_scope"] == c1["replay_scope"]
        assert rung["physics_bucket"]["controls"]["pressure_bar"] == c1[
            "physics_bucket"
        ]["controls"]["pressure_bar"]
        assert rung["physics_bucket"]["controls"]["log_fO2"] == c1[
            "physics_bucket"
        ]["controls"]["log_fO2"]
        assert rung["physics_bucket"]["controls"]["pO2_bar"] == c1[
            "physics_bucket"
        ]["controls"]["pO2_bar"]
        assert rung["physics_bucket"]["precision_rung"]["tag"] in {"h40", "h30"}


def test_pt2_control_ladder_snaps_pressure_and_pO2_additively() -> None:
    key = _c3a_ladder_key(
        "control-snap",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    key["controls"]["pressure_bar"] = 0.00123456
    key["controls"]["pO2_bar"] = 1.23456e-6
    c1 = canonical_physics_bucket_key_from_replay_key(key)
    h40 = rrd.canonical_physics_ladder_bucket_key_from_replay_key(key, "h40")
    h40c = rrd.canonical_physics_ladder_bucket_key_from_replay_key(key, "h40c")
    h30c = rrd.canonical_physics_ladder_bucket_key_from_replay_key(key, "h30c")

    assert h40["physics_bucket"]["controls"]["pressure_bar"] == c1[
        "physics_bucket"
    ]["controls"]["pressure_bar"]
    assert h40["physics_bucket"]["controls"]["pO2_bar"] == c1["physics_bucket"][
        "controls"
    ]["pO2_bar"]
    assert h40c["physics_bucket"]["controls"]["pressure_bar"] == 0.001235
    assert h40c["physics_bucket"]["controls"]["pO2_bar"] == 1.235e-6
    assert h30c["physics_bucket"]["controls"]["pressure_bar"] == 0.00123
    assert h30c["physics_bucket"]["controls"]["pO2_bar"] == 1.23e-6
    assert h40c["physics_bucket"]["controls"]["log_fO2"] == c1["physics_bucket"][
        "controls"
    ]["log_fO2"]
    assert h40c["physics_bucket"]["precision_rung"]["controls"] == (
        "pressure-pO2-sigfig-log_fO2-exact"
    )


def test_pt2_control_ladder_error_budget_computes_named_sio_term() -> None:
    source_key = _c3a_ladder_key(
        "source",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    query_key = copy.deepcopy(source_key)
    source_key["controls"]["pO2_bar"] = 1.23454e-6
    query_key["controls"]["pO2_bar"] = 1.23456e-6

    budget = rrd.physics_control_rung_error_budget(
        query_key,
        source_key,
        "h40c",
        source_payload={
            "equilibrium_result": {
                "vapor_pressures_Pa": {"SiO": 12.0},
            },
        },
    )

    assert budget["term"] == rrd.CONTROL_RUNG_SIO_ERROR_BUDGET_TERM
    assert budget["accepted"] is True
    assert budget["relative_error"] <= rrd.CONTROL_RUNG_SIO_RELATIVE_ERROR_BUDGET
    assert budget["absolute_error_Pa"] > 0.0


def test_pt2_ladder_walk_forward_uses_finest_matching_rung(
    tmp_path: Path,
) -> None:
    query_key = _c3a_ladder_key(
        "query",
        feo_fraction=0.123446,
        temperature_K=1234.46,
    )
    h40_key = _c3a_ladder_key(
        "h40-row",
        feo_fraction=0.123444,
        temperature_K=1234.44,
    )
    h30_key = _c3a_ladder_key(
        "h30-row",
        feo_fraction=0.1231,
        temperature_K=1231.0,
    )

    assert _physics_bucket_hash(query_key) != _physics_bucket_hash(h40_key)
    assert _physics_ladder_hash(query_key, "h40") == _physics_ladder_hash(
        h40_key,
        "h40",
    )
    assert _physics_ladder_hash(query_key, "h40") != _physics_ladder_hash(
        h30_key,
        "h40",
    )
    assert _physics_ladder_hash(query_key, "h30") == _physics_ladder_hash(
        h30_key,
        "h30",
    )

    db_path = tmp_path / "ladder-finest.sqlite"
    _put_c3a_payload(db_path, h30_key, "h30")
    _put_c3a_payload(db_path, h40_key, "h40")

    payload, store = _lookup_c3a_payload(db_path, query_key)

    assert payload["label"] == "h40"
    assert store.replay_sequence[-1]["cache_state"] == "cached_physics_bucket"
    assert store.replay_sequence[-1]["physics_bucket_rung"] == "h40"

    db_path = tmp_path / "ladder-coarse.sqlite"
    _put_c3a_payload(db_path, h30_key, "h30")

    payload, store = _lookup_c3a_payload(db_path, query_key)

    assert payload["label"] == "h30"
    assert store.replay_sequence[-1]["cache_state"] == "cached_physics_bucket"
    assert store.replay_sequence[-1]["physics_bucket_rung"] == "h30"


def test_pt2_control_ladder_hit_records_error_budget(tmp_path: Path) -> None:
    query_key = _c3a_ladder_key(
        "query",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    source_key = copy.deepcopy(query_key)
    query_key["controls"]["pressure_bar"] = 0.00123456
    source_key["controls"]["pressure_bar"] = 0.00123454
    query_key["controls"]["pO2_bar"] = 1.23456e-6
    source_key["controls"]["pO2_bar"] = 1.23454e-6

    assert _physics_bucket_hash(query_key) != _physics_bucket_hash(source_key)
    assert _physics_ladder_hash(query_key, "h40") != _physics_ladder_hash(
        source_key,
        "h40",
    )
    assert _physics_ladder_hash(query_key, "h40c") == _physics_ladder_hash(
        source_key,
        "h40c",
    )

    db_path = tmp_path / "control-rung.sqlite"
    _put_c3a_payload(db_path, source_key, "control-source")
    payload, store = _lookup_c3a_payload(db_path, query_key)

    assert payload["label"] == "control-source"
    event = store.replay_sequence[-1]
    assert event["cache_state"] == "cached_physics_bucket"
    assert event["physics_bucket_rung"] == "h40c"
    assert event["physics_bucket_error_budget"]["accepted"] is True
    assert event["physics_bucket_error_budget"]["term"] == (
        rrd.CONTROL_RUNG_SIO_ERROR_BUDGET_TERM
    )


def test_pt2_control_ladder_refuses_po2_knee_crossing(tmp_path: Path) -> None:
    query_key = _c3a_ladder_key(
        "query-knee",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    source_key = copy.deepcopy(query_key)
    query_key["controls"]["pO2_bar"] = 1.0001e-9
    source_key["controls"]["pO2_bar"] = 9.999e-10

    budget = rrd.physics_control_rung_error_budget(query_key, source_key, "h30c")
    assert budget["accepted"] is False
    assert budget["refusal_reason"] == "pO2_knee_crossing"
    assert _physics_ladder_hash(query_key, "h30c") == _physics_ladder_hash(
        source_key,
        "h30c",
    )

    db_path = tmp_path / "control-rung-knee.sqlite"
    _put_c3a_payload(db_path, source_key, "knee-source")
    store = PT0DeterminismStore("capture", db_path=db_path)

    payload = store._lookup_optional(
        "equilibrium_post_record",
        query_key,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query_key),
    )

    assert payload is None
    assert store.replay_sequence == []


def test_pt2_ladder_tiebreak_is_insertion_independent(tmp_path: Path) -> None:
    query_key = _c3a_ladder_key(
        "query",
        feo_fraction=0.12342,
        temperature_K=1234.2,
    )
    near_center = _c3a_ladder_key(
        "near-center",
        feo_fraction=0.123401,
        temperature_K=1234.01,
    )
    far_center = _c3a_ladder_key(
        "far-center",
        feo_fraction=0.123449,
        temperature_K=1234.49,
    )
    labels = []
    for index, rows in enumerate(
        (
            ((near_center, "test-near-center"), (far_center, "test-far-center")),
            ((far_center, "test-far-center"), (near_center, "test-near-center")),
        )
    ):
        db_path = tmp_path / f"ladder-tiebreak-{index}.sqlite"
        for row, label in rows:
            _put_c3a_payload(db_path, row, label)
        payload, store = _lookup_c3a_payload(db_path, query_key)
        labels.append(payload["label"])
        assert store.replay_sequence[-1]["physics_bucket_rung"] == "h40"

    assert labels == ["test-near-center", "test-near-center"]


def test_pt2_ladder_columns_are_nullable_additive(tmp_path: Path) -> None:
    db_path = tmp_path / "pt1-schema.sqlite"
    rrd.PT1PersistentEquilibriumStore(db_path)
    with sqlite3.connect(db_path) as conn:
        column_flags = {
            row[1]: row[3]
            for row in conn.execute(f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})")
        }

    for column in (
        "physics_bucket_h40_sha256",
        "physics_bucket_h40_distance",
        "physics_bucket_h30_sha256",
        "physics_bucket_h30_distance",
        "physics_bucket_h40c_sha256",
        "physics_bucket_h40c_distance",
        "physics_bucket_h30c_sha256",
        "physics_bucket_h30c_distance",
    ):
        assert column in column_flags
        assert column_flags[column] == 0


def test_pt2_persistent_physics_bucket_hit_is_not_cached_exact(tmp_path: Path) -> None:
    class AlphaMELTSBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS

        def get_engine_version(self) -> str:
            return "non-stub-test"

    db_path = tmp_path / "pt1.sqlite"
    provider = _CountingSilicateEquilibriumProvider(
        provider_id="alphamelts-diagnostic",
        engine_version="alpha-v1",
    )
    capture_store = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = _build_pt0_sim(capture_store)
    capture_sim.backend = AlphaMELTSBackend()
    capture_sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    capture_store.capture_equilibrium(
        capture_sim,
        EquilibriumResult(
            temperature_C=float(capture_sim.melt.temperature_C),
            pressure_bar=float(capture_sim.melt.p_total_mbar) / 1000.0,
            phases_present=["liquid"],
            phase_masses_kg={"liquid": 1.0},
            liquid_fraction=1.0,
            liquid_composition_wt_pct={"SiO2": 45.0, "FeO": 10.0},
            vapor_pressures_Pa={"SiO": 1.0},
            vapor_pressures_source={"SiO": "test"},
            fO2_log=capture_sim._compute_intrinsic_melt_fO2(),
        ),
    )

    replay_store = PT0DeterminismStore("capture", db_path=db_path)
    replay_sim = _build_pt0_sim(replay_store)
    replay_sim.backend = AlphaMELTSBackend()
    replay_sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    # 2026-08-05 MC-1 trace wiring d1b4f5d adds real lunar S inventory, making
    # SulfSat availability part of the physical bucket. Split only the exact
    # replay key with a vapor-transport control that equilibrium does not consume.
    replay_sim._vapor_pressure_dispatch_pO2_bar = lambda: 1.0e-8

    capture_key = capture_store.capture_sequence[-1]["key"]
    replay_key = replay_store._equilibrium_key(replay_sim)
    assert _key_hash(replay_key) != _key_hash(capture_key)
    assert _physics_bucket_hash(replay_key) == _physics_bucket_hash(capture_key)

    payload = replay_store.cached_equilibrium(replay_sim)

    assert payload is not None
    assert replay_sim._last_reduced_real_cache_state == "cached_physics_bucket"
    assert replay_sim._backend_authoritative is False
    assert payload.diagnostics["reduced_real_cache_authoritative"] is False
    assert payload.diagnostics["reduced_real_cache_state"] == "cached_physics_bucket"
    counts = replay_store.summary()["cache_state_counts_by_artifact"][
        "equilibrium_post_record"
    ]
    assert counts["cached_physics_bucket"] == 1
    assert counts["cached_exact"] == 0


def test_pt0_exact_route_refuses_dependency_vector_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    source_key = capture.capture_sequence[-1]["key"]
    source_entry = capture.entries[_key_hash(source_key)]
    query_key = copy.deepcopy(source_key)
    query_key["model"]["model"] = "different-admitted-model"
    monkeypatch.setattr(
        capture,
        "_entry_for_key",
        lambda *_args, **_kwargs: source_entry,
    )

    with pytest.raises(PT0CacheMiss):
        capture._lookup("equilibrium_post_record", query_key)

    assert capture.hits == 0


def test_pt0_approximate_route_refuses_dependency_vector_mismatch() -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    source_key = capture.capture_sequence[-1]["key"]
    query_key = copy.deepcopy(source_key)
    query_key["model"]["model"] = "different-admitted-model"
    query_bucket = canonical_physics_bucket_key_from_replay_key(query_key)
    source_hash = _key_hash(source_key)
    query_bucket_hash = _key_hash(query_bucket)
    capture.physics_bucket_entries[query_bucket_hash] = source_hash
    capture.cache_tier_ceiling = "cached_physics_bucket"

    payload = capture._lookup_optional(
        "equilibrium_post_record",
        query_key,
        physics_bucket_key=query_bucket,
    )

    assert payload is None
    assert capture.hits == 0


@pytest.mark.parametrize(
    "rung_tag",
    ("h40", "h30", "h40c", "h30c"),
)
def test_pt0_physics_ladder_route_refuses_dependency_vector_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    rung_tag: str,
) -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    source_key = capture.capture_sequence[-1]["key"]
    source_hash = _key_hash(source_key)
    source_entry = capture.entries[source_hash]
    query_key = copy.deepcopy(source_key)
    query_key["model"]["model"] = "different-admitted-model"
    query_bucket = canonical_physics_bucket_key_from_replay_key(query_key)
    capture.cache_tier_ceiling = "cached_physics_bucket"
    monkeypatch.setattr(
        capture,
        "_entry_for_physics_bucket",
        lambda *_args, **_kwargs: None,
    )

    def ladder_entry(_artifact, candidate_rung, *_args, **_kwargs):
        return source_entry if candidate_rung == rung_tag else None

    monkeypatch.setattr(
        capture,
        "_entry_for_physics_ladder_bucket",
        ladder_entry,
    )

    payload = capture._lookup_optional(
        "equilibrium_post_record",
        query_key,
        physics_bucket_key=query_bucket,
    )

    assert payload is None
    assert capture.hits == 0


def test_pt0_capture_refuses_dependency_vector_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    original_key = capture._equilibrium_key

    def mismatched_key(current_sim):
        key = original_key(current_sim)
        key["model"]["model"] = "different-admitted-model"
        return key

    monkeypatch.setattr(capture, "_equilibrium_key", mismatched_key)
    capture.capture_equilibrium(sim, result)

    assert capture.capture_sequence == []
    assert capture.entries == {}


def test_control_quantization_coarse_store_fine_lookup_uses_ladder(
    tmp_path: Path,
) -> None:
    class AlphaMELTSBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS

        def get_engine_version(self) -> str:
            return "non-stub-test"

    db_path = tmp_path / "control-quantization.sqlite"
    provider = _CountingSilicateEquilibriumProvider(
        provider_id="alphamelts-diagnostic",
        engine_version="alpha-v1",
    )
    capture_store = PT0DeterminismStore(
        "capture",
        db_path=db_path,
        control_quantization=ControlQuantization.from_name("coarse"),
    )
    capture_sim = _build_pt0_sim(capture_store)
    capture_sim.backend = AlphaMELTSBackend()
    capture_sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    capture_store.capture_equilibrium(
        capture_sim,
        EquilibriumResult(
            temperature_C=float(capture_sim.melt.temperature_C),
            pressure_bar=float(capture_sim.melt.p_total_mbar) / 1000.0,
            phases_present=["liquid"],
            phase_masses_kg={"liquid": 1.0},
            liquid_fraction=1.0,
            liquid_composition_wt_pct={"SiO2": 45.0, "FeO": 10.0},
            vapor_pressures_Pa={"SiO": 1.0},
            vapor_pressures_source={"SiO": "test"},
            fO2_log=capture_sim._compute_intrinsic_melt_fO2(),
        ),
    )

    replay_store = PT0DeterminismStore(
        "capture",
        db_path=db_path,
        control_quantization=ControlQuantization.from_name("fine"),
    )
    replay_sim = _build_pt0_sim(replay_store)
    replay_sim.backend = AlphaMELTSBackend()
    replay_sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )

    assert replay_store.cached_equilibrium(replay_sim) is not None
    assert replay_sim._last_reduced_real_cache_state == "cached_physics_bucket"
    assert replay_store.replay_sequence[-1]["cache_state"] == "cached_physics_bucket"


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        (
            "temperature_C",
            float("nan"),
            "non-finite melt temperature passed to PT-0 quantization",
        ),
        (
            "p_total_mbar",
            float("inf"),
            "non-finite melt pressure passed to PT-0 quantization",
        ),
    ),
)
def test_pt0_quantized_controls_fail_loudly_on_non_finite_melt_controls(
    field: str,
    value: float,
    message: str,
) -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    setattr(sim.melt, field, value)

    with pytest.raises(PT0InvalidControls, match=message):
        store.quantized_controls(sim, fO2_log=0.0)


@pytest.mark.parametrize("fO2_log", [float("nan"), float("inf"), float("-inf")])
def test_pt0_quantized_controls_fail_loudly_on_non_finite_fo2(
    fO2_log: float,
) -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)

    with pytest.raises(PT0InvalidControls, match="non-finite fO2_log"):
        store.quantized_controls(sim, fO2_log=fO2_log)


@pytest.mark.parametrize("fO2_log", [float("nan"), float("inf"), float("-inf")])
def test_pt0_cache_key_fails_loudly_on_non_finite_fo2(
    fO2_log: float,
) -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)

    with pytest.raises(PT0InvalidControls, match="cache key"):
        canonical_replay_key(
            sim,
            artifact="freeze_gate_curve",
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            fO2_log=fO2_log,
            fe_redox_policy="intrinsic",
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("temperature_C", float("nan"), "non-finite melt temperature"),
        ("p_total_mbar", float("inf"), "non-finite melt pressure"),
    ),
)
def test_pt0_cache_key_fails_loudly_on_non_finite_melt_controls(
    field: str,
    value: float,
    message: str,
) -> None:
    # SC-49 class-completeness: canonical_replay_key() quantizes T_K and
    # pressure with the same _quantize() that returns None on non-finite input,
    # so it must refuse them like the fO2_log sibling above (and like
    # quantized_controls). A None T_K otherwise also flows into the intrinsic
    # fO2 fallback.
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    setattr(sim.melt, field, value)

    with pytest.raises(PT0InvalidControls, match=message):
        canonical_replay_key(
            sim,
            artifact="freeze_gate_curve",
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            fO2_log=None,
            fe_redox_policy="intrinsic",
        )


@pytest.mark.parametrize("bad_pO2", [float("nan"), float("inf"), float("-inf")])
def test_pt0_cache_key_fails_loudly_on_non_finite_pO2(bad_pO2: float) -> None:
    # SC-49 class-completeness: the commanded pO2 control is _sigfig-quantized in
    # the same cache key, and _sigfig returns None on non-finite input — so a
    # non-finite commanded pO2 must be refused like T_K / pressure / fO2 rather
    # than encoded as None. (Commanded 0.0 stays valid: _sigfig(0.0)==0.0.)
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    sim._commanded_pO2_bar = lambda: bad_pO2

    with pytest.raises(PT0InvalidControls, match="commanded pO2"):
        canonical_replay_key(
            sim,
            artifact="freeze_gate_curve",
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            fO2_log=-7.5,
            fe_redox_policy="intrinsic",
        )


@pytest.mark.parametrize("bad_pO2", [float("nan"), float("inf"), float("-inf")])
def test_pt0_quantized_pO2_bar_fails_loudly_on_non_finite(bad_pO2: float) -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    sim._commanded_pO2_bar = lambda: bad_pO2

    with pytest.raises(PT0InvalidControls, match="commanded pO2"):
        store.quantized_pO2_bar(sim)


FOULANT_DISPOSITION_MODULE = "engines/builtin/foulant_disposition.py"
RECIPE_SCHEMA_MODULE = "simulator/recipe.py"


def test_foulant_disposition_helper_source_module_digest_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.reduced_real_determinism import _SOURCE_MODULE_PATTERNS

    assert FOULANT_DISPOSITION_MODULE in _SOURCE_MODULE_PATTERNS

    rrd._source_module_digest.cache_clear()
    before_digest = rrd._source_module_digest()
    before_key_hash = _key_hash(_freeze_gate_key())
    assert FOULANT_DISPOSITION_MODULE in before_digest["paths"]

    target = rrd._repo_root() / FOULANT_DISPOSITION_MODULE
    original_read_bytes = Path.read_bytes

    def changed_read_bytes(path: Path) -> bytes:
        data = original_read_bytes(path)
        if path.resolve() == target.resolve():
            return data + b"\n# foulant-disposition-digest-test\n"
        return data

    monkeypatch.setattr(Path, "read_bytes", changed_read_bytes)
    rrd._source_module_digest.cache_clear()
    try:
        after_digest = rrd._source_module_digest()
        after_key_hash = _key_hash(_freeze_gate_key())
    finally:
        rrd._source_module_digest.cache_clear()

    assert before_digest["sha256"] != after_digest["sha256"]
    assert after_key_hash == before_key_hash


def test_recipe_schema_source_module_digest_coverage() -> None:
    from simulator.reduced_real_determinism import _SOURCE_MODULE_PATTERNS

    rrd._source_module_digest.cache_clear()
    try:
        digest = rrd._source_module_digest()
    finally:
        rrd._source_module_digest.cache_clear()

    assert RECIPE_SCHEMA_MODULE in _SOURCE_MODULE_PATTERNS
    assert RECIPE_SCHEMA_MODULE in digest["paths"]
    assert digest["module_set"] == "equilibrium-vapor-melt-backend-v3"


@pytest.mark.parametrize(
    "module_path",
    [
        "simulator/evaporation.py",
        "engines/builtin/evaporation_flux.py",
        "engines/builtin/vapor_pressure.py",
        "engines/builtin/stage0_pretreatment.py",
        "engines/builtin/foulant_disposition.py",
        "simulator/recipe.py",
    ],
)
def test_pt2_source_module_digest_changes_with_payload_source(
    monkeypatch: pytest.MonkeyPatch,
    module_path: str,
) -> None:
    rrd._source_module_digest.cache_clear()
    before_digest = rrd._source_module_digest()
    before_key_hash = _key_hash(_freeze_gate_key())
    target = rrd._repo_root() / module_path
    original_read_bytes = Path.read_bytes

    def changed_read_bytes(path: Path) -> bytes:
        data = original_read_bytes(path)
        if path.resolve() == target.resolve():
            return data + b"\n# source-digest-test\n"
        return data

    monkeypatch.setattr(Path, "read_bytes", changed_read_bytes)
    rrd._source_module_digest.cache_clear()
    try:
        after_digest = rrd._source_module_digest()
        after_key_hash = _key_hash(_freeze_gate_key())
    finally:
        rrd._source_module_digest.cache_clear()

    assert before_digest["sha256"] != after_digest["sha256"]
    assert after_key_hash == before_key_hash


def test_pt2_source_module_digest_cross_process_key_determinism() -> None:
    rrd._source_module_digest.cache_clear()
    local_hash = _key_hash(_freeze_gate_key())
    repo_root = Path(__file__).resolve().parent.parent
    script = """
import hashlib
from simulator.reduced_real_determinism import canonical_json_bytes
from tests.test_reduced_real_pt0_determinism import _freeze_gate_key
print(hashlib.sha256(canonical_json_bytes(_freeze_gate_key())).hexdigest())
"""

    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root)
    remote_hash = subprocess.check_output(
        [sys.executable, "-c", script],
        cwd=repo_root,
        env=env,
        text=True,
    ).strip()

    assert remote_hash == local_hash


def test_pt0_replay_miss_fails_loudly() -> None:
    store = PT0DeterminismStore("replay")
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)

    with pytest.raises(PT0CacheMiss):
        store.replay_gate_curve(
            sim,
            fO2_log=sim._compute_intrinsic_melt_fO2(),
        )


def test_pt1_persistent_store_round_trips_exact_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _select_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    db_path = tmp_path / "pt1-reduced-real.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(sim)
    fO2_log = sim._compute_intrinsic_melt_fO2()
    curve = {
        "source": "gate_liquid_fraction:fallback:magemin-shadow",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=fO2_log,
        fe_redox_policy="intrinsic",
        provider_role="fallback",
    )

    runtime_record = seed_gate_curve_memo_record(sim, curve)
    assert set(runtime_record) == {
        "curve",
        "origin",
        "repair_notices",
        "disposition",
        "provider_outcome",
    }
    assert runtime_record["provider_outcome"] is rrd.GateCurveProviderOutcome.PRODUCED
    assert set(runtime_record["origin"]) == {
        "producer_pid",
        "producer_configuration",
        "producer_evidence",
    }
    capture.capture_gate_curve(sim, fO2_log=fO2_log, curve=curve)

    with sqlite3.connect(db_path) as conn:
        columns = {
            row[1]
            for row in conn.execute(
                f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"
            )
        }
        row = conn.execute(
            f"""
            SELECT artifact, key_hash, payload_sha256, payload_bytes
            FROM {PT1_EQUILIBRIUM_TABLE}
            """
        ).fetchone()
    assert {
        "key_hash",
        "artifact",
        "store_schema_version",
        "request_schema_version",
        "key_sha256",
        "payload_sha256",
        "key_bytes",
        "payload_bytes",
        "code_version",
        "engine_version",
        "data_digests_json",
        "git_dirty",
    } <= columns
    assert not any("interpolation" in column for column in columns)
    assert row[0] == "freeze_gate_curve"
    assert row[1]
    assert row[2]
    # PT-1 payload bytes captured from green
    # 0a99e3afe9f059e5b80960c84561ca01beff479e.
    assert len(row[3]) == 213
    assert hashlib.sha256(row[3]).hexdigest() == (
        "dbc926be76bb3e3214d18f26a89dd20d5bea2974b9a084bcab918ee22bea53fa"
    )
    payload = json.loads(row[3])
    assert set(payload) == {"curve"}
    assert b"producer_pid" not in row[3]
    assert b"producer_configuration" not in row[3]
    assert b"producer_evidence" not in row[3]
    assert set(payload["curve"]) == {
        "liquidus_T_C",
        "path",
        "solidus_T_C",
        "source",
    }
    assert payload["curve"]["source"] == (
        "gate_liquid_fraction:fallback:magemin-shadow"
    )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)
    replay_fO2_log = replay_sim._compute_intrinsic_melt_fO2()
    replay_key = canonical_replay_key(
        replay_sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=replay_fO2_log,
        fe_redox_policy="intrinsic",
        provider_role="fallback",
    )

    assert replay_key == key
    assert replay.replay_gate_curve(replay_sim, fO2_log=replay_fO2_log) == curve
    assert replay.summary()["hits"] == 1
    assert replay.summary()["misses"] == 0
    assert replay.replay_sequence[-1]["cache_state"] == "cached_exact"


def test_pt1_repair_notices_are_outside_payload_and_reemit_on_exact_replay(
    tmp_path: Path,
) -> None:
    curve = {
        "source": "unit-test:repair-notice",
        "solidus_T_C": 1100.0,
        "liquidus_T_C": 1600.0,
        "path": ((1100.0, 0.0), (1600.0, 1.0)),
    }
    notices = [
        {
            "type": "typed_notice",
            "kind": "freeze_gate_curve_point_repaired",
            "site": "SR18",
            "temperature_C": 1200.0,
            "raw_fraction": -0.2,
            "action": "clamp_fraction",
        },
        {
            "type": "typed_notice",
            "kind": "freeze_gate_curve_source_replaced",
            "site": "SR19",
            "failed_source": "gate_liquid_fraction",
            "replacement_source": "liquidus_solidus:backend",
        },
    ]
    rows = []
    db_paths = (tmp_path / "without-notice.db", tmp_path / "with-notice.db")
    for db_path, captured_notices in zip(db_paths, ([], notices), strict=True):
        capture = PT0DeterminismStore("capture", db_path=db_path)
        sim = _build_pt0_sim(capture)
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        seed_gate_curve_memo_record(
            sim,
            curve,
            repair_notices=captured_notices,
        )
        capture.capture_gate_curve(
            sim,
            fO2_log=sim._compute_intrinsic_melt_fO2(),
            curve=curve,
            repair_notices=captured_notices,
        )
        with sqlite3.connect(db_path) as conn:
            rows.append(
                conn.execute(
                    f"""
                    SELECT payload_sha256, payload_bytes, repair_notices_json
                    FROM {PT1_EQUILIBRIUM_TABLE}
                    """
                ).fetchone()
            )

    assert rows[0][:2] == rows[1][:2]
    assert rows[0][2] == "[]"
    assert rows[1][2] == canonical_json_bytes(notices).decode("utf-8")

    replay = PT0DeterminismStore("replay", db_path=db_paths[1])
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    assert replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    ) == curve
    assert replay_sim._reduced_real_repair_notices == notices
    assert replay_sim._last_reduced_real_replay_notices == notices


def test_pt1_legacy_null_repair_notices_emit_typed_unavailable_notice(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-repair-notices.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    fO2_log = sim._compute_intrinsic_melt_fO2()
    curve = {
        "source": "unit-test:legacy-repair-notice",
        "solidus_T_C": 1100.0,
        "liquidus_T_C": 1600.0,
        "path": ((1100.0, 0.0), (1600.0, 1.0)),
    }
    seed_gate_curve_memo_record(sim, curve)
    capture.capture_gate_curve(sim, fO2_log=fO2_log, curve=curve, repair_notices=[])
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET repair_notices_json = NULL"
        )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    )

    assert replay_sim._reduced_real_repair_notices == [
        {"kind": "repair_notices_unavailable_for_legacy_row"}
    ]


def test_pt1_attached_legacy_table_without_notice_column_reads_as_null(
    tmp_path: Path,
) -> None:
    base_db = tmp_path / "attached-legacy.db"
    local_db = tmp_path / "local-replay.db"
    capture = PT0DeterminismStore("capture", db_path=base_db)
    capture_sim = _build_pt0_sim(capture)
    capture_sim.start_campaign(CampaignPhase.C2A_STAGED)
    fO2_log = capture_sim._compute_intrinsic_melt_fO2()
    curve = {
        "source": "unit-test:attached-legacy",
        "solidus_T_C": 1100.0,
        "liquidus_T_C": 1600.0,
        "path": ((1100.0, 0.0), (1600.0, 1.0)),
    }
    seed_gate_curve_memo_record(capture_sim, curve)
    capture.capture_gate_curve(
        capture_sim,
        fO2_log=fO2_log,
        curve=curve,
        repair_notices=[],
    )
    with sqlite3.connect(base_db) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN repair_notices_json"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'pt1-reduced-real-equilibrium-store-v2'"
        )
        conn.execute(
            f"UPDATE {rrd.PT1_METADATA_TABLE} "
            "SET value = 'pt1-reduced-real-equilibrium-store-v2' "
            "WHERE key = 'store_schema_version'"
        )

    replay = PT0DeterminismStore(
        "replay",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    assert replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    ) == curve
    assert replay_sim._reduced_real_repair_notices == [
        {"kind": "repair_notices_unavailable_for_legacy_row"}
    ]


@pytest.mark.parametrize(
    ("existing", "incoming", "expected"),
    [
        (None, "[]", "[]"),
        ('[{"kind":"a"}]', '[{"kind":"a"},{"kind":"b"}]', '[{"kind":"a"},{"kind":"b"}]'),
        ('[{"kind":"a"},{"kind":"b"}]', '[{"kind":"a"}]', '[{"kind":"a"},{"kind":"b"}]'),
        ('[{"kind":"a"}]', '[{"kind":"a"}]', '[{"kind":"a"}]'),
        ('[{"kind":"a"}]', '[{"kind":"b"}]', '[{"kind":"a"}]'),
        ('[{"kind":"a"}]', None, '[{"kind":"a"}]'),
    ],
)
def test_pt1_repair_notice_recapture_replaces_only_with_strict_superset(
    existing: str | None,
    incoming: str | None,
    expected: str | None,
) -> None:
    assert rrd.monotonic_repair_notices_json(existing, incoming) == expected


def test_pt1_recapture_hydrates_effective_notices_for_same_instance(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "recapture-known-notices.db"
    notice_a = {"kind": "repair_a"}
    notice_b = {"kind": "repair_b"}
    _store_repair_notice_test_record(
        PT0DeterminismStore("capture", db_path=db_path),
        notices=[notice_a, notice_b],
    )

    recapture = PT0DeterminismStore("capture", db_path=db_path)
    _store_repair_notice_test_record(recapture, notices=[notice_a])

    same_instance_entry, same_instance_notices = (
        _replay_repair_notice_test_record(recapture)
    )
    reopened_entry, reopened_notices = _replay_repair_notice_test_record(
        PT0DeterminismStore("replay", db_path=db_path)
    )

    _key, expected_payload = _repair_notice_test_record()
    assert same_instance_entry == reopened_entry == expected_payload
    assert same_instance_notices == reopened_notices == [notice_a, notice_b]


@pytest.mark.parametrize(
    ("base_notices", "incoming_notices", "stored_base_notices"),
    [
        (None, [{"kind": "repair_a"}], None),
        ([{"kind": "repair_a"}], [{"kind": "repair_a"}, {"kind": "repair_b"}],
         rrd.encode_repair_notices_json([{"kind": "repair_a"}])),
    ],
)
def test_pt1_recapture_against_attached_base_persists_and_reopens_notice_upgrade(
    tmp_path: Path,
    base_notices: list[dict[str, str]] | None,
    incoming_notices: list[dict[str, str]],
    stored_base_notices: str | None,
) -> None:
    base_db = tmp_path / "attached-base.db"
    local_db = tmp_path / "writable-shard.db"
    base_capture = PT0DeterminismStore("capture", db_path=base_db)
    _store_repair_notice_test_record(base_capture, notices=base_notices or [])
    key, _payload = _repair_notice_test_record()
    key_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    if base_notices is None:
        with sqlite3.connect(base_db) as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET repair_notices_json = NULL WHERE key_hash = ?",
                (key_hash,),
            )

    with sqlite3.connect(base_db) as conn:
        base_row = conn.execute(
            f"SELECT key_bytes, payload_bytes, repair_notices_json "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert base_row is not None
    assert base_row[2] == stored_base_notices
    base_sha256 = hashlib.sha256(base_db.read_bytes()).hexdigest()

    recapture = PT0DeterminismStore(
        "capture", db_path=local_db, read_only_base_db_path=base_db
    )
    with sqlite3.connect(local_db) as conn:
        assert conn.execute(
            f"SELECT 1 FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone() is None
    _store_repair_notice_test_record(recapture, notices=incoming_notices)

    with sqlite3.connect(local_db) as conn:
        local_row = conn.execute(
            f"SELECT key_bytes, payload_bytes, repair_notices_json "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert local_row is not None
    assert local_row[:2] == base_row[:2]
    assert local_row[2] == rrd.encode_repair_notices_json(incoming_notices)

    same_instance_entry, same_instance_notices = (
        _replay_repair_notice_test_record(recapture)
    )
    reopened_entry, reopened_notices = _replay_repair_notice_test_record(
        PT0DeterminismStore(
            "replay", db_path=local_db, read_only_base_db_path=base_db
        )
    )
    _key, expected_payload = _repair_notice_test_record()
    assert same_instance_entry == reopened_entry == expected_payload
    assert same_instance_notices == reopened_notices == incoming_notices
    with sqlite3.connect(base_db) as conn:
        unchanged_base_row = conn.execute(
            f"SELECT key_bytes, payload_bytes, repair_notices_json "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert unchanged_base_row == base_row
    assert hashlib.sha256(base_db.read_bytes()).hexdigest() == base_sha256


def test_pt1_concurrent_first_open_upgrades_legacy_schema_once(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "concurrent-legacy-open.db"
    _store_repair_notice_test_record(
        PT0DeterminismStore("capture", db_path=db_path), notices=[]
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN repair_notices_json"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET store_schema_version = ?",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"UPDATE {rrd.PT1_METADATA_TABLE} SET value = ? "
            "WHERE key = 'store_schema_version'",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )

    schema_read_barrier = threading.Barrier(2)
    pragma = f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"

    class BarrierConnection(sqlite3.Connection):
        synchronized = False

        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if not self.synchronized and sql == pragma:
                rows = cursor.fetchall()
                self.synchronized = True
                schema_read_barrier.wait(timeout=20)
                return rows
            return cursor

    class SynchronizedStore(rrd.PT1PersistentEquilibriumStore):
        def _connect(self):
            conn = sqlite3.connect(
                self.db_path,
                timeout=60.0,
                factory=BarrierConnection,
            )
            conn.row_factory = sqlite3.Row
            return conn

    def open_store(_index: int) -> str | None:
        try:
            SynchronizedStore(db_path)
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"
        return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        failures = list(executor.map(open_store, (1, 2)))

    assert failures == [None, None]
    with sqlite3.connect(db_path) as conn:
        columns = {
            row[1]
            for row in conn.execute(f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})")
        }
    assert "repair_notices_json" in columns


def test_pt1_projected_gate_notice_replays_into_run_metadata(tmp_path: Path) -> None:
    db_path = tmp_path / "pt1-projected-notice.db"
    notice = {
        "kind": "composition_projected",
        "reason": "composition_projected",
        "authority": "extrapolated",
        "certified_band": {
            "engine": "magemin",
            "database": "ig",
            "bulk_components": ["SiO2", "MgO"],
        },
        "dropped_components": [
            {"component": "P2O5", "mass_fraction": 0.01},
        ],
    }
    curve = {
        "source": "unit-test:composition_projected",
        "solidus_T_C": 1100.0,
        "liquidus_T_C": 1600.0,
        "path": (),
        "composition_projected_notice": notice,
    }

    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = _build_pt0_sim(capture)
    capture_sim.start_campaign(CampaignPhase.C2A_STAGED)
    capture_fO2_log = capture_sim._compute_intrinsic_melt_fO2()
    seed_gate_curve_memo_record(capture_sim, curve)
    capture.capture_gate_curve(
        capture_sim,
        fO2_log=capture_fO2_log,
        curve=curve,
    )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    replayed_curve = replay_sim._freeze_gate_curve()
    metadata = {}
    _attach_composition_projected_liquidus_notice(metadata, replay_sim)

    assert replayed_curve == curve
    assert metadata["composition_projected_liquidus_notice"]["notices"] == [
        notice
    ]


def test_pt1_domain_gate_prediction_replays_with_qualification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / 'domain-gate-notice.db'
    capture = PT0DeterminismStore('capture', db_path=db_path)
    sim = _build_pt0_sim(capture)
    monkeypatch.setattr(sim, '_dispatch_only', lambda intent, **kw: IntentResult(
        intent=intent, status='out_of_domain', transition=None,
        diagnostic={'backend_status_reason': 'silicate_window'},
    ))
    curve = sim._melt_redox_liquidus_gate_curve()
    notice = curve['gate_provider_refusal']
    assert notice['reason'] == 'silicate_window'
    assert notice['authority'] == 'extrapolated'
    assert notice['qualification'] == 'out_of_domain_kress91_floor_prediction'
    assert notice['certified_band']['sio2_wt_pct'] == [30.0, 80.0]
    assert notice['certified_band']['min_T_C'] == 1200.0
    assert notice['certified_band']['max_T_C'] == 1630.0
    seed_gate_curve_memo_record(sim, curve)
    capture.capture_gate_curve(
        sim, fO2_log=sim._compute_intrinsic_melt_fO2(), curve=curve,
    )

    replay_sim = _build_pt0_sim(PT0DeterminismStore('replay', db_path=db_path))
    assert replay_sim._melt_redox_liquidus_gate_curve() == curve
    assert replay_sim._make_snapshot().liquid_fraction_gate['redox'][
        'gate_provider_refusal'
    ] == notice


def test_pt1_capture_equilibrium_rejects_internal_analytical_provider(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt1-equilibrium-status.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    failed_result = EquilibriumResult(
        temperature_C=sim.melt.temperature_C,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
        liquid_fraction=None,
        phase_assemblage_available=False,
        status="unavailable",
    )
    ok_result = EquilibriumResult(
        temperature_C=sim.melt.temperature_C,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
        liquid_fraction=None,
        phase_assemblage_available=False,
        status="ok",
    )

    capture.capture_equilibrium(sim, failed_result)

    assert capture.summary()["entries"] == 0
    assert capture.summary()["capture_calls"] == 0
    assert capture.last_cache_state is None
    assert sim._last_reduced_real_cache_state is None
    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 0

    with pytest.raises(RuntimeError, match="internal-analytical"):
        capture.capture_equilibrium(sim, ok_result)

    assert capture.summary()["entries"] == 0
    assert capture.summary()["capture_calls"] == 0
    assert capture.last_cache_state is None
    assert sim._last_reduced_real_cache_state is None
    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 0


@pytest.mark.parametrize(
    "provider_id",
    ["alphamelts-diagnostic", "unknown-real-engine-label"],
)
def test_internal_backend_cannot_be_relabelled_real_by_provider_text(
    provider_id: str,
) -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    provider = _CountingSilicateEquilibriumProvider(
        provider_id=provider_id
    )
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    key = store._equilibrium_key(sim)
    result = EquilibriumResult(
        temperature_C=sim.melt.temperature_C,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
        phase_assemblage_available=False,
        status="ok",
    )
    payload = rrd.equilibrium_payload(sim, result)

    assert key["namespace_id"] == "internal-analytical:equilibrium-composite"
    assert payload["authority"]["evidence_class"] == "internal-analytical"
    relabelled = {**key, "namespace_id": "alphamelts:equilibrium-composite"}
    with pytest.raises(RuntimeError, match="row-validated real backend"):
        rrd.validate_reduced_real_equilibrium_record_key(
            "equilibrium_post_record", relabelled, payload
        )


@pytest.mark.parametrize(
    "stub_name",
    [
        "AlphaMELTSBackend",
        "ThermoEngineBackend",
        "MAGEMinBackend",
        "MAGEMinShadowProvider",
    ],
)
def test_same_name_stub_has_no_real_engine_authority(stub_name: str) -> None:
    stub_type = type(stub_name, (), {})

    assert rrd._typed_backend_family(stub_type()) == "internal-analytical"


def test_same_name_alphamelts_stub_cannot_pass_row_authority() -> None:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    stub_type = type("AlphaMELTSBackend", (), {})
    stub = stub_type()
    provider = _CountingSilicateEquilibriumProvider(
        provider_id="alphamelts-diagnostic"
    )
    provider._backend = stub
    sim.backend = stub
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    key = store._equilibrium_key(sim)
    result = EquilibriumResult(
        temperature_C=sim.melt.temperature_C,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
        phase_assemblage_available=False,
        status="ok",
    )
    payload = rrd.equilibrium_payload(sim, result)

    assert key["namespace_id"] == "internal-analytical:equilibrium-composite"
    assert payload["authority"]["evidence_class"] == "internal-analytical"
    relabelled = {**key, "namespace_id": "alphamelts:equilibrium-composite"}
    with pytest.raises(RuntimeError, match="row-validated real backend"):
        rrd.validate_reduced_real_equilibrium_record_key(
            "equilibrium_post_record", relabelled, payload
        )


def test_row_authority_strings_cannot_promote_stub_to_real_engine() -> None:
    key = {"namespace_id": "alphamelts:equilibrium-composite"}
    base = _alphamelts_record_authority()
    hostile_authorities = []

    fake_same_name = copy.deepcopy(base)
    fake_same_name["backend"] = {
        "backend_name": "AlphaMELTSBackend",
        "backend_class": "hostile.fake.AlphaMELTSBackend",
    }
    hostile_authorities.append(fake_same_name)

    arbitrary_real_labels = copy.deepcopy(base)
    arbitrary_real_labels["backend"] = {
        "backend_name": "definitely-real-engine",
        "backend_class": "hostile.fake.RealBackend",
    }
    hostile_authorities.append(arbitrary_real_labels)

    builtin_same_name = copy.deepcopy(fake_same_name)
    builtin_same_name["provider"]["resolved_provider_id"] = (
        "builtin-backend-equilibrium"
    )
    hostile_authorities.append(builtin_same_name)

    internal_spelled_real = copy.deepcopy(base)
    internal_spelled_real["backend"] = {
        "backend_name": "InternalAnalyticalBackend",
        "backend_class": (
            "simulator.melt_backend.internal_analytical."
            "InternalAnalyticalBackend"
        ),
    }
    hostile_authorities.append(internal_spelled_real)

    for authority in hostile_authorities:
        with pytest.raises(RuntimeError, match="row-validated real backend"):
            rrd.validate_reduced_real_equilibrium_record_key(
                "equilibrium_post_record", key, {"authority": authority}
            )

    for field in (
        "resolved_provider_id",
        "authoritative_provider_id",
        "fallback_provider_id",
    ):
        unknown_provider = copy.deepcopy(base)
        unknown_provider["provider"][field] = "unknown-real-engine-label"
        with pytest.raises(RuntimeError, match="validated alphamelts provider"):
            rrd.validate_reduced_real_equilibrium_record_key(
                "equilibrium_post_record",
                key,
                {"authority": unknown_provider},
            )

    wrong_family_provider = copy.deepcopy(base)
    wrong_family_provider["provider"]["authoritative_provider_id"] = (
        "magemin-shadow"
    )
    with pytest.raises(RuntimeError, match="validated alphamelts provider"):
        rrd.validate_reduced_real_equilibrium_record_key(
            "equilibrium_post_record",
            key,
            {"authority": wrong_family_provider},
        )

    wrong_role = copy.deepcopy(base)
    wrong_role["provider"]["resolved_role"] = "fallback"
    with pytest.raises(RuntimeError, match="validated alphamelts provider"):
        rrd.validate_reduced_real_equilibrium_record_key(
            "equilibrium_post_record", key, {"authority": wrong_role}
        )

    builtin_wrapped_real = copy.deepcopy(base)
    builtin_wrapped_real["provider"] = {
        "resolved_provider_id": "builtin-backend-equilibrium",
        "resolved_role": "authoritative",
        "authoritative_provider_id": "builtin-backend-equilibrium",
        "fallback_provider_id": None,
    }
    rrd.validate_reduced_real_equilibrium_record_key(
        "equilibrium_post_record",
        key,
        {"authority": builtin_wrapped_real},
    )


def test_typed_real_backend_produces_row_validated_authority() -> None:
    class TypedAlphaMELTSBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS

    sim = _build_pt0_sim(None)
    sim.backend = TypedAlphaMELTSBackend()
    sim._chem_registry.register(
        _CountingSilicateEquilibriumProvider(
            provider_id="alphamelts-diagnostic"
        ),
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    key = PT0DeterminismStore("capture")._equilibrium_key(sim)
    payload = rrd.equilibrium_payload(
        sim,
        EquilibriumResult(
            temperature_C=sim.melt.temperature_C,
            pressure_bar=sim.melt.p_total_mbar / 1000.0,
            phase_assemblage_available=False,
            status="ok",
        ),
    )

    assert payload["authority"]["backend"] == {
        "backend_name": "AlphaMELTSBackend",
        "backend_class": (
            "simulator.melt_backend.alphamelts.AlphaMELTSBackend"
        ),
    }
    rrd.validate_reduced_real_equilibrium_record_key(
        "equilibrium_post_record", key, payload
    )


def test_pt1_capture_gate_curve_skips_non_cacheable_status(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt1-gate-status.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    fO2_log = sim._compute_intrinsic_melt_fO2()
    failed_curve = {
        "source": "unit-test",
        "status": "unavailable",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    ok_curve = {
        "source": "unit-test",
        "status": "ok",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }

    capture.capture_gate_curve(sim, fO2_log=fO2_log, curve=failed_curve)

    assert capture.summary()["entries"] == 0
    assert capture.summary()["capture_calls"] == 0
    assert capture.last_cache_state is None
    assert sim._last_reduced_real_cache_state is None
    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 0

    seed_gate_curve_memo_record(sim, ok_curve)
    capture.capture_gate_curve(sim, fO2_log=fO2_log, curve=ok_curve)

    assert capture.summary()["entries"] == 1
    assert capture.summary()["capture_calls_by_artifact"] == {
        "freeze_gate_curve": 1,
    }
    assert capture.last_cache_state == "live_fill"
    assert sim._last_reduced_real_cache_state == "live_fill"
    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 1


def test_gate_capture_rechecks_receipt_after_memo_hit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.engine_binding_admission import binding_receipt_path

    _select_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    receipt_path = binding_receipt_path()
    receipt_path.unlink()

    db_path = tmp_path / "pt0-gate-memo-no-receipt.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(sim)
    curve = {
        "source": "gate_liquid_fraction:fallback:synthetic-fake",
        "status": "ok",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    provider_calls = []
    def successful_gate_curve_dispatch(
        reasons,
        *,
        fO2_log,
        repair_notices=None,
        redox_state=None,
    ):
        provider_calls.append(fO2_log)
        return _classified_gate_curve_for_test(sim, curve)

    sim._freeze_gate_curve_from_gate_dispatch = successful_gate_curve_dispatch
    store_calls = []
    persistent_put_calls = []
    original_store = capture._store
    original_put = capture.persistent_store.put

    def record_store(*args, **kwargs):
        store_calls.append((args, kwargs))
        return original_store(*args, **kwargs)

    def record_put(*args, **kwargs):
        persistent_put_calls.append((args, kwargs))
        return original_put(*args, **kwargs)

    monkeypatch.setattr(capture, "_store", record_store)
    monkeypatch.setattr(capture.persistent_store, "put", record_put)

    first = sim._freeze_gate_curve()
    second = sim._freeze_gate_curve()

    assert first == second
    assert len(provider_calls) == 1
    assert store_calls == []
    assert persistent_put_calls == []
    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 0


def test_pt0_gate_capture_with_receipt_covers_fresh_curve_and_memo_hit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _select_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    db_path = tmp_path / "pt0-gate-memo-with-receipt.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(sim)
    curve = {
        "source": "gate_liquid_fraction:fallback:synthetic-fake",
        "status": "ok",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    provider_calls = []
    def successful_gate_curve_dispatch(
        reasons,
        *,
        fO2_log,
        repair_notices=None,
        redox_state=None,
    ):
        provider_calls.append(fO2_log)
        return _classified_gate_curve_for_test(sim, curve)

    sim._freeze_gate_curve_from_gate_dispatch = successful_gate_curve_dispatch
    capture_calls = []
    original_capture = capture.capture_gate_curve

    def record_capture(*args, **kwargs):
        capture_calls.append((args, kwargs))
        return original_capture(*args, **kwargs)

    monkeypatch.setattr(capture, "capture_gate_curve", record_capture)

    first = sim._freeze_gate_curve()
    second = sim._freeze_gate_curve()

    assert first == second
    assert len(provider_calls) == 1
    assert len(capture_calls) == 2
    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 1


def test_pt0_equilibrium_lookup_capture_and_replay_stay_receipt_gated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.engine_binding_admission import (
        EngineBindingAdmissionError,
        binding_receipt_path,
    )

    _select_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    db_path = tmp_path / "pt0-other-artifacts-receipt-gated.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    curve = {
        "source": "gate_liquid_fraction:fallback:synthetic-fake",
        "status": "ok",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    seed_gate_curve_memo_record(sim, curve)
    capture.capture_gate_curve(
        sim,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        curve=curve,
    )
    replay = capture.clone_for_replay()
    assert replay.mode == "replay"
    assert replay.persistent_path == db_path
    assert replay.persistent_store is not capture.persistent_store
    assert replay.entries == capture.entries
    assert replay.entries is not capture.entries
    assert replay.capture_sequence == capture.capture_sequence
    assert replay.capture_sequence is not capture.capture_sequence

    receipt_path = binding_receipt_path()
    receipt_path.unlink()
    result = EquilibriumResult(
        liquid_fraction=0.5,
        vapor_pressures_Pa={"Fe": 1.0},
        status="ok",
    )
    equilibrium_lookups = []
    replay_lookups = []
    replay_gate_lookups = []
    monkeypatch.setattr(
        capture,
        "_lookup_optional",
        lambda *args, **kwargs: equilibrium_lookups.append((args, kwargs)),
    )
    original_lookup = replay._lookup
    original_gate_lookup = replay._lookup_first_available

    def record_replay_lookup(*args, **kwargs):
        replay_lookups.append((args, kwargs))
        return original_lookup(*args, **kwargs)

    def record_replay_gate_lookup(*args, **kwargs):
        replay_gate_lookups.append((args, kwargs))
        return original_gate_lookup(*args, **kwargs)

    monkeypatch.setattr(replay, "_lookup", record_replay_lookup)
    monkeypatch.setattr(
        replay,
        "_lookup_first_available",
        record_replay_gate_lookup,
    )
    store_calls = []
    original_store = capture._store

    def record_store(*args, **kwargs):
        store_calls.append((args, kwargs))
        return original_store(*args, **kwargs)

    monkeypatch.setattr(capture, "_store", record_store)

    assert capture.cached_equilibrium(sim) is None
    capture.capture_equilibrium(sim, result)
    assert store_calls == []
    assert equilibrium_lookups == []
    with pytest.raises(EngineBindingAdmissionError, match="receipt missing"):
        replay.replay_equilibrium(sim)
    with pytest.raises(EngineBindingAdmissionError, match="receipt missing"):
        replay.replay_gate_curve(
            sim,
            fO2_log=sim._compute_intrinsic_melt_fO2(),
        )
    assert replay_lookups == []
    assert replay_gate_lookups == []


def test_pt2_live_write_through_skips_unavailable_equilibrium_cells(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt2-live-write-through.db"
    live = PT0DeterminismStore("capture", db_path=db_path)

    _, live_calls = _run_capped_c2a_with_equilibrium_counter(live)

    assert live_calls > 0
    live_summary = live.summary()
    assert "equilibrium_post_record" not in live_summary[
        "cache_state_counts_by_artifact"
    ]
    assert live_summary["cache_state_counts_by_artifact"][
        "freeze_gate_curve"
    ]["live_fill"] >= 1
    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 0

    cached = PT0DeterminismStore("capture", db_path=db_path)
    with pytest.raises(
        AssertionError,
        match="PT-2 cached live run attempted backend.equilibrate",
    ):
        _run_capped_c2a_with_equilibrium_counter(cached, fail_live=True)


def test_pt2_alphamelts_write_through_populates_then_exact_hits(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt2-alphamelts-write-through.db"
    live = PT0DeterminismStore("capture", db_path=db_path)
    live_provider = _CountingSilicateEquilibriumProvider()

    live_result = _run_authoritative_alphamelts_equilibrium(
        live,
        live_provider,
    )

    assert live_result.status == "ok"
    assert live_provider.calls == 1
    assert live_result.phase_masses_kg == {"liquid": 1.2345}
    assert (
        live_result.alphamelts_diagnostics["engine_version"]
        == "alphamelts-authentic-test"
    )
    live_counts = live.summary()["cache_state_counts_by_artifact"][
        "equilibrium_post_record"
    ]
    assert live_counts["live_fill"] == 1
    with sqlite3.connect(db_path) as conn:
        populated_rows = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM {PT1_EQUILIBRIUM_TABLE}
            WHERE artifact = 'equilibrium_post_record'
            """
        ).fetchone()[0]
        payload_bytes = conn.execute(
            f"""
            SELECT payload_bytes
            FROM {PT1_EQUILIBRIUM_TABLE}
            WHERE artifact = 'equilibrium_post_record'
            """
        ).fetchone()[0]
    assert populated_rows == 1
    assert b"alphamelts-authentic-test" in payload_bytes

    cached = PT0DeterminismStore("capture", db_path=db_path)
    cached_provider = _CountingSilicateEquilibriumProvider(fail_live=True)
    cached_result = _run_authoritative_alphamelts_equilibrium(
        cached,
        cached_provider,
    )

    assert cached_provider.calls == 0
    assert cached_result.status == live_result.status
    assert cached_result.phase_masses_kg == live_result.phase_masses_kg
    assert (
        cached_result.alphamelts_diagnostics["engine_version"]
        == "alphamelts-authentic-test"
    )
    cached_counts = cached.summary()["cache_state_counts_by_artifact"][
        "equilibrium_post_record"
    ]
    assert cached_counts["cached_exact"] == 1
    assert cached_counts["live_fill"] == 0
    cached_summary = cached.summary()
    assert cached_summary["key_drift_histogram"] == {}
    assert (
        cached_summary["key_drift_histogram_scope"]
        == "replay_mode_1_to_1_capture_replay_only"
    )
    assert cached.replay_sequence
    assert cached.capture_sequence == []
    with sqlite3.connect(db_path) as conn:
        rows_after_hit = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM {PT1_EQUILIBRIUM_TABLE}
            WHERE artifact = 'equilibrium_post_record'
            """
        ).fetchone()[0]
    assert rows_after_hit == populated_rows


@pytest.mark.parametrize(
    ("column", "value"),
    (
        ("payload_bytes", b'{"corrupt":true}'),
        ("store_schema_version", "stale-store-schema"),
    ),
)
def test_pt1_verify_on_hit_fails_loudly(
    tmp_path: Path,
    column: str,
    value: bytes | str,
) -> None:
    db_path = tmp_path / "pt1-reduced-real.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    fO2_log = sim._compute_intrinsic_melt_fO2()
    curve = {
        "source": "unit-test",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    seed_gate_curve_memo_record(sim, curve)
    capture.capture_gate_curve(sim, fO2_log=fO2_log, curve=curve)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {column} = ?",
            (value,),
        )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    with pytest.raises(PT1PersistentStoreCorrupt):
        replay.replay_gate_curve(
            replay_sim,
            fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
        )


@pytest.mark.skipif(
    os.environ.get("REGOLITH_PT0_REAL_PROVIDER") != "1",
    reason="set REGOLITH_PT0_REAL_PROVIDER=1 to run the real MAGEMin PT-0 proof",
)
@pytest.mark.skipif(
    not _real_magemin_available(),
    reason="real MAGEMin subprocess backend unavailable",
)
def test_pt0_real_magemin_capped_replay_contract(tmp_path: Path) -> None:
    db_path = tmp_path / "pt1-real-provider.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    live_trace = _run_capped_c2a(capture, max_hours=1)
    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_trace = _run_capped_c2a(replay, max_hours=1, disable_live=True)

    replay_summary = replay.summary()
    assert replay_summary["hits"] == 3
    assert replay_summary["misses"] == 0
    assert replay_summary["key_drift_histogram"] == {}
    assert {
        entry["cache_state"]
        for entry in replay.replay_sequence
    } == {"cached_exact"}
    assert deterministic_result_view(live_trace) == deterministic_result_view(
        replay_trace
    )
    assert live_trace["mass_balance_error_pct"] == pytest.approx(
        replay_trace["mass_balance_error_pct"],
        abs=5e-12,
    )
    assert capture.summary()["capture_calls_by_artifact"]["freeze_gate_curve"] >= 1
    assert capture.summary()["capture_calls_by_artifact"][
        "equilibrium_post_record"
    ] >= 1


def test_tier_ceiling_cached_exact_refuses_physics_bucket_hit(tmp_path: Path) -> None:
    query_key = _c3a_ladder_key(
        "query",
        feo_fraction=0.123446,
        temperature_K=1234.46,
    )
    h40_key = _c3a_ladder_key(
        "h40-row",
        feo_fraction=0.123444,
        temperature_K=1234.44,
    )
    db_path = tmp_path / "tier-exact.sqlite"
    _put_c3a_payload(db_path, h40_key, "h40")

    store = PT0DeterminismStore("capture", db_path=db_path)
    store.cache_tier_ceiling = "cached_exact"
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query_key,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query_key),
    )

    assert payload is None
    assert store.replay_sequence == []


def test_tier_ceiling_cached_physics_bucket_refuses_interpolation(
    tmp_path: Path,
) -> None:
    from tests.test_reduced_real_cache_interpolation import (
        _interpolation_key,
        _put_interpolation_row,
    )

    query = _interpolation_key("query", feo_fraction=0.20, temperature_K=1500.0)
    low = _interpolation_key("low", feo_fraction=0.20, temperature_K=1490.0)
    high = _interpolation_key("high", feo_fraction=0.20, temperature_K=1510.0)
    db_path = tmp_path / "tier-bucket.sqlite"
    _put_interpolation_row(db_path, low, liquid_fraction=0.7, sio_pa=7.0)
    _put_interpolation_row(db_path, high, liquid_fraction=0.71, sio_pa=7.05)

    store = PT0DeterminismStore("capture", db_path=db_path)
    store.cache_tier_ceiling = "cached_physics_bucket"
    payload = store._lookup_optional(
        "equilibrium_post_record",
        query,
        physics_bucket_key=canonical_physics_bucket_key_from_replay_key(query),
    )

    assert payload is None
    assert store.replay_sequence == []


def test_tier_ceiling_default_preserves_pre_c5_lookup_behavior(tmp_path: Path) -> None:
    query_key = _c3a_ladder_key(
        "query",
        feo_fraction=0.123446,
        temperature_K=1234.46,
    )
    h40_key = _c3a_ladder_key(
        "h40-row",
        feo_fraction=0.123444,
        temperature_K=1234.44,
    )
    db_path = tmp_path / "tier-default.sqlite"
    _put_c3a_payload(db_path, h40_key, "h40")

    payload, store = _lookup_c3a_payload(db_path, query_key)

    assert payload["label"] == "h40"
    assert store.cache_tier_ceiling == "cached_interpolated"
    assert store.replay_sequence[-1]["cache_state"] == "cached_physics_bucket"
