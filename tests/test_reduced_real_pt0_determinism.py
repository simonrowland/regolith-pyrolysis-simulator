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
from typing import Any, Mapping, Sequence

import pytest
import yaml

from engines.alphamelts import AlphaMELTSProvider
from scripts.seed_reduced_real_cache import seed_cache
import simulator.reduced_real_determinism as rrd
from tests.pt1_index_oracle import independent_ladder_distance
from simulator.chemistry.kernel import ChemistryIntent
from simulator.chemistry.kernel.capabilities import CapabilityProfile
from simulator.chemistry.kernel.dto import (
    IntentRequest,
    IntentResult,
)
from simulator.chemistry.kernel.provider import ChemistryProvider
from simulator.corpus_version import current_corpus_version
from simulator.fe_redox import (
    KRESS91_FO2_KEY_REFERENCE_T_K,
    FE_FEO_BUFFER_STANDARD,
    REDOX_STATE_REFERENCE_T_K,
    RedoxState,
    kress91_referenced_log_fO2,
)
from simulator.evaporation import EvaporationFluxRefusal
from simulator.config import (
    DEFAULT_ALPHAMELTS_MODEL,
    resolve_alphamelts_python_api_model,
)
from simulator.grind_preflight import (
    GrindSourceGateError,
    assert_strict_vapor_result_store,
)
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
from simulator.physical_constants import (
    CELSIUS_TO_KELVIN_OFFSET,
    MBAR_PER_BAR,
)
from simulator.reduced_real_determinism import (
    ControlQuantization,
    PT0CacheMiss,
    PT0DeterminismStore,
    PT0InvalidControls,
    PT0NonFinitePayload,
    PT1_EQUILIBRIUM_TABLE,
    PT1PersistentEquilibriumStore,
    PT1PersistentStoreCorrupt,
    canonical_physics_bucket_key_from_replay_key,
    canonical_json_bytes,
    canonical_replay_key,
)
from simulator.runner import _attach_composition_projected_liquidus_notice
from simulator.state import CampaignPhase
from tests.chemistry.conftest import _build_sim
from tests.chemistry.test_evaporation_freeze_gate import (
    _install_magemin_subprocess_gate,
    _freeze_gate_redox_state_pair,
    _lunar_composition_projected_diagnostic,
)
from tests.binding_admission_fixtures import (
    register_synthetic_gate_curve_producer,
    seed_gate_curve_memo_record,
)


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _install_interpolation_test_binding_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.engine_binding_admission import BindingIdentity
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
        identity_override=BindingIdentity(
            "thermoengine",
            "MELTSv1.0.2",
            "thermoengine-r1",
            "native",
        ),
        provenance_override={
            "binding_provenance_verifiable": True,
            "test_fixture": (
                "binding_admission_synthetic/synthetic-fake.json"
            ),
            "runtime_version": {
                "tag": "value",
                "value": "thermoengine-deterministic-test-stub",
            },
        },
    )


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


def _capture_pt0_gate_curve(
    db_path: Path,
    *,
    solidus_T_C: float,
    law_disclosures: Any = (),
) -> tuple[PT0DeterminismStore, Any, float, dict[str, Any]]:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(sim)
    fO2_log = sim._compute_intrinsic_melt_fO2()
    curve = {
        "source": "unit-test:codec-transfer",
        "solidus_T_C": solidus_T_C,
        "liquidus_T_C": 1600.0,
        "path": ((solidus_T_C, 0.0), (1600.0, 1.0)),
    }
    seed_gate_curve_memo_record(sim, curve)
    store.capture_gate_curve(
        sim,
        fO2_log=fO2_log,
        curve=curve,
        repair_notices=[],
        law_disclosures=law_disclosures,
    )
    key_hash = str(store.capture_sequence[-1]["hash"])
    entry = store._entries[key_hash]
    payload = copy.deepcopy(entry["payload"])
    assert entry["key"].get("vapor_pressure_provider_selection") == (
        "builtin-vapor-pressure"
    )
    payload["authority"] = {
        "vapor_pressure": _alphamelts_record_authority()["vapor_pressure"]
    }
    payload_bytes = canonical_json_bytes(payload)
    PT1PersistentEquilibriumStore(db_path).put(
        artifact="freeze_gate_curve",
        key=entry["key"],
        key_bytes=str(entry["key_bytes"]).encode("utf-8"),
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
        repair_notices_json=entry["repair_notices_json"],
        law_disclosures=entry["law_disclosures"],
    )
    return store, sim, fO2_log, curve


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
        "runtime_version": {
            "tag": "value",
            "value": "MAGEMin fixture runtime",
            "reason": None,
        },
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


def _select_car_synthetic_gate_curve_binding(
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
        "runtime_version": {
            "tag": "value",
            "value": "MAGEMin fixture runtime",
            "reason": None,
        },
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
        lambda _identity, _sim, _backend=None: provenance,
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
            "vapor_pressure_provider_selection": "test-vapor-provider",
            "sulfur_side": {},
            "model": {},
        },
        {
            "curve": {
                "source": "gate_liquid_fraction",
                "solidus_T_C": 1000.0,
                "liquidus_T_C": 1200.0,
                "path": [
                    {"temperature_C": 1000.0, "liquid_fraction": 0.0},
                    {"temperature_C": 1200.0, "liquid_fraction": 1.0},
                ],
                "is_liquidus_floor": False,
            },
        },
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


def test_memory_recapture_replaces_bad_notices_and_empty_notice_hit_sets_collector():
    capture = PT0DeterminismStore("capture")
    key, payload = _repair_notice_test_record()
    capture._store(
        "freeze_gate_curve",
        key,
        payload,
        repair_notices=[{"kind": "old"}],
        law_disclosures=[],
    )
    key_hash = rrd._sha256(canonical_json_bytes(key))
    capture._entries[key_hash]["repair_notices_json"] = "["

    with pytest.raises(PT1PersistentStoreCorrupt, match="repair_notices_json"):
        _store_repair_notice_test_record(capture, notices=[])

    valid = PT0DeterminismStore("capture")
    _store_repair_notice_test_record(valid, notices=[])
    replay = PT0DeterminismStore("replay")
    replay._entries[key_hash] = copy.deepcopy(valid._entries[key_hash])
    replayed_payload, replayed_notices = _replay_repair_notice_test_record(replay)
    assert replayed_payload == payload
    assert replayed_notices == []
    assert replay.hits == 1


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
    assert 'gate_curve_codec_version' not in key
    request_key = key
    key_hash = _key_hash(request_key)
    fine_key = _freeze_gate_key(control_quantization=ControlQuantization.PRODUCTION)
    fine_request_key = fine_key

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
    # The PT-0 gate-curve codec version is pinned separately so its authorized
    # payload migration does not re-pin this production request identity.
    assert key_hash == "4cee08747e68f2c46df68ef2fbbe4b5141cd1395c9345d8315daa83305d5a2df"
    assert canonical_json_bytes(fine_key) == canonical_json_bytes(key)
    assert _key_hash(fine_request_key) == key_hash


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
        for entry in store._entries.values()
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

        def equilibrate(self, *, composition_mol_by_account=None):
            raise AssertionError(
                "the registered equilibrium fixture provider must handle the solve"
            )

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
    assert _key_hash(base) == (
        "79d74e79f9f00d458f048acbcd1da25f19cad645d0d0efc8f060cba22dd9373d"
    )
    assert thermoengine["model"]["mode"] == "thermoengine"
    assert "engine_version" not in next_engine["model"]
    assert _key_hash(base) != _key_hash(thermoengine)
    assert _key_hash(base) == _key_hash(next_engine)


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
    # Studio-2 canonical hashes at 35c987e96 after keying on submitted inputs.
    key, _authority = _alphamelts_pt0_identity(model, mode="python_api")

    actual_hash = hashlib.sha256(rrd.canonical_json_bytes(key)).hexdigest()
    assert actual_hash == expected_hash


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
    actual_hash = hashlib.sha256(rrd.canonical_json_bytes(key)).hexdigest()

    # Studio-2 canonical hashes at 35c987e96 after identity was narrowed to
    # submitted provider inputs. The cached-real fixture has no PT-0 store,
    # while the live fixture uses fine PT-0 quantization; their submitted oxide
    # values differ by a few last-place digits, so those replay identities must
    # differ even though their backend model fields match.
    assert actual_hash == expected_hash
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


def test_magemin_freeze_gate_memo_key_preserves_extrapolated_boundary_identity() -> None:
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    sim = _build_pt0_sim(PT0DeterminismStore("capture"))
    sim._liquid_fraction_provider = "magemin"
    def key_for(sio2_wt_pct: float):
        composition_wt_pct = {
            "SiO2": sio2_wt_pct,
            "MgO": 100.0 - sio2_wt_pct,
        }
        mol_by_species = {
            species: amount
            / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            "process.cleaned_melt",
            mol_by_species,
            source="b-1225 freeze-gate cache boundary pin",
            material_origin="feedstock",
        )
        sim.atom_ledger = ledger
        key, reason = sim._freeze_gate_cache_key_and_domain(
            pressure_bar=1.0,
            fO2_log=-9.0,
        )
        return (
            key,
            reason,
            composition_wt_pct,
            sim._freeze_gate_current_magemin_domain_identity,
        )

    inside, inside_reason, _inside_composition, inside_identity = key_for(30.001)
    # PT-0 capture uses six significant figures before the gate sees this
    # binary bulk. d-447 keeps positive 29.999 wt% silica on the flagged
    # extrapolation path even though both compositions share a quantized key.
    outside, outside_reason, outside_composition, outside_identity = key_for(
        29.999
    )

    from engines.magemin.domain import MAGEMinDomainGate

    valid, warnings, reason = MAGEMinDomainGate.validate_with_reason(
        outside_composition
    )

    assert inside.composition_mol_fractions == outside.composition_mol_fractions
    assert inside_reason is None
    assert outside_reason is None
    assert inside_identity.silica_verdict == 'in_band'
    assert outside_identity.silica_verdict == 'extrapolated'
    assert not inside_identity.matches(outside_identity)
    assert valid is True
    assert reason is None
    assert any(
        "authority=extrapolated" in warning
        and "certified_band=SiO2 [30, 80] wt%" in warning
        for warning in warnings
    )
    assert inside != outside


def test_magemin_freeze_gate_key_carries_projection_threshold_verdict(
    monkeypatch,
) -> None:
    from engines.magemin.domain import MAGEMinDomainGate
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    sim = _build_pt0_sim(PT0DeterminismStore("capture"))
    sim._liquid_fraction_provider = "magemin"
    gate_inputs = []
    original_validate = MAGEMinDomainGate.validate_with_reason

    def capture_exact_gate_input(composition_wt_pct):
        gate_inputs.append(dict(composition_wt_pct))
        return original_validate(composition_wt_pct)

    monkeypatch.setattr(
        MAGEMinDomainGate,
        "validate_with_reason",
        staticmethod(capture_exact_gate_input),
    )

    def key_for(p2o5_wt_pct: float):
        composition_wt_pct = {
            "SiO2": 50.0,
            "MgO": 50.0 - p2o5_wt_pct,
            "P2O5": p2o5_wt_pct,
        }
        mol_by_species = {
            species: amount
            / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            "process.cleaned_melt",
            mol_by_species,
            source="b-1225 database projection threshold pin",
            material_origin="feedstock",
        )
        sim.atom_ledger = ledger
        key = sim._freeze_gate_cache_key_and_domain(
            pressure_bar=1.0,
            fO2_log=-9.0,
        )[0]
        return key, sim._freeze_gate_current_magemin_domain_identity

    admitted, admitted_identity = key_for(0.999)
    refused, refused_identity = key_for(1.001)

    assert admitted.composition_mol_fractions == (
        refused.composition_mol_fractions
    )
    assert admitted_identity.projection_threshold_verdict == 'clear'
    assert refused_identity.projection_threshold_verdict == 'refused'
    assert refused_identity.refusal_reason.startswith(
        "composition_projected_over_threshold:"
    )
    assert admitted != refused
    # The exact submitted P2O5 bulk reaches the live domain gate before the
    # subsequent ig-order projection drops it.
    assert len(gate_inputs) == 4
    assert "P2O5" in gate_inputs[0]
    assert "P2O5" not in gate_inputs[1]
    assert "P2O5" in gate_inputs[2]
    assert "P2O5" not in gate_inputs[3]
    submitted_p2o5 = [
        float(bulk["P2O5"])
        for bulk in gate_inputs
        if "P2O5" in bulk
    ]
    assert len(submitted_p2o5) == 2
    assert submitted_p2o5[0] < 1.0 < submitted_p2o5[1]
    assert any("P2O5" not in bulk for bulk in gate_inputs)


def test_magemin_freeze_gate_projection_threshold_uses_ferric_folded_bulk():
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    sim = _build_pt0_sim(PT0DeterminismStore("capture"))
    sim._liquid_fraction_provider = "magemin"

    def identity_for(p2o5_wt_pct: float):
        composition_wt_pct = {
            "SiO2": 50.0,
            "Fe2O3": 10.0,
            "MgO": 40.0 - p2o5_wt_pct,
            "P2O5": p2o5_wt_pct,
        }
        composition_mol = {
            species: amount
            / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            "process.cleaned_melt",
            composition_mol,
            source="r23 ferric projection-threshold regression",
            material_origin="feedstock",
        )
        sim.atom_ledger = ledger
        sim._freeze_gate_cache_key_and_domain(
            pressure_bar=1.0,
            fO2_log=-9.0,
        )
        return sim._freeze_gate_current_magemin_domain_identity

    below_threshold = identity_for(0.985)
    above_threshold = identity_for(0.995)

    assert below_threshold.projection_threshold_verdict == "clear"
    assert above_threshold.projection_threshold_verdict == "refused"
    assert above_threshold.refusal_reason.startswith(
        "composition_projected_over_threshold:"
    )
    assert not below_threshold.matches(above_threshold)


@pytest.mark.parametrize(
    "sio2_wt_pct",
    [[], [30.0], [30.0, "80"], [10**400, 80.0], [0.0, 100.0]],
    ids=["empty", "wrong-arity", "non-numeric", "float-overflow", "wrong-band"],
)
def test_gate_replay_rejects_malformed_required_silica_diagnostic(
    sio2_wt_pct,
):
    store = PT0DeterminismStore("capture")
    from simulator.evaporation import _FlaggedFreezeGateCurveCacheKey
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    def key_with_required_identity():
        key = _freeze_gate_key()
        original = key["freeze_gate_cache_key"]
        identity = MAGEMinDomainIdentity(
            "extrapolated", "clear", (30.0, 80.0), None,
        )
        return {
            **key,
            "freeze_gate_cache_key": _FlaggedFreezeGateCurveCacheKey(
                schema=original.schema,
                pressure_bar=original.pressure_bar,
                fO2_log=original.fO2_log,
                composition_mol_fractions=original.composition_mol_fractions,
                water_mol_fraction=original.water_mol_fraction,
                formula_registry_digest=original.formula_registry_digest,
                inert_species=original.inert_species,
                magemin_domain_identity=identity,
                redox_state_identity=original.redox_state_identity,
            ),
        }

    valid_key = key_with_required_identity()
    valid_payload = {
        "curve": {
            "source": "gate_liquid_fraction",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1300.0,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1300.0, "liquid_fraction": 1.0},
            ],
            "authority": "extrapolated",
            "certified_band": {"sio2_wt_pct": [30.0, 80.0]},
            "is_liquidus_floor": False,
        },
    }
    store._store(
        "freeze_gate_curve",
        valid_key,
        valid_payload,
        law_disclosures=[],
    )
    assert store._lookup_first_available(
        "freeze_gate_curve",
        (valid_key,),
    ) == valid_payload

    key = {
        **valid_key,
        "replay_identity": f"malformed-silica-diagnostic-{sio2_wt_pct!r}",
    }
    store._store(
        "freeze_gate_curve",
        key,
        {
            "curve": {
                "source": "gate_liquid_fraction",
                "solidus_T_C": 1200.0,
                "liquidus_T_C": 1300.0,
                "path": [
                    {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                    {"temperature_C": 1300.0, "liquid_fraction": 1.0},
                ],
                "authority": "extrapolated",
                "certified_band": {"sio2_wt_pct": sio2_wt_pct},
                "is_liquidus_floor": False,
            },
        },
        law_disclosures=[],
    )

    with pytest.raises(PT0CacheMiss):
        store._lookup_first_available(
            "freeze_gate_curve",
            (key,),
        )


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
    # Studio-2 canonical bytes at 35c987e96 after gate keys began embedding the
    # owner freeze-gate provider-input identity.
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim._register_freeze_gate_liquid_fraction_providers()
    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    provider._backend = SimpleNamespace(_database="ig")
    magemin_key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        fe_redox_policy="intrinsic",
    )
    assert 'gate_curve_codec_version' not in magemin_key
    magemin_bytes = canonical_json_bytes(magemin_key)
    assert len(magemin_bytes) == 1319
    assert hashlib.sha256(magemin_bytes).hexdigest() == (
        "00f40658d0a344757029e661d4574a75c72b13521066689f205e6194a5dcea0a"
    )

    generic_store = PT0DeterminismStore("capture")
    generic_sim = _build_pt0_sim(generic_store)
    generic_key = generic_store._equilibrium_key(generic_sim)
    generic_bytes = canonical_json_bytes(generic_key)
    assert generic_key["namespace_id"] == "internal-analytical:equilibrium-composite"
    assert len(generic_bytes) == 1687
    assert hashlib.sha256(generic_bytes).hexdigest() == (
        "f23032fcd2ddba188fccad867d238b352c63e4ca53b77c3dc643baae0af422f9"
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
                "is_liquidus_floor": False,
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
        "is_liquidus_floor": False,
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


def _put_c3a_payload(
    db_path: Path,
    key: dict,
    label: str,
    *,
    include_live_vapor_provenance: bool = False,
) -> None:
    vapor_sources = (
        {"Na": "builtin_authoritative"}
        if include_live_vapor_provenance
        else {}
    )
    payload = {
        "authority": _alphamelts_record_authority(),
        "equilibrium_result": {
            "status": "ok",
            "temperature_C": 1200.0,
            "pressure_bar": 0.001,
            "diagnostics": {},
            "liquid_fraction": 0.5,
            "phase_assemblage_available": True,
            "phase_masses_kg": {},
            "liquid_composition_wt_pct": {},
            "liquidus_T_C": 1300.0,
            "vapor_pressures_Pa": {"Na": 1.0},
            "vapor_pressures_source": vapor_sources,
            "activity_coefficients": {},
            "warnings": [],
        },
        "last_vapor_pressures_source": vapor_sources,
        "last_vapor_pressure_diagnostic": {},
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


def test_equilibrium_cache_hits_refresh_feo_liquidus_qualification(
    tmp_path: Path,
):
    from simulator.fe_redox import (
        LiquidFeODomain,
        calphad_ferrous_feo_activity_diagnostic,
    )
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity
    from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET

    db_path = tmp_path / 'equilibrium-feo-domain.sqlite'
    capture = PT0DeterminismStore('capture', db_path=db_path)
    capture_sim, result = _pt0_equilibrium_capture_context(capture)
    temperature_K = (
        float(result.temperature_C) + CELSIUS_TO_KELVIN_OFFSET
    )
    identity = MAGEMinDomainIdentity(
        'in_band', 'not_applicable', None, None,
    )
    measured_domain = LiquidFeODomain(
        below_liquidus=True,
        temperature_K=temperature_K,
        liquidus_T_C=float(result.temperature_C) + 100.0,
        solidus_T_C=float(result.temperature_C) - 100.0,
        source='liquidus_solidus:alphamelts:test',
        domain_identity=identity,
    )
    domains = [measured_domain]
    capture_sim.liquid_feo_domain_at = lambda _temperature_K: domains[0]
    captured_activity = calphad_ferrous_feo_activity_diagnostic(
        comp_wt=capture_sim.melt.composition_wt_pct(),
        fO2_log=float(capture_sim._compute_intrinsic_melt_fO2()),
        T_K=temperature_K,
        pressure_bar=float(result.pressure_bar),
        liquid_domain=measured_domain,
    )
    result.diagnostics = {'a_FeO_calphad': captured_activity}
    capture.capture_equilibrium(capture_sim, result)
    captured_key = capture._equilibrium_key(capture_sim)

    no_pin_domain = LiquidFeODomain(
        below_liquidus=None,
        temperature_K=temperature_K,
        liquidus_T_C=None,
        solidus_T_C=None,
        source='none:liquidus_gate_not_established',
        domain_identity=identity,
        liquidus_unknown=True,
    )
    domains[0] = no_pin_domain
    no_pin_hit = capture.cached_equilibrium(capture_sim)
    assert no_pin_hit is not None
    assert capture._equilibrium_key(capture_sim) == captured_key
    no_pin_activity = no_pin_hit.diagnostics['a_FeO_calphad']
    assert no_pin_activity['a_FeO_authoritative'] == (
        captured_activity['a_FeO_authoritative']
    )
    assert [notice['kind'] for notice in no_pin_activity['notices']] == [
        'liquidus_unknown',
    ]
    assert no_pin_activity['notices'][0]['source'] == (
        'none:liquidus_gate_not_established'
    )

    floor_domain = LiquidFeODomain(
        below_liquidus=None,
        temperature_K=temperature_K,
        liquidus_T_C=1200.0,
        solidus_T_C=1200.0,
        source='kress91_liquid_calibration_floor',
        domain_identity=identity,
        liquidus_unknown=True,
    )
    domains[0] = floor_domain
    floor_hit = capture.cached_equilibrium(capture_sim)
    assert floor_hit is not None
    assert capture._equilibrium_key(capture_sim) == captured_key
    floor_activity = floor_hit.diagnostics['a_FeO_calphad']
    assert floor_activity['a_FeO_authoritative'] == (
        captured_activity['a_FeO_authoritative']
    )
    assert [notice['kind'] for notice in floor_activity['notices']] == [
        'liquidus_unknown',
    ]
    assert floor_activity['notices'][0]['source'] == (
        'kress91_liquid_calibration_floor'
    )

    replay = PT0DeterminismStore('replay', db_path=db_path)
    replay_sim, _ = _pt0_equilibrium_capture_context(replay)
    replay_sim.liquid_feo_domain_at = lambda _temperature_K: floor_domain
    replayed = replay.replay_equilibrium(replay_sim)
    assert replay._equilibrium_key(replay_sim) == captured_key
    replayed_activity = replayed.diagnostics['a_FeO_calphad']
    assert replayed_activity['a_FeO_authoritative'] == (
        captured_activity['a_FeO_authoritative']
    )
    assert [notice['kind'] for notice in replayed_activity['notices']] == [
        'liquidus_unknown',
    ]
    assert replayed_activity['notices'][0]['source'] == (
        'kress91_liquid_calibration_floor'
    )


def test_equilibrium_capture_strips_read_time_feo_qualification(
    tmp_path: Path,
):
    from simulator.fe_redox import calphad_ferrous_feo_activity_diagnostic

    store = PT0DeterminismStore(
        'capture',
        db_path=tmp_path / 'equilibrium-feo-capture-domain.sqlite',
    )
    sim, result = _pt0_equilibrium_capture_context(store)
    sim._liquid_fraction_provider = 'analytical'
    temperature_K = float(result.temperature_C) + 273.15
    measured_curve = {
        'source': 'gate_liquid_fraction:fallback:internal-analytical',
        'solidus_T_C': float(result.temperature_C) - 100.0,
        'liquidus_T_C': float(result.temperature_C) + 100.0,
        'path': (
            (float(result.temperature_C) - 100.0, 0.0),
            (float(result.temperature_C) + 100.0, 1.0),
        ),
        'is_liquidus_floor': False,
    }
    sim._melt_redox_gate_authority_this_tick = seed_gate_curve_memo_record(
        sim, measured_curve
    )
    sim._melt_redox_gate_authority_tick_hour = int(sim.melt.hour)
    sim._melt_redox_gate_authority_tick_verdict_identity = None

    def capture_with_current_domain():
        domain = sim.liquid_feo_domain_at(temperature_K)
        result.diagnostics = {
            'a_FeO_calphad': calphad_ferrous_feo_activity_diagnostic(
                comp_wt=sim.melt.composition_wt_pct(),
                fO2_log=float(sim._compute_intrinsic_melt_fO2()),
                T_K=temperature_K,
                pressure_bar=float(result.pressure_bar),
                liquid_domain=domain,
            ),
        }
        payload = rrd.equilibrium_payload(sim, result)
        store.capture_equilibrium(sim, result)
        return payload

    measured_payload = capture_with_current_domain()
    measured_notices = result.diagnostics['a_FeO_calphad']['notices']
    assert measured_notices
    for name in (
        '_liquid_feo_resolved_curve_hour',
        '_liquid_feo_resolved_curve',
        '_liquid_feo_resolved_curve_domain_identity',
    ):
        if hasattr(sim, name):
            delattr(sim, name)
    sim._melt_redox_gate_authority_tick_hour = None
    sim._melt_redox_gate_authority_this_tick = object()

    assert sim.liquid_feo_domain_at(temperature_K) is None
    unknown_payload = capture_with_current_domain()
    unknown_notices = result.diagnostics['a_FeO_calphad'].get('notices')
    assert unknown_notices is None
    assert rrd._sha256(rrd.canonical_json_bytes(measured_payload)) == (
        rrd._sha256(rrd.canonical_json_bytes(unknown_payload))
    )
    stored_diagnostic = unknown_payload['equilibrium_result']['diagnostics'][
        'a_FeO_calphad'
    ]
    assert 'notices' not in stored_diagnostic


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


def test_pt1_strict_vapor_policy_rejects_builtin_fallback_exact_hit(
    tmp_path: Path,
) -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record",
        sim,
        result,
    )
    payload["last_vapor_pressures_source"] = {"SiO": "builtin_fallback"}
    key["vapor_pressure_provider_selection"] = "builtin_authoritative"
    payload["authority"]["vapor_pressure"] = {
        "resolved_provider_id": "builtin_authoritative",
        "resolved_role": "authoritative",
        "authoritative_provider_id": "builtin_authoritative",
        "fallback_provider_id": None,
        "fallback_allowed": False,
        "model": None,
        "mode": None,
    }
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    db_path = tmp_path / "strict-pt1.sqlite"
    writer = rrd.PT1PersistentEquilibriumStore(db_path)
    writer.put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=hashlib.sha256(key_bytes).hexdigest(),
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )

    strict_reader = rrd.PT1PersistentEquilibriumStore(
        db_path,
        strict_vapor_gate=True,
    )
    with pytest.raises(GrindSourceGateError, match="builtin_fallback"):
        strict_reader.get(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=hashlib.sha256(key_bytes).hexdigest(),
        )
    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 1


@pytest.mark.parametrize("reader", ("bucket", "ladder", "interpolation"))
def test_pt1_strict_vapor_policy_rejects_fallback_on_approximate_readers(
    tmp_path: Path,
    reader: str,
) -> None:
    key = _put_strict_pt1_equilibrium_row(
        tmp_path / f"strict-pt1-{reader}.sqlite",
        source="builtin_fallback",
    )
    db_path = tmp_path / f"strict-pt1-{reader}.sqlite"
    strict_reader = rrd.PT1PersistentEquilibriumStore(
        db_path,
        strict_vapor_gate=True,
    )

    with pytest.raises(GrindSourceGateError, match="builtin_fallback"):
        if reader == "bucket":
            bucket_key = rrd.canonical_physics_bucket_key_from_replay_key(key)
            bucket_bytes = canonical_json_bytes(bucket_key)
            strict_reader.get_by_physics_bucket(
                artifact="equilibrium_post_record",
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=hashlib.sha256(bucket_bytes).hexdigest(),
            )
        elif reader == "ladder":
            rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                key,
                "h40",
            )
            rung_bytes = canonical_json_bytes(rung_key)
            strict_reader.get_by_physics_ladder_bucket(
                artifact="equilibrium_post_record",
                rung_tag="h40",
                rung_key=rung_key,
                rung_hash=hashlib.sha256(rung_bytes).hexdigest(),
            )
        else:
            bucket_key = rrd.canonical_physics_bucket_key_from_replay_key(key)
            strict_reader.list_interpolation_candidates(
                artifact="equilibrium_post_record",
                replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
            )
    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 1


def test_strict_preflight_counts_current_pt1_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "strict-pt1-summary.sqlite"
    _put_strict_pt1_equilibrium_row(db_path, source="builtin_authoritative")

    summary = assert_strict_vapor_result_store(
        db_path,
        lambda _path, _payload: (None, None),
        strict_vapor_gate=True,
    )

    assert summary == {"rows": 1, "vapor_active_rows": 1, "source_reports": 1}


def test_strict_preflight_rejects_current_pt1_bad_payload_checksum(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-pt1-bad-payload-checksum.sqlite"
    _put_strict_pt1_equilibrium_row(db_path, source="builtin_authoritative")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET payload_sha256 = ?",
            ("0" * 64,),
        )

    with pytest.raises(GrindSourceGateError, match="stored row is corrupt"):
        assert_strict_vapor_result_store(
            db_path,
            lambda _path, _payload: (None, None),
            strict_vapor_gate=True,
        )


def test_strict_preflight_rejects_pre_codec_pt1_bad_payload_checksum(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-pt1-pre-codec-bad-payload-checksum.sqlite"
    _put_strict_pt1_equilibrium_row(db_path, source="builtin_authoritative")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_codec_version"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET payload_sha256 = ?",
            ("0" * 64,),
        )

    with pytest.raises(GrindSourceGateError, match="stored row is corrupt"):
        assert_strict_vapor_result_store(
            db_path,
            lambda _path, _payload: (None, None),
            strict_vapor_gate=True,
        )


def _put_strict_pt1_equilibrium_row(db_path: Path, *, source: str) -> dict[str, Any]:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record",
        sim,
        result,
    )
    payload["last_vapor_pressures_source"] = {"SiO": source}
    key["vapor_pressure_provider_selection"] = "builtin_authoritative"
    payload["authority"]["vapor_pressure"] = {
        "resolved_provider_id": "builtin_authoritative",
        "resolved_role": "authoritative",
        "authoritative_provider_id": "builtin_authoritative",
        "fallback_provider_id": None,
        "fallback_allowed": False,
        "model": None,
        "mode": None,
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
    return key


@pytest.mark.parametrize("bad_input", ("control_name", "key_bytes"))
def test_pt1_put_refuses_raw_unindexable_key_inputs_with_typed_error(
    tmp_path: Path,
    bad_input: str,
) -> None:
    key = _freeze_gate_key()
    key_bytes: Any = canonical_json_bytes(key)
    if bad_input == "control_name":
        key["controls"][7] = 1.0
        key_bytes = canonical_json_bytes(key)
    else:
        key_bytes = "not-bytes"
    payload = _valid_test_gate_payload()
    payload_bytes = canonical_json_bytes(payload)
    db_path = tmp_path / f"pt1-invalid-key-{bad_input}.sqlite"
    store = PT1PersistentEquilibriumStore(db_path)

    with pytest.raises(rrd.UncacheableKey):
        store.put(
            artifact="freeze_gate_curve",
            key=key,
            key_bytes=key_bytes,
            key_hash=rrd._sha256(canonical_json_bytes(key)),
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=rrd._sha256(payload_bytes),
        )

    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 0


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
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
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
    record["law_disclosures"] = []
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


def test_same_hour_buffer_replay_refresh_keeps_redox_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.engine_binding_admission import write_gate_curve_memo_record

    _select_car_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    scalar_fO2_log = -9.0
    state, _other_state = _freeze_gate_redox_state_pair(
        distinct_buffers=True,
        monkeypatch=monkeypatch,
    )
    db_path = tmp_path / "same-hour-buffer-refresh.db"
    first_pressure_bar = 1.0
    second_pressure_bar = 1.01

    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = _build_pt0_sim(capture)
    capture_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(capture_sim)
    capture_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = scalar_fO2_log
    capture_sim.melt.oxygen_reservoir.reference_T_K = (
        REDOX_STATE_REFERENCE_T_K
    )
    capture_sim._sync_oxygen_reservoir_mirror()

    def capture_at_pressure(pressure_bar: float, liquidus_T_C: float) -> None:
        capture_sim.melt.p_total_mbar = pressure_bar * MBAR_PER_BAR
        curve = {
            "source": "gate_liquid_fraction:fallback:magemin-shadow",
            "status": "ok",
            "solidus_T_C": 1210.0,
            "liquidus_T_C": liquidus_T_C,
            "path": ((1210.0, 0.0), (liquidus_T_C, 1.0)),
        }
        record = write_gate_curve_memo_record(
            capture_sim,
            curve,
            redox_state=state,
            provider_outcome=rrd.gate_curve_provider_outcome_for_status("ok"),
        )
        record["law_disclosures"] = []
        record["key"] = capture_sim._freeze_gate_cache_key(
            pressure_bar=pressure_bar,
            fO2_log=capture_sim._freeze_gate_redox_key_fO2_log(
                fO2_log=scalar_fO2_log,
            ),
            redox_state=state,
        )
        capture_sim._freeze_gate_liquid_fraction_cache = record
        capture.capture_gate_curve(
            capture_sim,
            fO2_log=scalar_fO2_log,
            curve=curve,
            redox_state=state,
            law_disclosures=[],
        )

    capture_at_pressure(first_pressure_bar, 1320.0)
    capture_at_pressure(second_pressure_bar, 1330.0)

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)
    replay_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = scalar_fO2_log
    replay_sim.melt.oxygen_reservoir.reference_T_K = (
        REDOX_STATE_REFERENCE_T_K
    )
    replay_sim._sync_oxygen_reservoir_mirror()
    replay_sim.melt.p_total_mbar = first_pressure_bar * MBAR_PER_BAR
    replay_sim._freeze_gate_cache_key_and_domain(
        pressure_bar=first_pressure_bar,
        fO2_log=scalar_fO2_log,
        redox_state=state,
    )
    initial_curve = replay.replay_gate_curve(
        replay_sim,
        fO2_log=scalar_fO2_log,
        redox_state=state,
    )
    assert initial_curve["liquidus_T_C"] == 1320.0
    assert replay_sim._liquid_feo_resolved_curve_redox_state == state

    provider_calls: list[ChemistryIntent] = []

    def unexpected_live_dispatch(intent, *_args, **_kwargs):
        provider_calls.append(intent)
        raise AssertionError("same-hour buffer refresh should replay PT-0")

    monkeypatch.setattr(
        replay_sim,
        "_freeze_gate_curve_from_gate_dispatch",
        unexpected_live_dispatch,
    )
    replay_sim.melt.p_total_mbar = second_pressure_bar * MBAR_PER_BAR
    refreshed_domain = replay_sim.liquid_feo_domain_at(
        1500.0 + CELSIUS_TO_KELVIN_OFFSET
    )

    assert refreshed_domain.liquidus_T_C == 1330.0
    assert replay.hits == 2
    assert provider_calls == []
    assert replay_sim._liquid_feo_resolved_curve_redox_state == state


def test_typed_kress_floor_pin_tracks_same_hour_control_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    scalar_fO2_log = -9.0
    state, _other_state = _freeze_gate_redox_state_pair(
        distinct_buffers=True,
        monkeypatch=monkeypatch,
    )
    store = PT0DeterminismStore("replay")
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(sim)
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = scalar_fO2_log
    sim.melt.oxygen_reservoir.reference_T_K = REDOX_STATE_REFERENCE_T_K
    sim._sync_oxygen_reservoir_mirror()
    identity = MAGEMinDomainIdentity("in_band", "clear", None, None)
    sim._freeze_gate_current_magemin_domain_identity = identity
    floor = sim._melt_redox_liquidus_floor_fallback(
        source="none:liquidus_unavailable",
        reason="test provider refusal",
        liquidus_status="unavailable",
        redox_state=state,
    )
    monkeypatch.setattr(
        sim,
        "_melt_redox_liquidus_gate_record",
        lambda **_kwargs: floor,
    )
    monkeypatch.setattr(
        sim,
        "_melt_redox_gate_current_pin_verdict",
        lambda: (identity, True),
    )

    assert sim._establish_melt_redox_gate_authority_for_current_hour(
        redox_state=state,
    ) is floor
    assert sim._liquid_feo_resolved_curve is floor
    assert sim._liquid_feo_resolved_curve_redox_state == state
    fO2_log, redox_state_kwargs = sim._liquid_feo_current_gate_redox_inputs()
    store._refresh_gate_curve_replay_key(
        sim,
        fO2_log=fO2_log,
        **redox_state_kwargs,
    )
    assert sim._liquid_feo_resolved_curve_replay_key is not None

    sim.melt.p_total_mbar += 10.0
    fO2_log, redox_state_kwargs = sim._liquid_feo_current_gate_redox_inputs()
    assert store._gate_curve_replay_key_changed(
        sim,
        fO2_log=fO2_log,
        **redox_state_kwargs,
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


def test_pt0_bucket_lookup_skips_corruption_from_another_bucket(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt0-other-bucket-corruption.sqlite"
    store = PT0DeterminismStore("capture", db_path=db_path)
    key_a = _freeze_gate_key()
    key_b = copy.deepcopy(key_a)
    key_b["controls"]["T_K"] += 1.0
    payload = _valid_test_gate_payload()
    store._store("freeze_gate_curve", key_a, payload, law_disclosures=[])
    store._store("freeze_gate_curve", key_b, payload, law_disclosures=[])
    key_hash_a = _key_hash(key_a)
    key_hash_b = _key_hash(key_b)
    store._entries[key_hash_a]["payload"]["curve"]["liquidus_T_C"] += 1.0
    del store._entries[key_hash_b]

    bucket_key = canonical_physics_bucket_key_from_replay_key(key_b)
    hit = store._entry_for_physics_bucket(
        "freeze_gate_curve",
        bucket_key,
        query_key=key_b,
    )

    assert hit is not None
    assert hit[0]["key_hash"] == key_hash_b


def test_pt0_bucket_admission_hashes_the_stored_key_bytes() -> None:
    store = PT0DeterminismStore("capture")
    key = _freeze_gate_key()
    store._store(
        "freeze_gate_curve",
        key,
        _valid_test_gate_payload(),
        law_disclosures=[],
    )
    original_hash = _key_hash(key)
    forged_hash = "f" * 64
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_hash = _key_hash(bucket_key)
    entry = store._entries.pop(original_hash)
    entry["key_hash"] = forged_hash
    store._entries[forged_hash] = entry
    store.physics_bucket_entries[bucket_hash] = forged_hash

    with pytest.raises(rrd.PT0CacheCollision, match="key bytes hash mismatch"):
        store._entry_for_physics_bucket(
            "freeze_gate_curve",
            bucket_key,
            query_key=key,
        )


@pytest.mark.parametrize("route", ("selected", "scan"))
@pytest.mark.parametrize("entry", (["bad row"], 7), ids=("list", "scalar"))
def test_pt0_bucket_routes_reject_non_mapping_entries(
    route: str,
    entry: Any,
) -> None:
    store = PT0DeterminismStore("capture")
    key = _freeze_gate_key()
    key_hash = _key_hash(key)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_hash = _key_hash(bucket_key)
    store._entries[key_hash] = entry
    if route == "selected":
        store.physics_bucket_entries[bucket_hash] = key_hash

    with pytest.raises(
        rrd.PT0CacheCollision,
        match="stored row envelope must be a mapping",
    ):
        store._entry_for_physics_bucket(
            "freeze_gate_curve",
            bucket_key,
            query_key=key,
        )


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
    source_vector = rrd.dependency_vector_from_replay_key(source_key)
    query_vector = rrd.dependency_vector_from_replay_key(query_key)
    assert source_vector is not None
    assert query_vector is not None
    assert source_vector["model"] != query_vector["model"]
    decoded_source = rrd._decode_payload_for_admission(
        "equilibrium_post_record",
        source_entry["payload"],
        payload_codec_version=source_entry["payload_codec_version"],
        keys=(source_key,),
    )
    assert decoded_source is not None
    monkeypatch.setattr(
        capture,
        "_entry_for_key",
        lambda *_args, **_kwargs: (source_entry, decoded_source),
    )

    with pytest.raises(PT0CacheMiss):
        capture._lookup("equilibrium_post_record", query_key)

    assert capture.hits == 0


def test_pt0_exact_route_refuses_incomplete_dependency_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    source_key = capture.capture_sequence[-1]["key"]
    source_entry = capture.entries[_key_hash(source_key)]
    query_key = copy.deepcopy(source_key)
    assert "sulfur_side" in query_key
    query_key.pop("sulfur_side")
    decoded_source = rrd._decode_payload_for_admission(
        "equilibrium_post_record",
        source_entry["payload"],
        payload_codec_version=source_entry["payload_codec_version"],
        keys=(source_key,),
    )
    assert decoded_source is not None
    monkeypatch.setattr(
        capture,
        "_entry_for_key",
        lambda *_args, **_kwargs: (source_entry, decoded_source),
    )

    with pytest.raises(PT0CacheMiss):
        capture._lookup("equilibrium_post_record", query_key)

    assert capture.hits == 0


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_unknown_disclosure_blocks_hit_without_licensing_replacement(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = (
        tmp_path / "unknown-disclosure-no-replacement.sqlite"
        if persistent
        else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    artifact = "equilibrium_post_record"
    original_payload = rrd.canonical_replay_output_projection(
        artifact,
        sim,
        result,
    )
    capture._store(artifact, key, original_payload, law_disclosures=[])
    key_hash = _key_hash(key)

    if persistent:
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET law_disclosures_json = ? WHERE key_hash = ?",
                ("[{}]", key_hash),
            )
        replay = PT0DeterminismStore("replay", db_path=db_path)
    else:
        capture._entries[key_hash]["law_disclosures"] = [{}]
        replay = capture

    with pytest.raises(PT0CacheMiss):
        replay._lookup(artifact, key, sim=sim)
    assert replay.hits == 0

    replacement = copy.deepcopy(original_payload)
    replacement["equilibrium_result"]["warnings"] = ["different payload"]
    if persistent:
        # Route the replacement through PT1's own guard, as the memory cache
        # must not mask the persistent collision check.
        capture._entries.pop(key_hash, None)
        expected_error = PT1PersistentStoreCorrupt
    else:
        expected_error = rrd.PT0CacheCollision
    expected_message = (
        "PT-1 payload conflict for identical cache key"
        if persistent
        else "key collision"
    )
    with pytest.raises(expected_error, match=expected_message):
        capture._store(artifact, key, replacement, law_disclosures=[])

    if persistent:
        with sqlite3.connect(db_path) as connection:
            (stored_payload_hash,) = connection.execute(
                f"SELECT payload_sha256 FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert stored_payload_hash == rrd._sha256(
            canonical_json_bytes(original_payload)
        )
    else:
        assert capture._entries[key_hash]["payload"] == original_payload


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_stored_disclosure_string_is_unknown_after_one_decode(
    tmp_path: Path,
    persistent: bool,
) -> None:
    from simulator.vapour_rail.run_disclosure import disclosure_scope

    db_path = (
        tmp_path / "single-decode-disclosure.sqlite" if persistent else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    artifact = "equilibrium_post_record"
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(artifact, sim, result)
    capture._store(artifact, key, payload, law_disclosures=[])
    key_hash = _key_hash(key)

    if persistent:
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET law_disclosures_json = ? WHERE key_hash = ?",
                ('"[]"', key_hash),
            )
        replay = PT0DeterminismStore("replay", db_path=db_path)
    else:
        entry = copy.deepcopy(capture._entries[key_hash])
        entry["law_disclosures"] = '"[]"'
        replay = PT0DeterminismStore("replay")
        replay._entries[key_hash] = entry

    with disclosure_scope(inherit=False) as published:
        with pytest.raises(PT0CacheMiss):
            replay._lookup(artifact, key, sim=sim)
        assert published.snapshot() == ()
    assert replay.hits == 0
    assert getattr(replay, "_accepted_hit_disclosures", None) is None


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
    source_entry = capture._entries[source_hash]
    query_key = copy.deepcopy(source_key)
    query_key["model"]["model"] = "different-admitted-model"
    query_bucket = canonical_physics_bucket_key_from_replay_key(query_key)
    capture.cache_tier_ceiling = "cached_physics_bucket"
    monkeypatch.setattr(
        capture,
        "_entry_for_physics_bucket",
        lambda *_args, **_kwargs: None,
    )

    decoded_payload = rrd._decode_payload_for_admission(
        "equilibrium_post_record",
        source_entry["payload"],
        payload_codec_version=source_entry["payload_codec_version"],
    )

    def ladder_entry(_artifact, candidate_rung, *_args, **_kwargs):
        return (
            (source_entry, decoded_payload)
            if candidate_rung == rung_tag
            else None
        )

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
    assert capture._entries == {}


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


def test_gate_replay_uses_evaluated_silica_verdict_for_flag_requirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    _select_car_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    db_path = tmp_path / "evaluated-silica-gate-replay.db"
    composition_wt_pct = {
        "SiO2": 29.999,
        "MgO": 60.001,
        "Fe2O3": 10.0,
    }
    curve_payload = {
        "source": "gate_liquid_fraction:fallback:magemin-shadow",
        "status": "ok",
        "solidus_T_C": 1000.0,
        "liquidus_T_C": 1300.0,
        "path": ((1000.0, 0.0), (1300.0, 1.0)),
    }

    def configure_sim(store):
        sim = _build_pt0_sim(store)
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        sim._liquid_fraction_provider = "magemin"
        register_synthetic_gate_curve_producer(sim)
        composition_mol = {
            species: amount
            / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            "process.cleaned_melt",
            composition_mol,
            source="d-447 evaluated-bulk replay regression",
            material_origin="feedstock",
        )
        sim.atom_ledger = ledger
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim.inventory.inert_melt_components_kg.clear()
        sim._project_cleaned_melt_from_atom_ledger()
        return sim

    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = configure_sim(capture)
    capture_fO2_log = capture_sim._compute_intrinsic_melt_fO2()
    key, _reason = capture_sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(capture_sim.melt.p_total_mbar) / 1000.0,
        fO2_log=capture_sim._freeze_gate_redox_key_fO2_log(
            fO2_log=capture_fO2_log,
        ),
    )
    assert getattr(key, "magemin_domain_identity", None) is None
    seed_gate_curve_memo_record(capture_sim, curve_payload)
    capture.capture_gate_curve(
        capture_sim,
        fO2_log=capture_fO2_log,
        curve=curve_payload,
    )
    assert capture.last_cache_state == "live_fill"

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = configure_sim(replay)
    import simulator.melt_backend.magemin as magemin_module

    def unexpected_second_silica_projection(*_args, **_kwargs):
        pytest.fail("replay must consume the identity built for its cache key")

    monkeypatch.setattr(
        magemin_module,
        "evaluated_silica_verdict",
        unexpected_second_silica_projection,
    )
    original_domain_key_builder = replay_sim._freeze_gate_cache_key_and_domain
    domain_key_calls = []

    def count_domain_key_builds(**kwargs):
        domain_key_calls.append(kwargs)
        return original_domain_key_builder(**kwargs)

    monkeypatch.setattr(
        replay_sim,
        "_freeze_gate_cache_key_and_domain",
        count_domain_key_builds,
    )
    replayed = replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    )
    assert replayed["source"] == curve_payload["source"]
    assert replayed["path"] == ((1000.0, 0.0), (1300.0, 1.0))
    assert replay.last_cache_state == "cached_exact"
    assert len(domain_key_calls) == 1


def test_retained_replayed_gate_curve_redispatches_and_flags_changed_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger
    from simulator.physical_constants import MBAR_PER_BAR

    _select_car_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    db_path = tmp_path / "retained-domain-identity.db"
    composition_wt_pct = {
        "SiO2": 79.999,
        "MgO": 10.001,
        "FeO": 10.0,
    }
    curve_payload = {
        "source": "gate_liquid_fraction:fallback:magemin-shadow",
        "status": "ok",
        "solidus_T_C": 1000.0,
        "liquidus_T_C": 1300.0,
        "path": ((1000.0, 0.0), (1300.0, 1.0)),
    }

    def configure_sim(store):
        sim = _build_pt0_sim(store)
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        sim._liquid_fraction_provider = "magemin"
        register_synthetic_gate_curve_producer(sim)
        provider = sim._chem_registry.fallback_for(
            ChemistryIntent.GATE_LIQUID_FRACTION
        )
        backend = SimpleNamespace(
            is_available=lambda: True,
            equilibrate=lambda **_kwargs: SimpleNamespace(
                status="ok",
                liquid_fraction=1.0,
                solidus_T_C=1000.0,
                liquidus_T_C=1300.0,
                phase_masses_kg={},
                liquid_composition_wt_pct={},
                warnings=(),
                diagnostics={},
            ),
        )
        provider._ensure_backend = lambda: backend
        composition_mol = {
            species: amount
            / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            "process.cleaned_melt",
            composition_mol,
            source="r23 retained replay curve identity regression",
            material_origin="feedstock",
        )
        sim.atom_ledger = ledger
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim.inventory.inert_melt_components_kg.clear()
        sim._project_cleaned_melt_from_atom_ledger()
        return sim

    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = configure_sim(capture)
    fO2_log = capture_sim._compute_intrinsic_melt_fO2()
    capture_sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(capture_sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=capture_sim._freeze_gate_redox_key_fO2_log(
            fO2_log=fO2_log,
        ),
    )
    seed_gate_curve_memo_record(capture_sim, curve_payload)
    capture.capture_gate_curve(
        capture_sim,
        fO2_log=fO2_log,
        curve=curve_payload,
    )
    assert capture.last_cache_state == "live_fill"

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = configure_sim(replay)
    first_domain = replay_sim.liquid_feo_domain_at(1800.0 + 273.15)
    assert first_domain.liquidus_T_C == 1300.0
    retained_curve = replay_sim._liquid_feo_resolved_curve
    retained_identity = replay_sim._freeze_gate_current_magemin_domain_identity
    assert replay.hits == 1
    assert retained_identity.silica_verdict == "in_band"
    assert replay_sim._liquid_feo_resolved_curve == retained_curve
    assert replay_sim._liquid_feo_resolved_curve_domain_identity.matches(
        retained_identity
    )
    replay_count = len(replay.replay_sequence)
    replay_sim.liquid_feo_domain_at(1800.0 + 273.15)
    assert len(replay.replay_sequence) == replay_count

    composition_wt_pct.update({"SiO2": 80.001, "MgO": 9.999})
    composition_mol = {
        species: amount
        / resolve_species_formula(
            species,
            replay_sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=replay_sim.atom_ledger.registry)
    ledger.load_external_mol(
        "process.cleaned_melt",
        composition_mol,
        source="r23 post-char replay curve identity regression",
        material_origin="feedstock",
    )
    replay_sim.atom_ledger = ledger
    replay_sim._chem_kernel = replay_sim._build_chemistry_kernel()
    replay_sim._project_cleaned_melt_from_atom_ledger()
    _key, domain_reason = replay_sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(replay_sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=replay_sim._freeze_gate_redox_key_fO2_log(
            fO2_log=float(replay_sim._current_melt_redox_fO2_log()),
        ),
    )
    assert domain_reason is None
    assert (
        replay_sim._freeze_gate_current_magemin_domain_identity.silica_verdict
        == "extrapolated"
    )
    original_dispatch_only = replay_sim._dispatch_only
    provider_calls = []

    def count_provider_dispatch(*args, **kwargs):
        provider_calls.append(args[0])
        return original_dispatch_only(*args, **kwargs)

    monkeypatch.setattr(
        replay_sim, "_dispatch_only", count_provider_dispatch
    )
    replay.cached_real_miss_policy = "fail-loud"
    with pytest.raises(PT0CacheMiss):
        replay_sim.liquid_feo_domain_at(1800.0 + 273.15)
    # PT-0 replay-key canonicalization derives commanded pO2 from the finite
    # headspace and dispatches the read-only overhead-gas intent. This check
    # is specifically about the gate provider: fail-loud must not live-fill
    # a changed liquid-fraction identity.
    assert ChemistryIntent.GATE_LIQUID_FRACTION not in provider_calls
    provider_calls.clear()
    replay.cached_real_miss_policy = "live-fill"
    from simulator.core import (
        _LIQUID_FEO_GATE_NOT_ESTABLISHED,
        _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
    )

    replay.cached_real_miss_policy = "live-fill"
    retained_refresh_domain = replay_sim.liquid_feo_domain_at(
        1800.0 + 273.15
    )
    assert ChemistryIntent.GATE_LIQUID_FRACTION in provider_calls
    assert retained_refresh_domain.liquidus_unknown is False
    assert retained_refresh_domain.liquidus_T_C is not None
    assert replay_sim._liquid_feo_resolved_curve_hour == int(
        replay_sim.melt.hour
    )
    refreshed_fO2_log = replay_sim._freeze_gate_liquidus_fO2_log(
        float(replay_sim._current_melt_redox_fO2_log())
    )
    assert replay_sim._liquid_feo_resolved_curve_replay_key is not None
    assert not replay._gate_curve_replay_key_changed(
        replay_sim,
        fO2_log=refreshed_fO2_log,
    )
    provider_calls.clear()

    # Keep the original cold live-fill check separately: remove every local
    # authority produced by the retained refresh before entering the same hour.
    replay_sim._liquid_feo_resolved_curve = _LIQUID_FEO_GATE_NOT_ESTABLISHED
    replay_sim._liquid_feo_resolved_curve_hour = None
    replay_sim._liquid_feo_resolved_curve_domain_identity = None
    replay_sim._freeze_gate_liquid_fraction_cache = None
    replay_sim._freeze_gate_liquid_fraction_curve_memo = {}
    replay_sim._freeze_gate_held_curve_record = None
    replay_sim._melt_redox_gate_authority_this_tick = (
        _RESOLVE_MELT_REDOX_GATE_AUTHORITY
    )
    replay_sim._melt_redox_gate_authority_tick_hour = None
    replay_sim._melt_redox_gate_authority_tick_verdict_identity = None
    replacement_domain = replay_sim.liquid_feo_domain_at(1800.0 + 273.15)
    assert ChemistryIntent.GATE_LIQUID_FRACTION in provider_calls
    assert replacement_domain.liquidus_unknown is False
    assert replacement_domain.liquidus_T_C is not None
    activity = replay_sim._native_fe_saturation_state(
        composition_wt_pct,
        fe3_over_sigma_fe=0.1,
        T_K=1800.0 + 273.15,
        pressure_bar=float(replay_sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=float(replay_sim._current_melt_redox_fO2_log()),
    )
    identity_notice = next(
        notice
        for notice in activity["notices"]
        if notice.get("kind") == "magemin_domain_identity"
    )
    assert not any(
        notice.get("kind") == "liquidus_unknown"
        for notice in activity["notices"]
    )
    assert identity_notice["silica_verdict"] == "extrapolated"
    assert identity_notice["certified_band"] == {
        "sio2_wt_pct": [30.0, 80.0],
    }

    composition_wt_pct.clear()
    composition_wt_pct.update({
        "SiO2": 50.0,
        "MgO": 38.999,
        "FeO": 10.0,
        "P2O5": 1.001,
    })
    composition_mol = {
        species: amount
        / resolve_species_formula(
            species,
            replay_sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=replay_sim.atom_ledger.registry)
    ledger.load_external_mol(
        "process.cleaned_melt",
        composition_mol,
        source="r106zq precheck refusal replay regression",
        material_origin="feedstock",
    )
    replay_sim.atom_ledger = ledger
    replay_sim._chem_kernel = replay_sim._build_chemistry_kernel()
    replay_sim._project_cleaned_melt_from_atom_ledger()
    _key, precheck_reason = replay_sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(replay_sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=replay_sim._freeze_gate_redox_key_fO2_log(
            fO2_log=float(replay_sim._current_melt_redox_fO2_log()),
        ),
    )
    assert precheck_reason is not None
    refused_identity = replay_sim._freeze_gate_current_magemin_domain_identity
    assert refused_identity.projection_threshold_verdict == "refused"
    provider_calls.clear()

    replay_sim._liquid_feo_resolved_curve = _LIQUID_FEO_GATE_NOT_ESTABLISHED
    replay_sim._liquid_feo_resolved_curve_hour = int(replay_sim.melt.hour)
    replay.cached_real_miss_policy = "fail-loud"
    with pytest.raises(PT0CacheMiss):
        replay_sim.liquid_feo_domain_at(1800.0 + 273.15)
    assert ChemistryIntent.GATE_LIQUID_FRACTION not in provider_calls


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


def test_pt1_repair_notices_4301_digit_integer_is_typed_corruption(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "oversized-repair-notices.db"
    _store_repair_notice_test_record(
        PT0DeterminismStore("capture", db_path=db_path),
        notices=[],
    )
    key, _payload = _repair_notice_test_record()
    key_hash = rrd._sha256(canonical_json_bytes(key))
    # A valid JSON integer above Python's default conversion limit.
    oversized_integer = "9" * 4301
    corrupt_notices = (
        '[{"kind":"repair","value":' + oversized_integer + '}]'
    )
    with sqlite3.connect(db_path) as conn:
        checksums = conn.execute(
            f"SELECT key_sha256, payload_sha256, key_bytes, payload_bytes "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET repair_notices_json = ? WHERE key_hash = ?",
            (corrupt_notices, key_hash),
        )

    assert checksums is not None
    assert checksums[0] == rrd._sha256(checksums[2])
    assert checksums[1] == rrd._sha256(checksums[3])
    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="PT-1 repair_notices_json is invalid JSON",
    ):
        _replay_repair_notice_test_record(
            PT0DeterminismStore("replay", db_path=db_path)
        )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    ("stored_field", "corrupt_json"),
    (
        pytest.param(
            "repair_notices_json",
            '[{"kind":"repair","value":1e400}]',
            id="repair-notices-overflow",
        ),
        pytest.param(
            "repair_notices_json",
            "[" * 10_000 + "0" + "]" * 10_000,
            id="repair-notices-deep",
        ),
        pytest.param(
            "law_disclosures_json",
            "[" * 10_000 + "0" + "]" * 10_000,
            id="law-disclosures-deep",
        ),
    ),
)
def test_stored_row_json_decode_errors_miss_or_raise_typed(
    tmp_path: Path,
    persistent: bool,
    stored_field: str,
    corrupt_json: str,
) -> None:
    db_path = tmp_path / f"corrupt-stored-json-{stored_field}.db"
    key, payload = _repair_notice_test_record()
    capture = PT0DeterminismStore(
        "capture",
        db_path=db_path if persistent else None,
    )
    capture._store(
        "freeze_gate_curve",
        key,
        payload,
        repair_notices=[],
        law_disclosures=[],
    )
    key_hash = rrd._sha256(canonical_json_bytes(key))

    if persistent:
        with sqlite3.connect(db_path) as conn:
            checksums = conn.execute(
                f"SELECT key_sha256, payload_sha256, key_bytes, payload_bytes "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                f"SET {stored_field} = ? WHERE key_hash = ?",
                (corrupt_json, key_hash),
            )
        assert checksums is not None
        assert checksums[0] == key_hash == rrd._sha256(checksums[2])
        assert checksums[1] == rrd._sha256(checksums[3])
        reader = PT0DeterminismStore("replay", db_path=db_path)
        expected_error = PT1PersistentStoreCorrupt
    else:
        entry = copy.deepcopy(capture._entries[key_hash])
        entry_field = (
            "repair_notices_json"
            if stored_field == "repair_notices_json"
            else "law_disclosures"
        )
        entry[entry_field] = corrupt_json
        capture._entries[key_hash][entry_field] = corrupt_json
        reader = PT0DeterminismStore("replay")
        reader._entries[key_hash] = entry
        expected_error = PT1PersistentStoreCorrupt

    if stored_field == "law_disclosures_json":
        with pytest.raises(rrd.PT0CacheMiss):
            _replay_repair_notice_test_record(reader)
    else:
        with pytest.raises(expected_error):
            _replay_repair_notice_test_record(reader)
    assert reader.hits == 0


@pytest.mark.parametrize("persistent", (False, True), ids=("pt0", "pt1"))
@pytest.mark.parametrize(
    "integrity_part",
    ("key-serialization", "key-hash", "payload-serialization", "payload-hash"),
)
@pytest.mark.parametrize(
    "error_type",
    (KeyError, RecursionError, TypeError, ValueError, OverflowError),
    ids=("key-error", "recursion", "type-error", "value-error", "overflow"),
)
def test_stored_integrity_exceptions_are_typed_and_block_recapture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    persistent: bool,
    integrity_part: str,
    error_type: type[Exception],
) -> None:
    db_path = tmp_path / f"stored-integrity-{persistent}-{integrity_part}.sqlite"
    key, payload = _repair_notice_test_record()
    capture = PT0DeterminismStore(
        "capture",
        db_path=db_path if persistent else None,
    )
    capture._store("freeze_gate_curve", key, payload, law_disclosures=[])
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = _key_hash(key)
    entry = capture._entries[key_hash]
    expected_error = (
        PT1PersistentStoreCorrupt if persistent else rrd.PT0CacheCollision
    )
    in_admission = False
    original_admit = rrd._admit_stored_row

    def observe_admission(raw_row: Mapping[str, Any], **kwargs: Any):
        nonlocal in_admission
        in_admission = True
        try:
            return original_admit(raw_row, **kwargs)
        finally:
            in_admission = False

    monkeypatch.setattr(rrd, "_admit_stored_row", observe_admission)

    def injected_error() -> None:
        raise error_type("injected stored-integrity failure")

    if integrity_part == "key-serialization":
        original_json = rrd.canonical_json_bytes

        def fail_stored_key(value: Any) -> bytes:
            if in_admission and isinstance(value, Mapping) and dict(value) == key:
                injected_error()
            return original_json(value)

        monkeypatch.setattr(rrd, "canonical_json_bytes", fail_stored_key)
    elif integrity_part == "key-hash":
        original_hash = rrd._sha256

        def fail_stored_key_hash(value: bytes) -> str:
            if in_admission and bytes(value) == key_bytes:
                injected_error()
            return original_hash(value)

        monkeypatch.setattr(rrd, "_sha256", fail_stored_key_hash)
    elif integrity_part == "payload-serialization":
        original_integrity_bytes = rrd._payload_integrity_bytes

        def fail_stored_payload(value: Any) -> bytes:
            if in_admission and value == payload:
                injected_error()
            return original_integrity_bytes(value)

        monkeypatch.setattr(rrd, "_payload_integrity_bytes", fail_stored_payload)
    else:
        original_hash = rrd._sha256

        def fail_stored_payload_hash(value: bytes) -> str:
            if in_admission and bytes(value) == payload_bytes:
                injected_error()
            return original_hash(value)

        monkeypatch.setattr(rrd, "_sha256", fail_stored_payload_hash)

    persistent_store = capture.persistent_store
    if persistent:
        assert persistent_store is not None
        with pytest.raises(expected_error):
            persistent_store._get_with_decoded(
                artifact="freeze_gate_curve",
                key=key,
                key_bytes=key_bytes,
                key_hash=key_hash,
            )
    else:
        reader = PT0DeterminismStore("replay")
        reader._entries = capture._entries
        with pytest.raises(expected_error):
            reader._lookup_optional("freeze_gate_curve", key)

    if persistent:
        assert persistent_store is not None
        with sqlite3.connect(db_path) as conn:
            before = conn.execute(
                f"SELECT key_bytes, payload_bytes, payload_sha256 "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        with pytest.raises(expected_error):
            persistent_store.put(
                artifact="freeze_gate_curve",
                key=key,
                key_bytes=key_bytes,
                key_hash=key_hash,
                payload=payload,
                payload_bytes=payload_bytes,
                payload_hash=rrd._sha256(payload_bytes),
                law_disclosures=[],
            )
        with sqlite3.connect(db_path) as conn:
            after = conn.execute(
                f"SELECT key_bytes, payload_bytes, payload_sha256 "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert after == before
    else:
        with pytest.raises(expected_error):
            capture._store("freeze_gate_curve", key, payload, law_disclosures=[])
        assert capture._entries[key_hash] is entry


def test_ladder_and_interpolation_ignore_unused_ordinary_bucket_hash(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "unused-ordinary-bucket-index.sqlite"
    key = _c3a_ladder_key(
        "unused-ordinary-bucket-index",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    _put_c3a_payload(db_path, key, "unused-ordinary-bucket-index")
    key_hash = _key_hash(key)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET physics_bucket_sha256 = ? WHERE key_hash = ?",
            ("0" * 64, key_hash),
        )

    persistent = PT1PersistentEquilibriumStore(db_path)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    assert persistent._get_by_physics_ladder_bucket(
        artifact="equilibrium_post_record",
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=rung_hash,
        query_key=key,
    ) is not None

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    candidates = persistent._list_interpolation_candidates(
        artifact="equilibrium_post_record",
        replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
        query_key=key,
    )
    assert [candidate["key_hash"] for candidate in candidates] == [key_hash]


def test_pt1_exact_lookup_ignores_unused_bucket_index_bytes(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "exact-unused-bucket-index.sqlite"
    key = _c3a_ladder_key(
        "exact-unused-bucket-index",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_c3a_payload(db_path, key, "exact-unused-bucket-index")
    key_bytes = canonical_json_bytes(key)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET physics_bucket_sha256 = ?, physics_key_bytes = ? "
            "WHERE key_hash = ?",
            ("0" * 64, sqlite3.Binary(b"{"), key_hash),
        )

    entry = PT1PersistentEquilibriumStore(db_path).get(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    )
    assert entry is not None
    assert "physics_bucket_hash" not in entry


def test_pt0_exact_lookup_ignores_unused_bucket_hash() -> None:
    key, payload = _repair_notice_test_record()
    capture = PT0DeterminismStore("capture")
    capture._store("freeze_gate_curve", key, payload, law_disclosures=[])
    key_hash = _key_hash(key)
    capture._entries[key_hash]["physics_bucket_hash"] = "0" * 64

    replay = PT0DeterminismStore("replay")
    replay._entries = copy.deepcopy(capture._entries)
    assert replay._lookup("freeze_gate_curve", key) == payload
    assert replay.hits == 1


def test_pt0_exact_read_does_not_authorize_unvalidated_bucket_index(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "exact-read-unvalidated-bucket-index.sqlite"
    key, payload = _repair_notice_test_record()
    key["controls"] = {"T_K": 1500.0}
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        "freeze_gate_curve",
        key,
        payload,
        repair_notices=[],
        law_disclosures=[],
    )
    key_hash = _key_hash(key)

    replay = PT0DeterminismStore("replay", db_path=db_path)
    assert replay._lookup("freeze_gate_curve", key, sim=SimpleNamespace()) == payload

    sibling_key = copy.deepcopy(key)
    sibling_key["cache_test_sibling"] = "same physics bucket"
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    assert canonical_physics_bucket_key_from_replay_key(sibling_key) == bucket_key
    assert rrd.replay_dependency_vectors_match(sibling_key, key)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET physics_key_bytes = ? WHERE key_hash = ?",
            (sqlite3.Binary(b"{"), key_hash),
        )

    replay.cache_tier_ceiling = "cached_physics_bucket"
    with pytest.raises(PT1PersistentStoreCorrupt):
        replay._lookup_optional(
            "freeze_gate_curve",
            sibling_key,
            physics_bucket_key=bucket_key,
            sim=SimpleNamespace(),
        )
    assert replay.hits == 1


def test_pt0_ladder_read_does_not_authorize_unvalidated_bucket_index(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ladder-read-unvalidated-bucket-index.sqlite"
    key, payload = _repair_notice_test_record()
    key["controls"] = {"T_K": 1500.0}
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        "freeze_gate_curve",
        key,
        payload,
        repair_notices=[],
        law_disclosures=[],
    )

    sibling_key = copy.deepcopy(key)
    sibling_key["cache_test_sibling"] = "same physics bucket"
    rung_tag = rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        sibling_key,
        rung_tag,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET physics_key_bytes = ? WHERE key_hash = ?",
            (sqlite3.Binary(b"{"), _key_hash(key)),
        )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    ladder_hit = replay._entry_for_physics_ladder_bucket(
        "freeze_gate_curve",
        rung_tag,
        rung_key,
        query_key=sibling_key,
    )
    assert ladder_hit is not None
    assert ladder_hit[1] is not None

    replay.cache_tier_ceiling = "cached_physics_bucket"
    with pytest.raises(PT1PersistentStoreCorrupt):
        replay._lookup_optional(
            "freeze_gate_curve",
            sibling_key,
            physics_bucket_key=canonical_physics_bucket_key_from_replay_key(
                sibling_key
            ),
            sim=SimpleNamespace(),
        )
    assert replay.hits == 0


@pytest.mark.parametrize(
    ("missing_member", "expected_error"),
    (
        ("key", rrd.PT0CacheCollision),
        ("payload", rrd.PT0CacheCollision),
        ("row", rrd.PT0CacheCollision),
    ),
    ids=("missing-key", "missing-payload", "non-mapping-row"),
)
def test_pt0_recapture_refuses_damaged_memory_row_envelope(
    missing_member: str,
    expected_error: type[Exception],
) -> None:
    capture = PT0DeterminismStore("capture")
    key, payload = _repair_notice_test_record()
    capture._store("freeze_gate_curve", key, payload, law_disclosures=[])
    key_hash = _key_hash(key)
    if missing_member == "row":
        capture._entries[key_hash] = []
        damaged_row = capture._entries[key_hash]
    else:
        capture._entries[key_hash].pop(missing_member)
        damaged_row = copy.deepcopy(capture._entries[key_hash])

    with pytest.raises(expected_error):
        capture._store("freeze_gate_curve", key, payload, law_disclosures=[])

    assert capture._entries[key_hash] == damaged_row


def test_pt0_bucket_scan_skips_unrelated_corrupt_notice_sidecars() -> None:
    store = PT0DeterminismStore("capture")
    key_a, payload = _repair_notice_test_record()
    key_a["controls"] = {"T_K": 1200.0}
    key_b = copy.deepcopy(key_a)
    key_b["tag"] = "notice-bucket-b"
    key_b["controls"] = {"T_K": 2000.0}
    store._store(
        "freeze_gate_curve",
        key_a,
        payload,
        repair_notices=[],
        law_disclosures=[],
    )
    store._store(
        "freeze_gate_curve",
        key_b,
        payload,
        repair_notices=[],
        law_disclosures=[],
    )
    key_a_hash = _key_hash(key_a)
    key_b_hash = _key_hash(key_b)
    bucket_a = canonical_physics_bucket_key_from_replay_key(key_a)
    bucket_b = canonical_physics_bucket_key_from_replay_key(key_b)
    assert bucket_a != bucket_b

    store._entries[key_a_hash]["repair_notices_json"] = "["
    unrelated_artifact_row = copy.deepcopy(store._entries[key_b_hash])
    unrelated_artifact_row["artifact"] = "other-artifact"
    unrelated_artifact_row["repair_notices_json"] = "["
    entry_b = store._entries.pop(key_b_hash)
    store._entries["unrelated-artifact"] = unrelated_artifact_row
    store._entries[key_b_hash] = entry_b
    store.physics_bucket_entries.clear()

    query_key = copy.deepcopy(key_b)
    query_key["cache_test_sibling"] = "same physics bucket"
    assert canonical_physics_bucket_key_from_replay_key(query_key) == bucket_b
    assert rrd.replay_dependency_vectors_match(query_key, key_b)
    store.cache_tier_ceiling = "cached_physics_bucket"

    assert store._lookup_optional(
        "freeze_gate_curve",
        query_key,
        physics_bucket_key=bucket_b,
        sim=SimpleNamespace(),
    ) == payload
    assert store.hits == 1


@pytest.mark.parametrize(
    "reader",
    ("exact", "interpolation", "bucket", "ladder"),
)
def test_pt1_nonfinite_stored_key_is_typed_on_every_reader(
    tmp_path: Path,
    reader: str,
) -> None:
    db_path = tmp_path / f"pt1-nonfinite-stored-key-{reader}.sqlite"
    key, payload = _repair_notice_test_record()
    # Bucket and ladder readers require a temperature-bearing query before
    # they can reach and reject the corrupt stored key.
    key["controls"] = {"T_K": 1500.0}
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        "freeze_gate_curve",
        key,
        payload,
        law_disclosures=[],
    )
    key_bytes = canonical_json_bytes(key)
    corrupt_key_bytes = key_bytes.replace(
        b'"schema_version":"test"',
        b'"schema_version":1e400',
    )
    assert corrupt_key_bytes != key_bytes
    corrupt_key = json.loads(corrupt_key_bytes)
    assert math.isinf(corrupt_key["schema_version"])
    corrupt_key_hash = rrd._sha256(corrupt_key_bytes)
    # The version field is ignored by the physics indexes, so changing only
    # the stored key leaves each bucket, scope, and ladder candidate index
    # intact. The exact reader keeps the valid lookup address while the stored
    # key bytes and their checksum are corrupt.
    with sqlite3.connect(db_path) as conn:
        valid_key_hash = rrd._sha256(key_bytes)
        if reader == "exact":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET key_bytes = ?, key_sha256 = ? WHERE key_hash = ?",
                (
                    sqlite3.Binary(corrupt_key_bytes),
                    corrupt_key_hash,
                    valid_key_hash,
                ),
            )
        else:
            conn.row_factory = sqlite3.Row
            stored_row = dict(
                conn.execute(
                    f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                    (valid_key_hash,),
                ).fetchone()
            )
            conn.execute(
                f"DELETE FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (valid_key_hash,),
            )
            stored_row.update(
                key_bytes=sqlite3.Binary(corrupt_key_bytes),
                key_hash=corrupt_key_hash,
                key_sha256=corrupt_key_hash,
            )
            columns = tuple(stored_row)
            conn.execute(
                f"INSERT INTO {PT1_EQUILIBRIUM_TABLE} "
                f"({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                tuple(stored_row[column] for column in columns),
            )

    persistent = PT1PersistentEquilibriumStore(db_path)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    with pytest.raises(PT1PersistentStoreCorrupt) as raised:
        if reader == "exact":
            persistent._get_with_decoded(
                artifact="freeze_gate_curve",
                key=key,
                key_bytes=key_bytes,
                key_hash=rrd._sha256(key_bytes),
            )
        elif reader == "interpolation":
            persistent._list_interpolation_candidates(
                artifact="freeze_gate_curve",
                replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
                query_key=key,
            )
        elif reader == "bucket":
            persistent._get_by_physics_bucket(
                artifact="freeze_gate_curve",
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=rrd._sha256(bucket_bytes),
                query_key=key,
            )
        else:
            persistent._get_by_physics_ladder_bucket(
                artifact="freeze_gate_curve",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
                query_key=key,
            )
    if reader != "exact":
        assert isinstance(raised.value.__cause__, PT0NonFinitePayload)


def test_pt1_unindexable_exact_query_returns_before_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key, _payload = _repair_notice_test_record()
    key["controls"] = {"T_K": 1500.0}
    key_bytes = canonical_json_bytes(key)
    unindexable_key_bytes = key_bytes.replace(
        b'"schema_version":"test"',
        b'"schema_version":1e400',
    )
    unindexable_key = json.loads(unindexable_key_bytes)
    key_hash = rrd._sha256(unindexable_key_bytes)
    assert math.isinf(unindexable_key["schema_version"])
    assert key_hash == rrd._sha256(unindexable_key_bytes)
    db_path = tmp_path / "empty-unindexable-exact-query.sqlite"
    store = PT1PersistentEquilibriumStore(db_path)
    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 0

    def unexpected_connect() -> Any:
        pytest.fail("an unindexable exact query opened the PT-1 database")

    monkeypatch.setattr(store, "_connect", unexpected_connect)
    assert store._get_with_decoded(
        artifact="freeze_gate_curve",
        key=unindexable_key,
        key_bytes=unindexable_key_bytes,
        key_hash=key_hash,
    ) is None


def _rewrite_pt1_key_and_derived_indexes(
    db_path: Path,
    original_key_hash: str,
    replacement_key: Mapping[str, Any],
    *,
    payload_sha256: str | None = None,
) -> tuple[bytes, str, dict[str, Any], bytes]:
    key_bytes = canonical_json_bytes(replacement_key)
    key_hash = rrd._sha256(key_bytes)
    bucket_key = canonical_physics_bucket_key_from_replay_key(replacement_key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    ladder_values = rrd._physics_ladder_values_from_replay_key(replacement_key)
    assignments = [
        "key_hash = ?",
        "key_sha256 = ?",
        "key_bytes = ?",
        "physics_bucket_sha256 = ?",
        "replay_scope_sha256 = ?",
        "physics_key_bytes = ?",
    ]
    values: list[object] = [
        key_hash,
        key_hash,
        sqlite3.Binary(key_bytes),
        rrd._sha256(bucket_bytes),
        rrd._replay_scope_hash(bucket_key),
        sqlite3.Binary(bucket_bytes),
    ]
    for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
        distance = ladder_values[rung_tag]["distance"]
        assignments.extend(
            (
                f"{rrd._physics_ladder_hash_column(rung_tag)} = ?",
                f"{rrd._physics_ladder_distance_column(rung_tag)} = ?",
            )
        )
        values.extend(
            (
                ladder_values[rung_tag]["sha256"],
                distance if math.isfinite(distance) else 0.0,
            )
        )
    if payload_sha256 is not None:
        assignments.append("payload_sha256 = ?")
        values.append(payload_sha256)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            f"SET {', '.join(assignments)} WHERE key_hash = ?",
            (*values, original_key_hash),
        )
    return key_bytes, key_hash, bucket_key, bucket_bytes


def test_pt1_current_layout_key_dependency_corruption_precedes_stale_codec_miss(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stale-codec-invalid-key-dependency.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    entry = next(iter(capture._entries.values()))
    key = copy.deepcopy(entry["key"])
    key["model"] = []
    key_bytes, key_hash, _bucket_key, _bucket_bytes = (
        _rewrite_pt1_key_and_derived_indexes(
            db_path,
            str(entry["key_hash"]),
            key,
        )
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ? WHERE key_hash = ?",
            (0, key_hash),
        )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="invalid stored equilibrium replay key dependency fields",
    ):
        PT1PersistentEquilibriumStore(db_path)._get_with_decoded(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
        )


@pytest.mark.parametrize(
    "control_shape",
    ("with-T-K", "exact-only-without-controls", "pressure-only"),
)
def test_pt1_writer_ladder_distances_admit_supported_key_shapes(
    tmp_path: Path,
    control_shape: str,
) -> None:
    source_db = tmp_path / "writer-ladder-source.sqlite"
    target_db = tmp_path / "writer-ladder-seed.sqlite"
    key = _freeze_gate_key()
    if control_shape == "exact-only-without-controls":
        key.pop("controls")
        key["vapor_pressure_provider_selection"] = None
    elif control_shape == "pressure-only":
        key["controls"] = {"pressure_bar": 1.0}
        key["vapor_pressure_provider_selection"] = None
    else:
        # The fixture's default hard-vacuum pO2 sits on the SiO knee. Use a
        # safe measured pO2 here so this pin tests index agreement, not the
        # separate cross-knee approximation refusal.
        key["controls"]["pO2_bar"] = 1.0e-8
    payload = _valid_test_gate_payload()
    payload["authority"] = {
        "vapor_pressure": _alphamelts_record_authority()["vapor_pressure"]
    }

    capture = PT0DeterminismStore("capture", db_path=source_db)
    capture._store(
        "freeze_gate_curve",
        key,
        payload,
        law_disclosures=[],
    )

    key_bytes = canonical_json_bytes(key)
    key_hash = rrd._sha256(key_bytes)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)

    def independent_expected_distance(rung_tag: str) -> float:
        sig_figs = float(
            dict(rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS)[rung_tag]
        )

        def snap(value: float) -> float:
            if value == 0.0:
                return 0.0
            quantum = 10.0 ** (
                math.floor(math.log10(abs(value))) + 1.0 - sig_figs
            )
            rounded_center = round(value / quantum) * quantum
            if rounded_center == 0.0:
                return 0.0
            decimal_places = max(
                0,
                int(
                    math.ceil(
                        sig_figs
                        - math.floor(math.log10(abs(rounded_center)))
                        - 1.0
                    )
                ),
            )
            return round(rounded_center, decimal_places)

        def normalized_square(exact: float, center: float) -> float:
            reference = exact if exact != 0.0 else center
            quantum = (
                10.0 ** (
                    math.floor(math.log10(abs(reference)))
                    + 1.0
                    - sig_figs
                )
                if reference != 0.0
                else 10.0 ** (1.0 - sig_figs)
            )
            delta = (exact - center) / quantum
            return delta * delta

        # Green's documented index distance is the ordered sum of squared
        # offsets from each raw coordinate to its significant-figure center,
        # divided by that coordinate's decade quantum. Recompute those centers
        # here without calling the production ladder-distance functions.
        total = 0.0
        components = []
        for component in key["composition_mol_fraction"]:
            if isinstance(component, Mapping):
                species = str(component["species"])
                exact = float(component["mol_fraction"])
            else:
                raw_species, raw_fraction = component
                species = str(raw_species)
                exact = float(raw_fraction)
            components.append((species, exact))
        for _species, exact in sorted(components):
            total += normalized_square(exact, snap(exact))
        controls = key.get("controls", {})
        temperature = float(controls.get("T_K", 0.0) or 0.0)
        total += normalized_square(temperature, snap(temperature))
        if rung_tag in {
            tag for tag, _precision in rrd.PHYSICS_BUCKET_CONTROL_LADDER_RUNGS
        }:
            for control_name in ("pressure_bar", "pO2_bar"):
                if control_name not in controls:
                    continue
                control_value = float(controls[control_name])
                total += normalized_square(
                    control_value,
                    snap(control_value),
                )
        return float(round(total, 15))

    def assert_all_readers_admit(db_path: Path) -> None:
        persistent = PT1PersistentEquilibriumStore(db_path)
        assert persistent.get(
            artifact="freeze_gate_curve",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
        ) is not None
        assert persistent.get_by_physics_bucket(
            artifact="freeze_gate_curve",
            physics_bucket_key=bucket_key,
            physics_bucket_bytes=bucket_bytes,
            physics_bucket_hash=rrd._sha256(bucket_bytes),
            query_key=key,
        ) is not None
        for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
            rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                key,
                rung_tag,
            )
            rung_bytes = canonical_json_bytes(rung_key)
            rung_hash = rrd._sha256(rung_bytes)
            assert persistent.get_by_physics_ladder_bucket(
                artifact="freeze_gate_curve",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rung_hash,
                query_key=key,
            ) is not None
        with sqlite3.connect(db_path) as conn:
            indexed_distances = conn.execute(
                "SELECT "
                + ", ".join(
                    rrd._physics_ladder_distance_column(rung_tag)
                    for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS
                )
                + f" FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert indexed_distances is not None
        assert tuple(indexed_distances) == tuple(
            independent_expected_distance(rung_tag)
            for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS
        )
        with sqlite3.connect(db_path) as conn:
            indexed_hashes = conn.execute(
                "SELECT "
                + ", ".join(
                    rrd._physics_ladder_hash_column(rung_tag)
                    for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS
                )
                + f" FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert indexed_hashes is not None
        assert tuple(indexed_hashes) == tuple(
            rrd._sha256(
                canonical_json_bytes(
                    rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                        key,
                        rung_tag,
                    )
                )
            )
            for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS
        )

    pt0_reader = PT0DeterminismStore("replay", db_path=source_db)
    assert pt0_reader._lookup(
        "freeze_gate_curve",
        key,
    ) == payload
    assert pt0_reader.hits == 1
    assert_all_readers_admit(source_db)
    seeded = seed_cache(target_db, [source_db])
    assert seeded["inserted_rows"] == 1
    assert_all_readers_admit(target_db)


def test_uncacheable_subnormal_temperature_capture_skips_pt1_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "uncacheable-temperature-capture.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = copy.deepcopy(capture._equilibrium_key(sim))
    key["controls"]["T_K"] = 5e-324
    monkeypatch.setattr(capture, "_equilibrium_key", lambda _sim: key)
    monkeypatch.setattr(
        sim,
        "_refresh_vapor_pressures_from_kernel",
        lambda _result, **_kwargs: None,
    )

    returned = sim._record_equilibrium_status(
        result,
        run_post_equilibrium_sulfsat=False,
    )

    assert returned is result
    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 0
    assert not any(
        entry.get("artifact") == "equilibrium_post_record"
        for entry in capture._entries.values()
    )
    notices = getattr(sim, rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE)
    assert len(notices) == 1
    assert notices[0]["kind"] == "reduced_real_cache_write_skipped"
    assert notices[0]["category"] == "invalid-input"
    assert "controls.T_K" in notices[0]["reason"]
    assert "physics ladder rung" in notices[0]["reason"]


def test_unsnappable_pressure_is_not_written_or_a_coarsened_ladder_neighbor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = "freeze_gate_curve"
    payload = _valid_test_gate_payload()
    bad_key = _freeze_gate_key()
    bad_key["controls"]["pressure_bar"] = 5e-324
    write_db = tmp_path / "unsnappable-pressure-write.sqlite"
    writer = PT0DeterminismStore("capture", db_path=write_db)
    with pytest.raises(rrd.UncacheableKey) as write_error:
        writer._store(artifact, bad_key, payload, law_disclosures=[])
    assert write_error.value.category == "invalid-input"
    assert write_error.value.rung_tag == "h40c"
    assert "controls.pressure_bar" in write_error.value.reason
    assert _persistent_artifact_count(write_db, artifact) == 0

    read_db = tmp_path / "unsnappable-pressure-read.sqlite"
    source_key = _freeze_gate_key()
    capture = PT0DeterminismStore("capture", db_path=read_db)
    capture._store(artifact, source_key, payload, law_disclosures=[])
    with_pt1_indexes = copy.deepcopy(source_key)
    with_pt1_indexes["controls"]["pressure_bar"] = 5e-324

    persistent = PT1PersistentEquilibriumStore(read_db)
    def unexpected_read(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("unindexable pressure query reached the PT-1 store")

    monkeypatch.setattr(persistent, "_connect", unexpected_read)
    for rung_tag in ("h40c", "h30c"):
        with pytest.raises(rrd.UncacheableKey):
            rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                with_pt1_indexes,
                rung_tag,
            )
        rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            source_key,
            rung_tag,
        )
        assert persistent.get_by_physics_ladder_bucket(
            artifact=artifact,
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
            query_key=with_pt1_indexes,
        ) is None


def test_pt1_projected_bucket_rejects_unsnappable_selected_pO2_before_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = _freeze_gate_key()
    assert key.get("vapor_pressure_provider_selection")
    key["controls"]["pO2_bar"] = 5e-324
    persistent = PT1PersistentEquilibriumStore(
        tmp_path / "projected-unsnappable-pO2.sqlite"
    )
    connect_called = False

    def unexpected_connect():
        nonlocal connect_called
        connect_called = True
        raise AssertionError("unindexable projected bucket reached SQLite")

    monkeypatch.setattr(persistent, "_connect", unexpected_connect)

    with pytest.raises(rrd.UncacheableKey):
        canonical_physics_bucket_key_from_replay_key(key)
    assert not connect_called


@pytest.mark.parametrize("field", ("T_K", "pressure_bar", "pO2_bar", "log_fO2"))
@pytest.mark.parametrize(
    "bad_value",
    (
        pytest.param(5e-324, id="subnormal"),
        pytest.param(float("inf"), id="infinity"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(True, id="boolean"),
    ),
)
def test_projected_control_indexability_matches_writers_and_all_reads_before_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    bad_value: Any,
) -> None:
    artifact = "freeze_gate_curve"
    valid_key = _freeze_gate_key()
    valid_key["controls"]["pO2_bar"] = 1e-8
    bad_key = copy.deepcopy(valid_key)
    bad_key["controls"][field] = bad_value
    payload = _valid_test_gate_payload()
    payload_bytes = canonical_json_bytes(payload)

    if field == "log_fO2" and bad_value == 5e-324:
        memory_writer = PT0DeterminismStore("capture")
        memory_writer._store(artifact, bad_key, payload, law_disclosures=[])
        assert memory_writer._lookup_optional(artifact, bad_key) == payload

        db_path = tmp_path / "projected-control-log_fO2-subnormal.sqlite"
        pt1_writer = PT1PersistentEquilibriumStore(db_path)
        key_bytes = canonical_json_bytes(bad_key)
        key_hash = rrd._sha256(key_bytes)
        pt1_writer.put(
            artifact=artifact,
            key=bad_key,
            key_bytes=key_bytes,
            key_hash=key_hash,
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=rrd._sha256(payload_bytes),
            law_disclosures=[],
        )
        assert _persistent_artifact_count(db_path, artifact) == 1
        exact = pt1_writer.get(
            artifact=artifact,
            key=bad_key,
            key_bytes=key_bytes,
            key_hash=key_hash,
        )
        assert exact is not None and exact["payload"] == payload

        bucket_key = canonical_physics_bucket_key_from_replay_key(bad_key)
        bucket_bytes = canonical_json_bytes(bucket_key)
        bucket = pt1_writer.get_by_physics_bucket(
            artifact=artifact,
            physics_bucket_key=bucket_key,
            physics_bucket_bytes=bucket_bytes,
            physics_bucket_hash=rrd._sha256(bucket_bytes),
            query_key=bad_key,
        )
        assert bucket is not None and bucket["payload"] == payload
        for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
            rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                bad_key,
                rung_tag,
            )
            rung_bytes = canonical_json_bytes(rung_key)
            rung = pt1_writer.get_by_physics_ladder_bucket(
                artifact=artifact,
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rrd._sha256(rung_bytes),
                query_key=bad_key,
            )
            assert rung is not None and rung["payload"] == payload
        return

    memory_writer = PT0DeterminismStore("capture")
    with pytest.raises(rrd.UncacheableKey):
        memory_writer._store(artifact, bad_key, payload, law_disclosures=[])
    assert memory_writer._entries == {}

    db_path = tmp_path / f"projected-control-{field}-{type(bad_value).__name__}.sqlite"
    pt1_writer = PT1PersistentEquilibriumStore(db_path)
    bad_key_bytes = rrd._canonical_json_bytes(bad_key, allow_nonfinite=True)
    with pytest.raises(rrd.UncacheableKey):
        pt1_writer.put(
            artifact=artifact,
            key=bad_key,
            key_bytes=bad_key_bytes,
            key_hash=rrd._sha256(bad_key_bytes),
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=rrd._sha256(payload_bytes),
        )
    assert _persistent_artifact_count(db_path, artifact) == 0

    with pytest.raises(rrd.UncacheableKey):
        canonical_physics_bucket_key_from_replay_key(bad_key)
    for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
        with pytest.raises(rrd.UncacheableKey):
            rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                bad_key,
                rung_tag,
            )

    bucket_key = canonical_physics_bucket_key_from_replay_key(valid_key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    bad_bucket_key = copy.deepcopy(bucket_key)
    bad_bucket_key["physics_bucket"]["controls"][field] = bad_value
    connect_called = False

    def unexpected_connect():
        nonlocal connect_called
        connect_called = True
        raise AssertionError("unindexable projected key reached SQLite")

    monkeypatch.setattr(pt1_writer, "_connect", unexpected_connect)
    assert pt1_writer.get_by_physics_bucket(
        artifact=artifact,
        physics_bucket_key=bad_bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=rrd._sha256(bucket_bytes),
    ) is None
    for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
        rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            valid_key,
            rung_tag,
        )
        rung_bytes = canonical_json_bytes(rung_key)
        bad_rung_key = copy.deepcopy(rung_key)
        bad_rung_key["physics_bucket"]["controls"][field] = bad_value
        assert pt1_writer.get_by_physics_ladder_bucket(
            artifact=artifact,
            rung_tag=rung_tag,
            rung_key=bad_rung_key,
            rung_hash=rrd._sha256(rung_bytes),
        ) is None
    assert not connect_called


def test_pt1_projected_indexability_mutation_reaches_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_key = _freeze_gate_key()
    source_key["controls"].pop("T_K", None)
    db_path = tmp_path / "projected-old-indexability.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        "freeze_gate_curve",
        source_key,
        _valid_test_gate_payload(),
        law_disclosures=[],
    )
    rung_tag = "h40"
    source_rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        source_key,
        rung_tag,
    )
    query_key = copy.deepcopy(source_key)
    query_key["controls"]["T_K"] = 5e-324
    with pytest.raises(rrd.UncacheableKey):
        rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            query_key,
            rung_tag,
        )

    persistent = PT1PersistentEquilibriumStore(
        db_path
    )
    production_indexability = rrd._ladder_indexability

    def old_projection_indexability(
        candidate_key: Mapping[str, Any],
        **kwargs: Any,
    ):
        if "physics_bucket" not in candidate_key:
            return None
        return production_indexability(
            candidate_key,
            **kwargs,
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            rrd,
            "_ladder_indexability",
            old_projection_indexability,
        )
        old_rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            query_key,
            rung_tag,
        )
        assert old_rung_key == source_rung_key
        rung_bytes = canonical_json_bytes(old_rung_key)
        assert persistent.get_by_physics_ladder_bucket(
            artifact="freeze_gate_curve",
            rung_tag=rung_tag,
            rung_key=old_rung_key,
            rung_hash=rrd._sha256(rung_bytes),
        ) is not None


def test_pt1_projected_h40c_without_query_key_cannot_false_hit_absent_pO2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = "freeze_gate_curve"
    db_path = tmp_path / "projected-h40c-absent-pO2.sqlite"
    payload = _valid_test_gate_payload()
    source_key = _freeze_gate_key()
    assert source_key.get("vapor_pressure_provider_selection")
    source_key["controls"].pop("pO2_bar", None)
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(artifact, source_key, payload, law_disclosures=[])

    rung_tag = "h40c"
    source_rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        source_key,
        rung_tag,
    )
    persistent = PT1PersistentEquilibriumStore(db_path)
    rung_bytes = canonical_json_bytes(source_rung_key)
    rung_hash = rrd._sha256(rung_bytes)
    connect_called = False

    def unexpected_connect():
        nonlocal connect_called
        connect_called = True
        raise AssertionError("projected-only h40c lookup reached SQLite")

    monkeypatch.setattr(persistent, "_connect", unexpected_connect)
    assert persistent.get_by_physics_ladder_bucket(
        artifact=artifact,
        rung_tag=rung_tag,
        rung_key=source_rung_key,
        rung_hash=rung_hash,
    ) is None
    assert not connect_called


def test_pt1_h40c_valid_indexable_pO2_control_hits_with_query_key(
    tmp_path: Path,
) -> None:
    artifact = "freeze_gate_curve"
    db_path = tmp_path / "projected-h40c-valid-pO2.sqlite"
    payload = _valid_test_gate_payload()
    source_key = _freeze_gate_key()
    source_key["controls"]["pO2_bar"] = 1e-8
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(artifact, source_key, payload, law_disclosures=[])
    rung_tag = "h40c"
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        source_key,
        rung_tag,
    )
    rung_bytes = canonical_json_bytes(rung_key)
    persistent = PT1PersistentEquilibriumStore(db_path)

    assert persistent.get_by_physics_ladder_bucket(
        artifact=artifact,
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=rrd._sha256(rung_bytes),
        query_key=source_key,
    ) is not None


_LADDER_SPECIAL_FLOATS = (
    0.0,
    -0.0,
    5e-324,
    2.2250738585072014e-308,
    1.0,
    1e300,
    1e308,
    float.fromhex("0x1.fffffffffffffp+1023"),
)
_FULL_GATE_CONTROL_FIELDS = (
    "T_K",
    "log_fO2",
    "pressure_bar",
    "pO2_bar",
    "vapor_transport_pO2_bar",
)


def _ladder_special_float_cases() -> tuple[Any, ...]:
    cases = []
    key_shapes = ("with-controls", "pressure-only", "without-controls")
    for value_index, value in enumerate(_LADDER_SPECIAL_FLOATS):
        for shape in key_shapes:
            for field in (*_FULL_GATE_CONTROL_FIELDS, "composition.FeOt"):
                cases.append(
                    pytest.param(
                        shape,
                        field,
                        value,
                        id=f"{shape}-{field.replace('.', '-')}-float-{value_index}",
                    )
                )
    return tuple(cases)


@pytest.mark.parametrize(
    ("key_shape", "field", "value"),
    _ladder_special_float_cases(),
)
def test_ladder_indexability_special_float_class(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key_shape: str,
    field: str,
    value: float,
) -> None:
    artifact = "freeze_gate_curve"
    key = _freeze_gate_key()
    if key_shape == "without-controls":
        key.pop("controls", None)
        key["vapor_pressure_provider_selection"] = None
    elif key_shape == "pressure-only":
        key["controls"] = {"pressure_bar": 1.0}
        key["vapor_pressure_provider_selection"] = None
    if field == "composition.FeOt":
        species_name = field.partition(".")[2]
        components = key["composition_mol_fraction"]
        for index, component in enumerate(components):
            if component[0] == species_name:
                components[index] = (component[0], value)
                break
        else:
            pytest.fail(f"the gate key has no {species_name} composition coordinate")
    else:
        key.setdefault("controls", {})[field] = value
        if field == "pO2_bar":
            key["vapor_pressure_provider_selection"] = "builtin-vapor-pressure"

    curve = {
        "source": "gate_liquid_fraction",
        "solidus_T_C": 1200.0,
        "liquidus_T_C": 1300.0,
        "path": ((1200.0, 0.0), (1300.0, 1.0)),
        "is_liquidus_floor": False,
    }
    magemin_identity = rrd._magemin_identity_from_replay_key(key)
    if (
        magemin_identity is not None
        and magemin_identity.silica_verdict == "extrapolated"
    ):
        assert magemin_identity.certified_band is not None
        curve.update(
            authority="extrapolated",
            certified_band={
                "sio2_wt_pct": list(magemin_identity.certified_band)
            },
        )
    payload = {"curve": rrd._curve_payload(curve)}
    assert rrd._admission_rejection(
        artifact,
        payload,
        payload_codec_version=rrd.PT0_GATE_CURVE_CODEC_VERSION,
        keys=(key,),
    ) is None
    memory_capture = PT0DeterminismStore("capture")
    db_path = tmp_path / "special-float-ladder.sqlite"
    persistent_capture = PT0DeterminismStore("capture", db_path=db_path)

    def write(store: PT0DeterminismStore) -> rrd.UncacheableKey | None:
        try:
            store._store(artifact, key, payload, law_disclosures=[])
        except rrd.UncacheableKey as exc:
            return exc
        return None

    memory_error = write(memory_capture)
    persistent_error = write(persistent_capture)
    assert (memory_error is None) is (persistent_error is None)
    if field == "T_K" and value == _LADDER_SPECIAL_FLOATS[-1]:
        assert memory_error is not None
        assert memory_error.rung_tag == "h40"
        assert memory_error.field == "controls.T_K"

    key_bytes = canonical_json_bytes(key)
    key_hash = rrd._sha256(key_bytes)
    projection_key = copy.deepcopy(key)
    if memory_error is not None:
        if field == "composition.FeOt":
            for index, component in enumerate(
                projection_key["composition_mol_fraction"]
            ):
                if component[0] == "FeOt":
                    projection_key["composition_mol_fraction"][index] = (
                        "FeOt",
                        0.5,
                    )
                    break
        else:
            projection_key.setdefault("controls", {})[field] = 1.0
        with pytest.raises(rrd.UncacheableKey):
            canonical_physics_bucket_key_from_replay_key(key)
        for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
            with pytest.raises(rrd.UncacheableKey):
                rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                    key,
                    rung_tag,
                )
    bucket_key = canonical_physics_bucket_key_from_replay_key(projection_key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    pt1 = persistent_capture.persistent_store
    assert pt1 is not None

    if memory_error is not None:
        assert memory_error.rung_tag == persistent_error.rung_tag
        assert memory_error.field == persistent_error.field
        assert _persistent_artifact_count(db_path, artifact) == 0

        memory_reader = PT0DeterminismStore("replay")
        memory_reader._entries = copy.deepcopy(memory_capture._entries)

        def unexpected_memory_read(*_args: Any, **_kwargs: Any) -> Any:
            pytest.fail("an unindexable PT-0 query reached memory lookup")

        with monkeypatch.context() as patch:
            patch.setattr(memory_reader, "_entry_for_key", unexpected_memory_read)
            assert memory_reader._lookup_optional(artifact, key) is None
            with pytest.raises(PT0CacheMiss):
                memory_reader._lookup(artifact, key)

            def unexpected_pt1_read(*_args: Any, **_kwargs: Any) -> Any:
                pytest.fail("an unindexable query opened the PT-1 database")

            patch.setattr(pt1, "_connect", unexpected_pt1_read)
            assert pt1.get(
                artifact=artifact,
                key=key,
                key_bytes=key_bytes,
                key_hash=key_hash,
            ) is None
            assert pt1.get_by_physics_bucket(
                artifact=artifact,
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=rrd._sha256(bucket_bytes),
                query_key=key,
            ) is None
            for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
                rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                    projection_key,
                    rung_tag,
                )
                assert pt1.get_by_physics_ladder_bucket(
                    artifact=artifact,
                    rung_tag=rung_tag,
                    rung_key=rung_key,
                    rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
                    query_key=key,
                ) is None
            assert pt1._list_interpolation_candidates(
                artifact=artifact,
                replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
                query_key=key,
            ) == []

        persistent_reader = PT0DeterminismStore("replay", db_path=db_path)
        assert persistent_reader.persistent_store is not None
        with monkeypatch.context() as patch:
            patch.setattr(
                persistent_reader.persistent_store,
                "_connect",
                unexpected_pt1_read,
            )
            assert persistent_reader._lookup_optional(
                artifact,
                key,
                physics_bucket_key=bucket_key,
            ) is None
            assert persistent_reader._lookup_interpolated(artifact, key) is None
            with pytest.raises(PT0CacheMiss):
                persistent_reader._lookup(artifact, key)
        return

    memory_reader = PT0DeterminismStore("replay")
    memory_reader._entries = copy.deepcopy(memory_capture._entries)
    memory_reader.physics_bucket_entries = dict(
        memory_capture.physics_bucket_entries
    )
    assert memory_reader._lookup(artifact, key) == payload
    assert memory_reader._entry_for_physics_bucket(
        artifact,
        bucket_key,
        query_key=key,
    ) is not None

    persistent_reader = PT0DeterminismStore("replay", db_path=db_path)
    assert persistent_reader._lookup(artifact, key) == payload
    assert persistent_reader.hits == 1
    assert pt1.get(
        artifact=artifact,
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is not None
    assert pt1.get_by_physics_bucket(
        artifact=artifact,
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=rrd._sha256(bucket_bytes),
        query_key=key,
    ) is not None

    admitted = pt1._get_with_decoded(
        artifact=artifact,
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    )
    assert admitted is not None
    for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS:
        rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            key,
            rung_tag,
        )
        rung_bytes = canonical_json_bytes(rung_key)
        rung_hash = rrd._sha256(rung_bytes)
        with sqlite3.connect(db_path) as conn:
            (stored_rung_hash,) = conn.execute(
                f"SELECT {rrd._physics_ladder_hash_column(rung_tag)} "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert stored_rung_hash == rung_hash, (
            f"stored {rung_tag} hash {stored_rung_hash} != query hash {rung_hash}"
        )
        rung_hit = pt1.get_by_physics_ladder_bucket(
            artifact=artifact,
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rung_hash,
            query_key=key,
        )
        policy_refusal = not rrd.physics_control_rung_error_budget(
            key,
            key,
            rung_tag,
            source_payload=payload,
        )["accepted"]
        assert (rung_hit is None) is policy_refusal
    interpolation_candidates = pt1._list_interpolation_candidates(
        artifact=artifact,
        replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
        query_key=key,
    )
    assert [candidate["key_hash"] for candidate in interpolation_candidates] == [
        key_hash
    ]


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_subnormal_temperature_query_misses_pressure_only_row_before_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    persistent: bool,
) -> None:
    artifact = "freeze_gate_curve"
    stored_key = _freeze_gate_key()
    stored_key["controls"] = {"pressure_bar": 1.0}
    stored_key["vapor_pressure_provider_selection"] = None
    query_key = copy.deepcopy(stored_key)
    query_key["controls"]["T_K"] = 5e-324

    with pytest.raises(rrd.UncacheableKey):
        rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            query_key,
            "h40",
        )
    uncacheable = rrd._ladder_indexability(query_key)
    assert isinstance(uncacheable, rrd.UncacheableKey)
    assert uncacheable.rung_tag == "h40"
    assert uncacheable.field == "controls.T_K"

    db_path = tmp_path / "subnormal-temperature-query.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        artifact,
        stored_key,
        _valid_test_gate_payload(),
        law_disclosures=[],
    )
    if persistent:
        assert _persistent_artifact_count(db_path, artifact) == 1
        reader = PT0DeterminismStore("replay", db_path=db_path)
        assert reader.persistent_store is not None

        def unexpected_pt1_read(*_args: Any, **_kwargs: Any) -> Any:
            pytest.fail("unindexable query opened the PT-1 database")

        with monkeypatch.context() as patch:
            patch.setattr(
                reader.persistent_store,
                "_connect",
                unexpected_pt1_read,
            )
            with pytest.raises(PT0CacheMiss):
                reader._lookup(artifact, query_key)
        return

    reader = PT0DeterminismStore("replay")
    reader._entries = copy.deepcopy(capture._entries)
    reader.physics_bucket_entries = dict(capture.physics_bucket_entries)

    def unexpected_memory_read(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("unindexable query reached the PT-0 memory entry")

    with monkeypatch.context() as patch:
        patch.setattr(reader, "_entry_for_key", unexpected_memory_read)
        with pytest.raises(PT0CacheMiss):
            reader._lookup(artifact, query_key)


@pytest.mark.parametrize(
    ("bad_payload_checksum", "bad_repair_notices"),
    ((False, False), (True, False), (False, True)),
    ids=(
        "unprojectable-stored-key-is-corrupt",
        "bad-payload-checksum-is-corrupt",
        "bad-notices-still-corrupt",
    ),
)
def test_pt1_ladder_subnormal_key_is_wrapped_by_row_admission(
    tmp_path: Path,
    bad_payload_checksum: bool,
    bad_repair_notices: bool,
) -> None:
    db_path = tmp_path / "pt1-subnormal-ladder-key.sqlite"
    key = _freeze_gate_key()
    payload = _valid_test_gate_payload()
    capture = PT0DeterminismStore("capture", db_path=db_path)
    _store_raw_replay_payload(
        capture,
        "freeze_gate_curve",
        key,
        payload,
        law_disclosures=[],
    )
    original_key_hash = _key_hash(key)
    corrupt_key = copy.deepcopy(rrd._json_ready(key))
    corrupt_key["controls"]["T_K"] = 5e-324
    corrupt_key_bytes = canonical_json_bytes(corrupt_key)
    corrupt_key_hash = rrd._sha256(corrupt_key_bytes)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ?, "
            "payload_sha256 = CASE WHEN ? THEN ? ELSE payload_sha256 END, "
            "repair_notices_json = CASE WHEN ? THEN ? "
            "ELSE repair_notices_json END WHERE key_hash = ?",
            (
                corrupt_key_hash,
                corrupt_key_hash,
                sqlite3.Binary(corrupt_key_bytes),
                bad_payload_checksum,
                "0" * 64,
                bad_repair_notices,
                "[",
                original_key_hash,
            ),
        )

    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    assert math.isinf(
        rrd.physics_ladder_bucket_distance_from_replay_key(corrupt_key, rung_tag)
    )
    with pytest.raises(rrd.UncacheableKey):
        rrd.canonical_physics_ladder_bucket_key_from_replay_key(
            corrupt_key,
            rung_tag,
        )
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    if bad_payload_checksum:
        with pytest.raises(
            PT1PersistentStoreCorrupt,
            match="payload hash mismatch",
        ):
            PT1PersistentEquilibriumStore(db_path)._get_by_physics_ladder_bucket(
                artifact="freeze_gate_curve",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rung_hash,
                query_key=key,
            )
    elif bad_repair_notices:
        with pytest.raises(
            PT1PersistentStoreCorrupt,
            match="repair_notices_json is invalid JSON",
        ):
            PT1PersistentEquilibriumStore(db_path)._get_by_physics_ladder_bucket(
                artifact="freeze_gate_curve",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rung_hash,
                query_key=key,
            )
    else:
        with pytest.raises(
            PT1PersistentStoreCorrupt,
            match="stored key cannot reproduce its indexes",
        ):
            PT1PersistentEquilibriumStore(db_path)._get_by_physics_ladder_bucket(
                artifact="freeze_gate_curve",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rung_hash,
                query_key=key,
            )


def test_pt1_ladder_subnormal_stored_composition_is_integrity_corruption(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "subnormal-stored-composition.sqlite"
    key = _freeze_gate_key()
    store = PT0DeterminismStore("capture", db_path=db_path)
    _store_raw_replay_payload(
        store,
        "freeze_gate_curve",
        key,
        _valid_test_gate_payload(),
        law_disclosures=[],
    )
    original_hash = _key_hash(key)
    corrupt_key = copy.deepcopy(rrd._json_ready(key))
    corrupt_key["composition_mol_fraction"][0][1] = 5e-324
    corrupt_key_bytes = canonical_json_bytes(corrupt_key)
    corrupt_key_hash = rrd._sha256(corrupt_key_bytes)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? WHERE key_hash = ?",
            (
                corrupt_key_hash,
                corrupt_key_hash,
                sqlite3.Binary(corrupt_key_bytes),
                original_hash,
            ),
        )
        (stored_rung_hash,) = conn.execute(
            f"SELECT {rrd._physics_ladder_hash_column(rung_tag)} "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (corrupt_key_hash,),
        ).fetchone()
    assert stored_rung_hash == rung_hash

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="stored key cannot reproduce its indexes",
    ):
        PT1PersistentEquilibriumStore(db_path)._get_by_physics_ladder_bucket(
            artifact="freeze_gate_curve",
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rung_hash,
            query_key=key,
        )


def test_pt1_ladder_hit_ignores_unselected_sibling_distance(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pt1-unselected-sibling-distance.sqlite"
    key = _freeze_gate_key()
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        "freeze_gate_curve",
        key,
        _valid_test_gate_payload(),
        law_disclosures=[],
    )
    selected_rung = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    sibling_rung = next(
        rung_tag
        for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS
        if rung_tag != selected_rung
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            f"SET {rrd._physics_ladder_distance_column(sibling_rung)} = ? "
            "WHERE key_hash = ?",
            ("bad", _key_hash(key)),
        )

    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        selected_rung,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    assert PT1PersistentEquilibriumStore(db_path)._get_by_physics_ladder_bucket(
        artifact="freeze_gate_curve",
        rung_tag=selected_rung,
        rung_key=rung_key,
        rung_hash=rung_hash,
        query_key=key,
    ) is not None


@pytest.mark.parametrize(
    ("control_name", "invalid_value"),
    (("T_K", True), ("pressure_bar", True)),
    ids=("boolean-temperature", "boolean-pressure"),
)
@pytest.mark.parametrize(
    "reader",
    ("exact", "bucket", "ladder", "interpolation"),
)
def test_pt1_ladder_rejects_out_of_domain_controls_before_rederivation(
    tmp_path: Path,
    control_name: str,
    invalid_value: bool,
    reader: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / f"pt1-invalid-{control_name}-{reader}-key.sqlite"
    key = _c3a_ladder_key(
        "domain-source",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    _put_c3a_payload(db_path, key, "domain-source")

    original_key_hash = _key_hash(key)
    corrupt_key = copy.deepcopy(rrd._json_ready(key))
    corrupt_key["controls"][control_name] = invalid_value
    corrupt_key_bytes = canonical_json_bytes(corrupt_key)
    corrupt_key_hash = rrd._sha256(corrupt_key_bytes)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET key_bytes = ?, key_hash = ?, key_sha256 = ? "
            "WHERE key_hash = ?",
            (
                sqlite3.Binary(corrupt_key_bytes),
                corrupt_key_hash,
                corrupt_key_hash,
                original_key_hash,
            ),
        )

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    persistent = PT1PersistentEquilibriumStore(db_path)
    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match=rf"controls\.{control_name}",
    ):
        if reader == "exact":
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                    (corrupt_key_hash,),
                ).fetchone()
            assert row is not None
            persistent._entry_from_row(
                row,
                artifact="equilibrium_post_record",
            )
        elif reader == "bucket":
            persistent._get_by_physics_bucket(
                artifact="equilibrium_post_record",
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=rrd._sha256(bucket_bytes),
                query_key=key,
            )
        elif reader == "ladder":
            persistent._get_by_physics_ladder_bucket(
                artifact="equilibrium_post_record",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
                query_key=key,
            )
        else:
            persistent._list_interpolation_candidates(
                artifact="equilibrium_post_record",
                replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
                query_key=key,
            )

    # An unindexable query is rejected before any SQLite read. Keep the
    # selected indexes from the valid query; the invalid query itself is raw.
    connect_calls = 0

    def fail_if_read() -> Any:
        nonlocal connect_calls
        connect_calls += 1
        pytest.fail("unindexable query reached the PT1 store")

    monkeypatch.setattr(persistent, "_connect", fail_if_read)
    bad_query = copy.deepcopy(key)
    bad_query["controls"][control_name] = invalid_value
    bad_query_bytes = canonical_json_bytes(bad_query)
    if reader == "exact":
        assert persistent._get_with_decoded(
            artifact="equilibrium_post_record",
            key=bad_query,
            key_bytes=bad_query_bytes,
            key_hash=rrd._sha256(bad_query_bytes),
        ) is None
    elif reader == "bucket":
        assert persistent._get_by_physics_bucket(
            artifact="equilibrium_post_record",
            physics_bucket_key=bucket_key,
            physics_bucket_bytes=bucket_bytes,
            physics_bucket_hash=rrd._sha256(bucket_bytes),
            query_key=bad_query,
        ) is None
    elif reader == "ladder":
        assert persistent._get_by_physics_ladder_bucket(
            artifact="equilibrium_post_record",
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
            query_key=bad_query,
        ) is None
    else:
        assert persistent._list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
            query_key=bad_query,
        ) == []
    assert connect_calls == 0


def test_pt0_payload_collision_precedes_control_shape_rejection() -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    key = capture._equilibrium_key(sim)
    original_hash = _key_hash(key)
    corrupt_key = copy.deepcopy(rrd._json_ready(key))
    corrupt_key["controls"]["T_K"] = True
    corrupt_key_bytes = canonical_json_bytes(corrupt_key)
    corrupt_hash = rrd._sha256(corrupt_key_bytes)
    corrupt_bucket = canonical_physics_bucket_key_from_replay_key(key)
    corrupt_bucket["physics_bucket"]["controls"]["T_K"] = True
    corrupt_bucket_bytes = canonical_json_bytes(corrupt_bucket)
    corrupt_bucket_hash = rrd._sha256(corrupt_bucket_bytes)

    row = copy.deepcopy(capture._entries[original_hash])
    row.update(
        key=corrupt_key,
        key_bytes=corrupt_key_bytes.decode("utf-8"),
        key_hash=corrupt_hash,
        physics_bucket_key=corrupt_bucket,
        physics_bucket_hash=corrupt_bucket_hash,
        payload_hash="0" * 64,
    )
    capture._entries[corrupt_hash] = row
    capture.physics_bucket_entries[corrupt_bucket_hash] = corrupt_hash

    with pytest.raises(
        rrd.PT0CacheCollision,
        match="stored payload bytes mismatch",
    ):
        capture._entry_for_physics_bucket(
            "equilibrium_post_record",
            corrupt_bucket,
            query_key=corrupt_key,
        )


def test_pt0_exact_admission_rejects_boolean_control_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    key = capture._equilibrium_key(sim)
    original_hash = _key_hash(key)
    corrupt_key = copy.deepcopy(rrd._json_ready(key))
    corrupt_key["controls"]["T_K"] = True
    corrupt_key_bytes = canonical_json_bytes(corrupt_key)
    corrupt_hash = rrd._sha256(corrupt_key_bytes)
    row = copy.deepcopy(capture._entries[original_hash])
    row.update(
        key=corrupt_key,
        key_bytes=corrupt_key_bytes.decode("utf-8"),
        key_hash=corrupt_hash,
    )
    capture._entries[corrupt_hash] = row

    reader = PT0DeterminismStore("replay")
    reader._entries = capture._entries

    def unexpected_read(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("unindexable exact query reached PT-0 row admission")

    monkeypatch.setattr(reader, "_entry_for_key", unexpected_read)
    assert reader._lookup_optional("equilibrium_post_record", corrupt_key) is None
    assert reader.hits == 0


def test_pt1_shard_copy_rejects_stored_control_shape_as_corrupt(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "copy-invalid-control-source.sqlite"
    target_path = tmp_path / "copy-invalid-control-target.sqlite"
    key = _c3a_ladder_key(
        "copy-invalid-control",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    _put_c3a_payload(source_path, key, "copy-invalid-control")
    corrupt_key = copy.deepcopy(rrd._json_ready(key))
    corrupt_key["controls"]["T_K"] = True
    corrupt_key_bytes = canonical_json_bytes(corrupt_key)
    corrupt_key_hash = rrd._sha256(corrupt_key_bytes)
    with sqlite3.connect(source_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? WHERE key_hash = ?",
            (
                corrupt_key_hash,
                corrupt_key_hash,
                sqlite3.Binary(corrupt_key_bytes),
                _key_hash(key),
            ),
        )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match=r"controls\.T_K",
    ):
        rrd._copy_pt1_equilibrium_rows(
            (source_path,),
            target_path,
            require_capture_epoch_match=False,
        )

    with sqlite3.connect(target_path) as conn:
        (target_rows,) = conn.execute(
            f"SELECT COUNT(*) FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert target_rows == 0


def test_pt1_shard_copy_refuses_subnormal_key_with_missing_ladder_indexes(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "copy-subnormal-source.sqlite"
    target_path = tmp_path / "copy-subnormal-target.sqlite"
    key = _c3a_ladder_key(
        "copy-subnormal-control",
        feo_fraction=0.123456,
        temperature_K=1234.5678,
    )
    _put_c3a_payload(source_path, key, "copy-subnormal-control")
    corrupt_key = copy.deepcopy(rrd._json_ready(key))
    corrupt_key["controls"]["T_K"] = 5e-324
    corrupt_key_bytes = canonical_json_bytes(corrupt_key)
    corrupt_key_hash = rrd._sha256(corrupt_key_bytes)
    with sqlite3.connect(source_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ? WHERE key_hash = ?",
            (
                corrupt_key_hash,
                corrupt_key_hash,
                sqlite3.Binary(corrupt_key_bytes),
                _key_hash(key),
            ),
        )
    missing_index_columns = [
        "physics_bucket_schema_version",
        "physics_bucket_sha256",
        "replay_scope_sha256",
        "physics_key_bytes",
        *(
            column
            for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS
            for column in (
                rrd._physics_ladder_hash_column(rung_tag),
                rrd._physics_ladder_distance_column(rung_tag),
            )
        ),
    ]
    assignments = ", ".join(
        f'"{column}" = NULL' for column in missing_index_columns
    )
    with sqlite3.connect(source_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {assignments} "
            "WHERE key_hash = ?",
            (corrupt_key_hash,),
        )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="stored key cannot reproduce its indexes",
    ):
        rrd._copy_pt1_equilibrium_rows(
            (source_path,),
            target_path,
            require_capture_epoch_match=False,
        )

    with sqlite3.connect(target_path) as conn:
        (target_rows,) = conn.execute(
            f"SELECT COUNT(*) FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert target_rows == 0


def test_pt1_shard_merge_wraps_nested_stored_repair_notices(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "merge-source-deep-notice.sqlite"
    target_path = tmp_path / "merge-target-deep-notice.sqlite"
    key, payload = _repair_notice_test_record()
    for db_path in (source_path, target_path):
        capture = PT0DeterminismStore("capture", db_path=db_path)
        capture._store(
            "freeze_gate_curve",
            key,
            payload,
            repair_notices=[],
            law_disclosures=[],
        )
    with sqlite3.connect(source_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET repair_notices_json = ?",
            ("[" * 10_000 + "0" + "]" * 10_000,),
        )

    with pytest.raises(PT1PersistentStoreCorrupt) as raised:
        rrd._copy_pt1_equilibrium_rows(
            (source_path,),
            target_path,
            require_capture_epoch_match=False,
        )
    assert isinstance(raised.value.__cause__, RecursionError)


def test_pt1_shard_first_insert_admits_nested_repair_notices(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "first-insert-deep-notice-source.sqlite"
    target_path = tmp_path / "first-insert-deep-notice-target.sqlite"
    key, payload = _repair_notice_test_record()
    capture = PT0DeterminismStore("capture", db_path=source_path)
    capture._store(
        "freeze_gate_curve",
        key,
        payload,
        repair_notices=[],
        law_disclosures=[],
    )
    key_hash = rrd._sha256(canonical_json_bytes(key))
    with sqlite3.connect(source_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET repair_notices_json = ? WHERE key_hash = ?",
            ("[" * 10_000 + "0" + "]" * 10_000, key_hash),
        )

    with pytest.raises(PT1PersistentStoreCorrupt) as raised:
        rrd._copy_pt1_equilibrium_rows(
            (source_path,),
            target_path,
            require_capture_epoch_match=False,
        )
    assert isinstance(raised.value.__cause__, RecursionError)


@pytest.mark.parametrize(
    ("corruption", "error_type"),
    (
        ("missing-vapor-authority", GrindSourceGateError),
        ("null-stamp-internal-analytical", PT1PersistentStoreCorrupt),
    ),
)
def test_pt1_row_copy_rechecks_strict_source_validation_before_first_insert(
    tmp_path: Path,
    corruption: str,
    error_type: type[Exception],
) -> None:
    source_path = tmp_path / "strict-copy-source.sqlite"
    target_path = tmp_path / "strict-copy-target.sqlite"
    key = _strict_vapor_key()
    _put_c3a_payload(source_path, key, "missing-vapor-authority")
    key_hash = _key_hash(key)
    with sqlite3.connect(source_path) as conn:
        (payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        payload = json.loads(bytes(payload_bytes))
        if corruption == "missing-vapor-authority":
            payload["authority"].pop("vapor_pressure")
        else:
            payload["authority"]["backend"] = {
                "backend_name": "InternalAnalyticalBackend",
                "backend_class": "simulator.backends.InternalAnalyticalBackend",
            }
        invalid_payload_bytes = canonical_json_bytes(payload)
        assignments = "payload_bytes = ?, payload_sha256 = ?"
        if corruption == "null-stamp-internal-analytical":
            assignments += ", payload_codec_version = NULL"
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {assignments} "
            "WHERE key_hash = ?",
            (
                sqlite3.Binary(invalid_payload_bytes),
                rrd._sha256(invalid_payload_bytes),
                key_hash,
            ),
        )

    with pytest.raises(error_type):
        rrd._copy_pt1_equilibrium_rows(
            (source_path,),
            target_path,
            require_capture_epoch_match=False,
            strict_source_validation=True,
        )

    with sqlite3.connect(target_path) as conn:
        (target_rows,) = conn.execute(
            f"SELECT COUNT(*) FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert target_rows == 0


@pytest.mark.parametrize(
    "key_hashes",
    (None, []),
    ids=("all-keys", "empty-selection"),
)
@pytest.mark.parametrize(
    "target_exists",
    (False, True),
    ids=("target-absent", "target-existing"),
)
def test_pt1_merge_refuses_missing_source_table_before_target_touch(
    tmp_path: Path,
    key_hashes: list[str] | None,
    target_exists: bool,
) -> None:
    source = tmp_path / "missing-pt1-source.sqlite"
    target = tmp_path / "merge-target.sqlite"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE unrelated (value TEXT)")
    if target_exists:
        PT1PersistentEquilibriumStore(target)
    target_before = target.read_bytes() if target_exists else None

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="unrecognized equilibrium table layout",
    ):
        rrd._copy_pt1_equilibrium_rows(
            (source,),
            target,
            require_capture_epoch_match=False,
            key_hashes=key_hashes,
        )

    if target_before is None:
        assert not target.exists()
    else:
        assert target.read_bytes() == target_before


@pytest.mark.parametrize(
    "key_hashes",
    (None, []),
    ids=("all-keys", "empty-selection"),
)
@pytest.mark.parametrize(
    "target_exists",
    (False, True),
    ids=("target-absent", "target-existing"),
)
def test_pt1_merge_refuses_empty_key_only_source_before_target_touch(
    tmp_path: Path,
    key_hashes: list[str] | None,
    target_exists: bool,
) -> None:
    source = tmp_path / "empty-key-only-source.sqlite"
    target = tmp_path / "key-only-merge-target.sqlite"
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"CREATE TABLE {PT1_EQUILIBRIUM_TABLE} ("
            "key_hash TEXT, key_sha256 TEXT, key_bytes BLOB, "
            "engine_version TEXT, corpus_version TEXT)"
        )
    if target_exists:
        PT1PersistentEquilibriumStore(target)
    target_before = target.read_bytes() if target_exists else None

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="missing row-copy columns",
    ):
        rrd._copy_pt1_equilibrium_rows(
            (source,),
            target,
            require_capture_epoch_match=False,
            key_hashes=key_hashes,
        )

    if target_before is None:
        assert not target.exists()
    else:
        assert target.read_bytes() == target_before


@pytest.mark.parametrize(
    "has_points",
    (False, True),
    ids=("empty-selection", "selected-points"),
)
def test_pt1_merge_refuses_source_missing_key_hash_before_target_creation(
    tmp_path: Path,
    has_points: bool,
) -> None:
    source = tmp_path / "missing-key-hash-source.sqlite"
    target = tmp_path / "missing-key-hash-target.sqlite"
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"CREATE TABLE {PT1_EQUILIBRIUM_TABLE} ("
            "artifact TEXT, payload_bytes BLOB)"
        )
        if has_points:
            conn.execute(
                f"INSERT INTO {PT1_EQUILIBRIUM_TABLE} "
                "(artifact, payload_bytes) VALUES (?, ?)",
                ("freeze_gate_curve", sqlite3.Binary(b"{}")),
            )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="missing query columns: fields=key_hash",
    ):
        rrd._copy_pt1_equilibrium_rows(
            (source,),
            target,
            require_capture_epoch_match=False,
            key_hashes=["selected"] if has_points else [],
        )

    assert not target.exists()


def test_pt1_merge_refuses_empty_unrecognized_source_before_target_creation(
    tmp_path: Path,
) -> None:
    source = tmp_path / "empty-unrecognized-source.sqlite"
    target = tmp_path / "empty-unrecognized-target.sqlite"
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"CREATE TABLE {PT1_EQUILIBRIUM_TABLE} ("
            "key_hash TEXT, artifact TEXT, payload_bytes BLOB)"
        )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="missing full admission columns: fields=",
    ):
        rrd._copy_pt1_equilibrium_rows(
            (source,),
            target,
            require_capture_epoch_match=False,
            key_hashes=[],
        )

    assert not target.exists()


def test_pt1_merge_reads_source_on_its_validated_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "single-connection-source.sqlite"
    target = tmp_path / "single-connection-target.sqlite"
    _capture_pt0_gate_curve(source, solidus_T_C=1100.0)
    source_uri = f"{source.resolve().as_uri()}?mode=ro"
    original_connect = rrd.sqlite3.connect
    source_connections: list[str] = []

    def counting_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if database == source_uri:
            source_connections.append(str(database))
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(rrd.sqlite3, "connect", counting_connect)
    result = rrd._copy_pt1_equilibrium_rows(
        (source,),
        target,
        require_capture_epoch_match=False,
    )

    assert source_connections == [source_uri]
    assert result["inserted_rows"] == 1


def test_pt1_strict_shard_copy_skips_stale_codec_row(
    tmp_path: Path,
) -> None:
    source = tmp_path / "stale-codec-source.sqlite"
    target = tmp_path / "stale-codec-target.sqlite"
    key = _put_strict_pt1_equilibrium_row(
        source,
        source="builtin_authoritative",
    )
    key_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = 0 WHERE key_hash = ?",
            (key_hash,),
        )

    copied = rrd._copy_pt1_equilibrium_rows(
        (source,),
        target,
        require_capture_epoch_match=False,
        strict_source_validation=True,
    )

    # Copy the row, but skip admission until recapture replaces its stale codec.
    assert copied["inserted_rows"] == 1
    with sqlite3.connect(source) as conn:
        key_bytes, payload_bytes, payload_hash = conn.execute(
            f"SELECT key_bytes, payload_bytes, payload_sha256 "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    key_bytes = bytes(key_bytes)
    payload_bytes = bytes(payload_bytes)
    payload = json.loads(payload_bytes)
    store = PT1PersistentEquilibriumStore(target)
    assert store.get(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is None
    with sqlite3.connect(target) as conn:
        (copied_codec,) = conn.execute(
            f"SELECT payload_codec_version FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert copied_codec == 0

    store.put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=str(payload_hash),
        law_disclosures=[],
    )
    assert store.get(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is not None


def test_pt1_shard_copy_rejects_embedded_artifact_mismatch_before_stale_codec(
    tmp_path: Path,
) -> None:
    source = tmp_path / "artifact-mismatch-source.sqlite"
    target = tmp_path / "artifact-mismatch-target.sqlite"
    key = _put_strict_pt1_equilibrium_row(
        source,
        source="builtin_authoritative",
    )
    original_hash = _key_hash(key)
    mismatched_key = copy.deepcopy(key)
    mismatched_key["artifact"] = "freeze_gate_curve"
    mismatched_bytes = canonical_json_bytes(mismatched_key)
    mismatched_hash = rrd._sha256(mismatched_bytes)
    with sqlite3.connect(source) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET key_bytes = ?, key_hash = ?, key_sha256 = ?, "
            "payload_codec_version = 0 WHERE key_hash = ?",
            (
                sqlite3.Binary(mismatched_bytes),
                mismatched_hash,
                mismatched_hash,
                original_hash,
            ),
        )

    with pytest.raises(PT1PersistentStoreCorrupt, match="fields=artifact"):
        rrd._copy_pt1_equilibrium_rows(
            (source,),
            target,
            require_capture_epoch_match=False,
        )


def test_pt1_strict_shard_copy_applies_policy_before_stale_codec_skip(
    tmp_path: Path,
) -> None:
    source = tmp_path / "stale-policy-source.sqlite"
    target = tmp_path / "stale-policy-target.sqlite"
    key = _put_strict_pt1_equilibrium_row(
        source,
        source="builtin_authoritative",
    )
    key_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    with sqlite3.connect(source) as conn:
        (payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        payload = json.loads(bytes(payload_bytes))
        payload["last_vapor_pressures_source"]["SiO"] = "builtin_fallback"
        payload_bytes = canonical_json_bytes(payload)
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ?, "
            "payload_codec_version = 0 WHERE key_hash = ?",
            (
                sqlite3.Binary(payload_bytes),
                hashlib.sha256(payload_bytes).hexdigest(),
                key_hash,
            ),
        )

    with pytest.raises(GrindSourceGateError, match="builtin_fallback"):
        rrd._copy_pt1_equilibrium_rows(
            (source,),
            target,
            require_capture_epoch_match=False,
            strict_source_validation=True,
        )

    with sqlite3.connect(target) as conn:
        (target_rows,) = conn.execute(
            f"SELECT COUNT(*) FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert target_rows == 0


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


def test_pt1_exact_lookup_skips_stale_local_row_for_current_attached_base(
    tmp_path: Path,
) -> None:
    base_db = tmp_path / "current-base.db"
    local_db = tmp_path / "stale-local.db"
    _base_store, _base_sim, _base_fO2, base_curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    _local_store, _local_sim, _local_fO2, _local_curve = _capture_pt0_gate_curve(
        local_db,
        solidus_T_C=1200.0,
    )
    with sqlite3.connect(local_db) as conn:
        (key_hash,) = conn.execute(
            f"SELECT key_hash FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    _set_pt1_payload_codec_version(
        local_db,
        key_hash,
        rrd.PT0_GATE_CURVE_CODEC_VERSION - 1,
    )

    replay = PT0DeterminismStore(
        "replay",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)

    assert replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    ) == base_curve
    assert replay.hits == 1


def test_gate_curve_codec_stamp_survives_seed_and_replays_from_target(
    tmp_path: Path,
) -> None:
    shard_db = tmp_path / "capture-shard.db"
    target_db = tmp_path / "seeded-base.db"
    _capture, _capture_sim, _capture_fO2, curve = _capture_pt0_gate_curve(
        shard_db,
        solidus_T_C=1100.0,
    )

    seed_cache(target_db, [shard_db])

    with sqlite3.connect(target_db) as conn:
        (stored_version,) = conn.execute(
            f"SELECT payload_codec_version FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert stored_version == rrd.PT0_GATE_CURVE_CODEC_VERSION

    replay = PT0DeterminismStore("replay", db_path=target_db)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)
    assert replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    ) == curve
    assert replay.hits == 1


@pytest.mark.parametrize("transport", ("seed", "populate", "epoch"))
@pytest.mark.parametrize(
    "disclosures",
    (
        (),
        (
            {
                "law_id": "FeO_association_gas:diagnostic",
                "provenance": "fixture",
                "authority": "diagnostic/extrapolated",
                "certified_band_K": None,
                "anchor_gaps_dex": {},
                "closer": "fixture",
                "certification_route": [],
                "evaluation_count": 1,
            },
        ),
    ),
    ids=("measured-empty", "measured-disclosure"),
)
def test_pt1_assembly_transports_measured_gate_disclosures_and_hits(
    tmp_path: Path,
    transport: str,
    disclosures: tuple[Mapping[str, Any], ...],
) -> None:
    shard_db = tmp_path / "capture-shard.sqlite"
    target_db = tmp_path / "assembled-cache.sqlite"
    _capture, _capture_sim, _capture_fO2, curve = _capture_pt0_gate_curve(
        shard_db,
        solidus_T_C=1100.0,
        law_disclosures=disclosures,
    )

    if transport == "seed":
        seed_cache(target_db, [shard_db])
    elif transport == "populate":
        from scripts import populate_reduced_real_cache

        populate_reduced_real_cache._merge_cache_shard(shard_db, target_db)
    else:
        from scripts import epoch_grind

        epoch_grind.merge_epoch_shards(target_db, [shard_db])

    with sqlite3.connect(target_db) as conn:
        (stored_disclosures,) = conn.execute(
            f"SELECT law_disclosures_json FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert json.loads(stored_disclosures) == list(disclosures)

    replay = PT0DeterminismStore("replay", db_path=target_db)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)
    assert replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    ) == curve
    assert replay.hits == 1
    assert replay._accepted_hit_disclosures == list(disclosures)


def test_populate_accepts_identical_pt1_payloads_with_different_capture_times(
    tmp_path: Path,
) -> None:
    from scripts import populate_reduced_real_cache

    shard_db = tmp_path / "capture-shard.sqlite"
    target_db = tmp_path / "target-cache.sqlite"
    _capture_pt0_gate_curve(
        shard_db,
        solidus_T_C=1100.0,
        law_disclosures=[],
    )
    with sqlite3.connect(shard_db) as source, sqlite3.connect(target_db) as target:
        source.backup(target)
    with sqlite3.connect(target_db) as connection:
        connection.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET created_at=?",
            ("2000-01-01T00:00:00Z",),
        )

    with sqlite3.connect(shard_db) as source, sqlite3.connect(target_db) as target:
        source_payload = source.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()[0]
        target_payload = target.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()[0]
        assert bytes(source_payload) == bytes(target_payload)
        source_created_at = source.execute(
            f"SELECT created_at FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()[0]
        target_created_at = target.execute(
            f"SELECT created_at FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()[0]
        assert source_created_at != target_created_at

    populate_reduced_real_cache._merge_cache_shard(shard_db, target_db)

    with sqlite3.connect(target_db) as connection:
        merged_payload = connection.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()[0]
        assert bytes(merged_payload) == bytes(source_payload)


def test_pt1_exact_replay_reuses_persistent_admission_decode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "single-admission-decode.sqlite"
    _capture, _capture_sim, _capture_fO2, curve = _capture_pt0_gate_curve(
        db_path,
        solidus_T_C=1100.0,
        law_disclosures=[],
    )
    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)

    original_decode = rrd._curve_from_payload
    calls = 0

    def count_curve_decode(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return original_decode(*args, **kwargs)

    monkeypatch.setattr(rrd, "_curve_from_payload", count_curve_decode)
    assert replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    ) == curve
    assert replay.hits == 1
    assert calls == 1


@pytest.mark.parametrize("transport", ("seed", "populate", "epoch"))
def test_pt1_assembly_replaces_stale_equilibrium_payload_bytes(
    tmp_path: Path,
    transport: str,
) -> None:
    from simulator.reduced_real_determinism import (
        PT1_EQUILIBRIUM_PAYLOAD_CODEC_VERSION,
    )

    shard_db = tmp_path / "fresh-equilibrium-shard.sqlite"
    target_db = tmp_path / "stale-equilibrium-target.sqlite"
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    sim._last_vapor_pressures_source = {"SiO": "builtin_authoritative"}
    result.vapor_pressures_source = {"SiO": "builtin_authoritative"}
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    assert key["vapor_pressure_provider_selection"] == "builtin-vapor-pressure"
    payload["authority"]["vapor_pressure"] = _alphamelts_record_authority()[
        "vapor_pressure"
    ]
    capture._store("equilibrium_post_record", key, payload, law_disclosures=[])
    key_hash = hashlib.sha256(canonical_json_bytes(key)).hexdigest()
    payload_bytes = canonical_json_bytes(payload)
    PT1PersistentEquilibriumStore(shard_db).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=canonical_json_bytes(key),
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
        law_disclosures=[],
    )

    with sqlite3.connect(shard_db) as conn:
        (fresh_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        legacy_payload_bytes = canonical_json_bytes(
            {**payload, "legacy_equilibrium_marker": "old-row"}
        )
    # The target is a second real PT1 store with the same key and legacy bytes.
    target_store = PT1PersistentEquilibriumStore(target_db)
    with sqlite3.connect(shard_db) as source_conn, target_store._connect() as target_conn:
        source_conn.backup(target_conn)
    with sqlite3.connect(target_db) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ?, payload_codec_version = ? "
            "WHERE key_hash = ?",
            (
                sqlite3.Binary(legacy_payload_bytes),
                hashlib.sha256(legacy_payload_bytes).hexdigest(),
                PT1_EQUILIBRIUM_PAYLOAD_CODEC_VERSION - 1,
                key_hash,
            ),
        )

    if transport == "seed":
        seed_cache(target_db, [shard_db])
    elif transport == "populate":
        from scripts import populate_reduced_real_cache

        populate_reduced_real_cache._merge_cache_shard(shard_db, target_db)
    else:
        from scripts import epoch_grind

        epoch_grind.merge_epoch_shards(target_db, [shard_db])

    with sqlite3.connect(target_db) as conn:
        (stored_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert bytes(stored_payload_bytes) == bytes(fresh_payload_bytes)


    replay = PT0DeterminismStore("replay", db_path=target_db)
    assert replay._lookup("equilibrium_post_record", key) is not None
    assert replay.hits == 1


def test_epoch_seed_migrates_b265_columns_and_legacy_row_still_misses(
    tmp_path: Path,
) -> None:
    from scripts import epoch_grind

    base_db = tmp_path / "unmigrated-b265-base.sqlite"
    shard_db = tmp_path / "seeded-epoch-shard.sqlite"
    _capture, _capture_sim, _capture_fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
        law_disclosures=[],
    )
    with sqlite3.connect(base_db) as conn:
        (key_hash,) = conn.execute(
            f"SELECT key_hash FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} DROP COLUMN payload_codec_version"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} DROP COLUMN law_disclosures_json"
        )
    base_sha256 = hashlib.sha256(base_db.read_bytes()).hexdigest()

    summary = epoch_grind.seed_job_cache(
        shard_db,
        base_db,
        point_sources=[{"point_id": key_hash, "source": "ladder_polish"}],
        job_id="job-a",
    )

    assert summary["seed_rows"] == 1
    with sqlite3.connect(base_db) as conn:
        columns = {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})")
        }
        assert not {"payload_codec_version", "law_disclosures_json"} & columns
    with sqlite3.connect(shard_db) as conn:
        shard_columns = {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})")
        }
        assert {"payload_codec_version", "law_disclosures_json"} <= shard_columns
        (shard_codec, shard_disclosures) = conn.execute(
            f"SELECT payload_codec_version, law_disclosures_json "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert hashlib.sha256(base_db.read_bytes()).hexdigest() == base_sha256
    assert (shard_codec, shard_disclosures) == (None, None)

    replay = PT0DeterminismStore(
        "replay",
        db_path=shard_db,
        read_only_base_db_path=base_db,
    )
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)
    with pytest.raises(PT0CacheMiss):
        replay.replay_gate_curve(
            replay_sim,
            fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
        )
    assert replay.hits == 0


@pytest.mark.parametrize(
    ("strict_vapor_gate", "stale_epoch", "expected"),
    (
        (False, False, "seed"),
        (True, True, "stale-rejection"),
        (True, False, "strict-rejection"),
    ),
)
def test_epoch_seed_checks_epoch_eligibility_before_optional_vapor_gate(
    tmp_path: Path,
    strict_vapor_gate: bool,
    stale_epoch: bool,
    expected: str,
) -> None:
    from scripts import epoch_grind

    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    sim._last_vapor_pressures_source = {"SiO": "builtin_fallback"}
    result.vapor_pressures_source = {"SiO": "builtin_fallback"}
    key = capture._equilibrium_key(sim)
    schema = epoch_grind.RecipeSchema()
    key.update(
        {
            "allowlist_version": schema.allowlist_version,
            "recipe_schema_version": schema.recipe_schema_version,
            "recipe_id": "epoch-seed-vapor-policy",
        }
    )
    if stale_epoch:
        key["allowlist_version"] = "stale-allowlist"
    payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record",
        sim,
        result,
    )
    provider = dict(payload["authority"]["vapor_pressure"])
    provider["resolved_role"] = "fallback"
    provider["fallback_provider_id"] = provider["resolved_provider_id"]
    provider["fallback_allowed"] = True
    payload["authority"]["vapor_pressure"] = provider

    base_db = tmp_path / f"seed-vapor-{expected}-base.sqlite"
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    PT1PersistentEquilibriumStore(base_db).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
        law_disclosures=[],
    )

    seed_args = {
        "point_sources": [{"point_id": key_hash, "source": "ladder_polish"}],
        "job_id": "job-vapor-policy",
        "expected_seed_epoch": epoch_grind._current_seed_epoch_identity(),
        "strict_vapor_gate": strict_vapor_gate,
    }
    if expected == "strict-rejection":
        with pytest.raises(GrindSourceGateError):
            epoch_grind.seed_job_cache(
                tmp_path / f"seed-vapor-{expected}-shard.sqlite",
                base_db,
                **seed_args,
            )
        return

    summary = epoch_grind.seed_job_cache(
        tmp_path / f"seed-vapor-{expected}-shard.sqlite",
        base_db,
        **seed_args,
    )
    if expected == "stale-rejection":
        assert summary["seed_rows"] == 0
        assert summary["rejected_seed_rows"] == 1
        assert summary["rejected_seed_point_sources"][0]["reason"] == (
            "allowlist_version_mismatch"
        )
    else:
        assert summary["seed_rows"] == 1
        assert summary["rejected_seed_rows"] == 0


@pytest.mark.parametrize("path", ("epoch-seed", "shared-copy"))
def test_epoch_seed_rejects_current_layout_source_with_invalid_store_stamp(
    tmp_path: Path,
    path: str,
) -> None:
    from scripts import epoch_grind

    base_db = tmp_path / f"invalid-stamp-{path}-base.sqlite"
    _capture, _capture_sim, _capture_fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
        law_disclosures=[],
    )
    with sqlite3.connect(base_db) as conn:
        (key_hash,) = conn.execute(
            f"SELECT key_hash FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'pt1'"
        )

    target_db = tmp_path / f"invalid-stamp-{path}-target.sqlite"
    if path == "epoch-seed":
        epoch_grind.seed_job_cache(
            target_db,
            base_db,
            point_sources=[{"point_id": key_hash, "source": "ladder_polish"}],
            job_id="job-a",
        )
    else:
        rrd._copy_pt1_equilibrium_rows(
            (base_db,),
            target_db,
            require_capture_epoch_match=False,
        )

    with sqlite3.connect(target_db) as conn:
        (store_stamp,) = conn.execute(
            f"SELECT store_schema_version FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert store_stamp == rrd.PT1_STORE_SCHEMA_VERSION


@pytest.mark.parametrize(
    "strict_vapor_gate",
    (False, True),
    ids=("non-strict", "strict"),
)
def test_epoch_seed_rejects_invalid_notices_before_stale_epoch(
    tmp_path: Path,
    strict_vapor_gate: bool,
) -> None:
    from scripts import epoch_grind

    key = _c3a_ladder_key(
        "invalid-notices-before-stale-seed",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key["allowlist_version"] = "stale-allowlist"
    base_db = tmp_path / f"invalid-notices-{strict_vapor_gate}-base.sqlite"
    _put_c3a_payload(base_db, key, "invalid-notices-before-stale-seed")
    key_hash = _key_hash(key)
    with sqlite3.connect(base_db) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET repair_notices_json = ? WHERE key_hash = ?",
            ("[", key_hash),
        )

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="repair_notices_json is invalid JSON",
    ):
        epoch_grind.seed_job_cache(
            tmp_path / f"invalid-notices-{strict_vapor_gate}-shard.sqlite",
            base_db,
            point_sources=[{"point_id": key_hash, "source": "ladder_polish"}],
            job_id="invalid-notices-before-stale-seed",
            expected_seed_epoch=epoch_grind._current_seed_epoch_identity(),
            strict_vapor_gate=strict_vapor_gate,
        )


@pytest.mark.parametrize(
    "strict_vapor_gate",
    (False, True),
    ids=("non-strict", "strict"),
)
def test_epoch_seed_rejects_noncanonical_key_before_stale_epoch(
    tmp_path: Path,
    strict_vapor_gate: bool,
) -> None:
    from scripts import epoch_grind

    key = _c3a_ladder_key(
        "noncanonical-key-before-stale-seed",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key["allowlist_version"] = "stale-allowlist"
    base_db = tmp_path / f"noncanonical-key-{strict_vapor_gate}-base.sqlite"
    _put_c3a_payload(base_db, key, "noncanonical-key-before-stale-seed")
    canonical_key_bytes = canonical_json_bytes(key)
    noncanonical_key_bytes = b" " + canonical_key_bytes
    key_hash = rrd._sha256(noncanonical_key_bytes)
    with sqlite3.connect(base_db) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ?",
            (
                key_hash,
                key_hash,
                sqlite3.Binary(noncanonical_key_bytes),
            ),
        )

    with pytest.raises(
        rrd.PT1PersistentStoreCorrupt,
        match="non-canonical request bytes",
    ):
        epoch_grind.seed_job_cache(
            tmp_path / f"noncanonical-key-{strict_vapor_gate}-shard.sqlite",
            base_db,
            point_sources=[{"point_id": key_hash, "source": "ladder_polish"}],
            job_id="noncanonical-key-before-stale-seed",
            expected_seed_epoch=epoch_grind._current_seed_epoch_identity(),
            strict_vapor_gate=strict_vapor_gate,
        )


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


@pytest.mark.parametrize("persistent_backing", (False, True), ids=("memory", "pt1"))
def test_pt0_recapture_updates_live_entry_with_merged_notices(
    tmp_path: Path,
    persistent_backing: bool,
) -> None:
    db_path = (
        tmp_path / "same-instance-notice-recapture.sqlite"
        if persistent_backing
        else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    notice_a = {"kind": "repair_a"}
    notice_b = {"kind": "repair_b"}

    _store_repair_notice_test_record(capture, notices=[notice_a])
    _store_repair_notice_test_record(capture, notices=[notice_a, notice_b])

    same_instance_entry, same_instance_notices = (
        _replay_repair_notice_test_record(capture)
    )
    _key, expected_payload = _repair_notice_test_record()
    assert same_instance_entry == expected_payload
    assert same_instance_notices == [notice_a, notice_b]

    if persistent_backing:
        reopened_entry, reopened_notices = _replay_repair_notice_test_record(
            PT0DeterminismStore("replay", db_path=db_path)
        )
        assert reopened_entry == same_instance_entry
        assert reopened_notices == same_instance_notices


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


def test_pt1_concurrent_row_copy_checks_and_writes_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    entry = next(iter(capture._entries.values()))
    key = entry["key"]
    key_hash = entry["key_hash"]
    key_bytes = entry["key_bytes"].encode("utf-8")
    first_payload = copy.deepcopy(entry["payload"])
    second_payload = copy.deepcopy(first_payload)
    second_payload["equilibrium_result"]["vapor_pressures_Pa"]["SiO"] = 2.0
    assert canonical_json_bytes(first_payload) != canonical_json_bytes(
        second_payload
    )

    source_paths = (tmp_path / "first-source.sqlite", tmp_path / "second-source.sqlite")
    for source_path, payload in zip(
        source_paths,
        (first_payload, second_payload),
    ):
        payload_bytes = canonical_json_bytes(payload)
        PT1PersistentEquilibriumStore(source_path).put(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
            repair_notices_json=entry["repair_notices_json"],
            law_disclosures=entry["law_disclosures"],
        )

    target_path = tmp_path / "atomic-row-copy-target.sqlite"
    PT1PersistentEquilibriumStore(target_path)
    admission_barrier = threading.Barrier(2)
    original_admission = rrd._pt1_row_admission

    def synchronized_admission(row):
        try:
            admission_barrier.wait(timeout=1.0)
        except threading.BrokenBarrierError:
            pass
        return original_admission(row)

    monkeypatch.setattr(rrd, "_pt1_row_admission", synchronized_admission)

    def copy_source(source_path: Path) -> str:
        try:
            result = rrd._copy_pt1_equilibrium_rows(
                (source_path,),
                target_path,
                require_capture_epoch_match=False,
            )
        except rrd._PT1CacheMergeCollision:
            return "collision"
        return "copied" if result["inserted_rows"] == 1 else "unchanged"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(copy_source, source_paths))

    assert sorted(outcomes) == ["collision", "copied"]
    with sqlite3.connect(target_path) as conn:
        row = conn.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert row is not None
    assert bytes(row[0]) in {
        canonical_json_bytes(first_payload),
        canonical_json_bytes(second_payload),
    }


def test_pt1_copy_uses_one_admission_result_per_source_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_path = tmp_path / "single-admission-source.sqlite"
    target_path = tmp_path / "single-admission-target.sqlite"
    key = _freeze_gate_key()
    PT0DeterminismStore("capture", db_path=source_path)._store(
        "freeze_gate_curve",
        key,
        _valid_test_gate_payload(),
        law_disclosures=[],
    )
    PT1PersistentEquilibriumStore(target_path)
    key_hash = _key_hash(key)
    original_admission = rrd._admit_stored_row
    admissions = 0

    def count_admission(row, **kwargs):
        nonlocal admissions
        if row.get("key_hash") == key_hash:
            admissions += 1
        return original_admission(row, **kwargs)

    monkeypatch.setattr(rrd, "_admit_stored_row", count_admission)
    result = rrd._copy_pt1_equilibrium_rows(
        (source_path,),
        target_path,
        require_capture_epoch_match=False,
    )

    assert result["inserted_rows"] == 1
    assert admissions == 1


def test_pt1_capture_rejects_unproven_primary_with_admitted_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator import engine_binding_admission as admission
    from simulator.engine_binding_admission import GateCurveEvidence

    db_path = tmp_path / "unproven-gate-producer.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim._liquid_fraction_provider = "magemin"
    register_synthetic_gate_curve_producer(sim)
    _select_car_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    curve = {
        "source": "gate_liquid_fraction:fallback:magemin-shadow",
        "solidus_T_C": 1200.0,
        "liquidus_T_C": 1600.0,
        "path": ((1200.0, 0.0), (1600.0, 1.0)),
    }

    selected_binding_evidence = admission.gate_curve_memo_evidence(
        sim,
        curve,
        include_selected_bindings=True,
    )
    assert selected_binding_evidence.eligible
    unproven_record = admission.write_gate_curve_memo_record(
        sim,
        curve,
        evidence=GateCurveEvidence("unproven", True),
        provider_outcome=rrd.GateCurveProviderOutcome.PRODUCED,
    )
    assert unproven_record["origin"]["producer_evidence"] == "unproven"
    assert not admission.gate_curve_memo_origin_matches(
        sim,
        curve,
        unproven_record["origin"],
        fresh_evidence=False,
    )
    assert not admission.gate_curve_memo_reuse_eligible(
        sim,
        curve,
        unproven_record["origin"],
        fresh_evidence=False,
        evidence=selected_binding_evidence,
    )
    sim._freeze_gate_liquid_fraction_cache = {
        **unproven_record,
        "law_disclosures": [],
    }

    capture.capture_gate_curve(
        sim,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        curve=curve,
        law_disclosures=[],
    )

    assert capture.capture_sequence == []
    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 0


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
        "path": ((1100.0, 0.0), (1600.0, 1.0)),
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


def test_production_gate_capture_replays_as_exact_pt1_hit(tmp_path: Path) -> None:
    db_path = tmp_path / "production-gate-capture-hit.db"
    curve = {
        "source": "unit-test:production-capture-hit",
        "solidus_T_C": 1100.0,
        "liquidus_T_C": 1600.0,
        "path": ((1100.0, 0.0), (1600.0, 1.0)),
    }
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture_sim = _build_pt0_sim(capture)
    capture_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(capture_sim)
    fO2_log = capture_sim._compute_intrinsic_melt_fO2()
    seed_gate_curve_memo_record(capture_sim, curve)
    capture.capture_gate_curve(
        capture_sim,
        fO2_log=fO2_log,
        curve=curve,
        law_disclosures=[],
    )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replay_sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(replay_sim)
    replayed_curve = replay.replay_gate_curve(
        replay_sim,
        fO2_log=replay_sim._compute_intrinsic_melt_fO2(),
    )

    assert replayed_curve == curve
    assert replay.hits == 1
    assert replay.last_cache_state == "cached_exact"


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


@pytest.mark.parametrize("persistent", (False, True))
def test_qualified_floor_keeps_provider_diagnostics_out_of_curve_identity(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _select_car_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    db_path = tmp_path / "qualified-floor-diagnostics.sqlite" if persistent else None
    store = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(store)
    monkeypatch.setattr(
        sim,
        "_dispatch_only",
        lambda intent, **_kwargs: IntentResult(
            intent=intent,
            status="out_of_domain",
            transition=None,
            diagnostic={"backend_status_reason": "silicate_window"},
        ),
    )
    curve = sim._melt_redox_liquidus_gate_curve()
    refusal = curve["gate_provider_refusal"]
    memo_record = sim._freeze_gate_curve_record()
    assert memo_record["curve"] == curve
    assert memo_record["provider_outcome"] is rrd.GateCurveProviderOutcome.STABLE_REFUSAL
    assert memo_record["provider_diagnostic"] == {
        "backend_status_reason": "silicate_window",
    }
    assert "outcome" not in refusal
    assert "provider_diagnostic" not in refusal

    key = _freeze_gate_key()
    store._store(
        "freeze_gate_curve",
        key,
        {"curve": rrd._curve_payload(curve)},
        law_disclosures=[],
    )
    if persistent:
        with sqlite3.connect(db_path) as conn:
            persisted_bytes = conn.execute(
                f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (_key_hash(key),),
            ).fetchone()[0]
        # Green PT-1 bytes for the qualified silicate_window floor refusal.
        # Per-attempt outcome and provider diagnostics belong on the memo
        # record, not inside the persisted curve identity.
        assert bytes(persisted_bytes) == (
            b'{"curve":{"gate_provider_refusal":{"authority":"extrapolated",'
            b'"certified_band":{"max_T_C":1630.0,"min_T_C":1200.0,'
            b'"sio2_wt_pct":[30.0,80.0],"source":"REF-001 Kress91 '
            b'1200-1630 C calibration band"},"provider":"magemin",'
            b'"qualification":"out_of_domain_kress91_floor_prediction",'
            b'"reason":"silicate_window","status":"out_of_domain",'
            b'"warnings":[]},"liquidus_T_C":1200.000001,"path":[{'
            b'"liquid_fraction":0.0,"temperature_C":1200.0},{'
            b'"liquid_fraction":1.0,"temperature_C":1200.000001}],'
            b'"solidus_T_C":1200.0,"source":"kress91_liquid_calibration_floor"}}'
        )


def test_gate_curve_memo_record_distinguishes_empty_from_absent_disclosures() -> None:
    from simulator.evaporation import EvaporationMixin

    curve = EvaporationMixin._kress91_floor_curve()
    unknown = rrd.gate_curve_memo_record(curve, None, (), "live")
    measured_empty = rrd.gate_curve_memo_record(
        curve,
        None,
        (),
        "live",
        law_disclosures=[],
    )

    assert "law_disclosures" not in unknown
    assert measured_empty["law_disclosures"] == []


def test_replayed_kress_floor_curve_publishes_exact_public_liquidus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from engines.builtin.metallothermic_step import (
        BuiltinMetallothermicStepProvider,
    )
    from simulator.evaporation import _KRESS91_FLOOR_OPEN_SIDE_C
    from simulator.evaporation import _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    from simulator.fe_redox import KRESS91_LIQUID_CALIBRATION_MIN_T_C

    floor_C = float(KRESS91_LIQUID_CALIBRATION_MIN_T_C)
    db_path = tmp_path / 'replayed-floor-publication.db'
    capture = PT0DeterminismStore('capture', db_path=db_path)
    sim = _build_pt0_sim(capture)
    monkeypatch.setattr(sim, '_dispatch_only', lambda intent, **kw: IntentResult(
        intent=intent, status='out_of_domain', transition=None,
        diagnostic={'backend_status_reason': 'silicate_window'},
    ))
    curve = sim._melt_redox_liquidus_gate_curve()
    expected_internal_liquidus = floor_C + _KRESS91_FLOOR_OPEN_SIDE_C
    assert curve['liquidus_T_C'] == expected_internal_liquidus
    seed_gate_curve_memo_record(sim, curve)
    capture.capture_gate_curve(
        sim,
        fO2_log=sim._current_melt_redox_fO2_log(),
        curve=curve,
    )

    replay = PT0DeterminismStore('replay', db_path=db_path)
    replay_sim = _build_pt0_sim(replay)
    replayed_curve = (
        replay_sim._establish_melt_redox_gate_authority_for_current_hour()
    )
    assert replay.hits == 1
    assert replayed_curve['liquidus_T_C'] == expected_internal_liquidus

    def margin(_metal, _oxide, temperature_C):
        return 1.0 if float(temperature_C) < 1181.5 else -1.0

    monkeypatch.setattr(
        BuiltinMetallothermicStepProvider,
        '_reduction_margin_kj_per_mol_o2',
        staticmethod(margin),
    )
    monkeypatch.setattr(
        replay_sim.campaign_mgr,
        'get_temp_target',
        lambda *_args: (1300.0, None),
    )
    replay_sim._recompute_staged_na_fe_hold_setpoint()
    published_curve = replay_sim._last_c3_na_hold_adjustment[
        'liquid_fraction_curve'
    ]
    assert published_curve == {
        'source': _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE,
        'solidus_T_C': floor_C,
        'liquidus_T_C': floor_C,
        'path': [(floor_C, 0.0), (floor_C, 1.0)],
    }

    domain = replay_sim.liquid_feo_domain_at(floor_C + 273.15)
    assert domain.liquidus_T_C == floor_C
    assert domain.below_liquidus is False
    snapshot = replay_sim._make_snapshot()
    assert snapshot.liquid_fraction_gate['redox']['liquidus_T_C'] == floor_C


def _store_raw_replay_payload(
    store: PT0DeterminismStore,
    artifact: str,
    key: dict,
    payload: dict,
    *,
    law_disclosures=(),
) -> None:
    key_bytes = rrd.canonical_json_bytes(key)
    payload_bytes = rrd._payload_integrity_bytes(payload)
    store.persistent_store.put(
        artifact=artifact,
        key=key,
        key_bytes=key_bytes,
        key_hash=rrd._sha256(key_bytes),
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=rrd._sha256(payload_bytes),
        law_disclosures=law_disclosures,
    )


def _store_unadmitted_test_payload(
    store: PT0DeterminismStore,
    artifact: str,
    key: dict,
    payload: dict,
    *,
    law_disclosures=(),
) -> None:
    store._store(
        artifact,
        key,
        payload,
        law_disclosures=law_disclosures,
    )


def _assert_corrupt_cache_row_misses_and_replaces(
    capture: PT0DeterminismStore,
    *,
    artifact: str,
    key: dict,
    corrupt_payload: dict,
    current_payload: dict,
    persistent: bool,
    db_path: Path | None,
    monkeypatch: pytest.MonkeyPatch,
    sim: Any = None,
) -> None:
    from simulator.vapour_rail import run_disclosure

    disclosure_calls: list[None] = []
    original_accept = run_disclosure.accept_stored_memo

    def record_disclosure(*args: Any, **kwargs: Any) -> Any:
        disclosure_calls.append(None)
        return original_accept(*args, **kwargs)

    monkeypatch.setattr(run_disclosure, "accept_stored_memo", record_disclosure)
    capture._store(artifact, key, current_payload, law_disclosures=[])
    if persistent:
        assert db_path is not None
        key_hash = rrd._sha256(canonical_json_bytes(key))
        payload_bytes = canonical_json_bytes(corrupt_payload)
        payload_hash = rrd._sha256(payload_bytes)
        # Install a malformed on-disk row directly. Calling the public put
        # helper here would correctly reject a different payload for an
        # already-admitted key, before the read-miss path is exercised.
        with sqlite3.connect(db_path) as connection:
            cursor = connection.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_bytes = ?, payload_sha256 = ? "
                "WHERE artifact = ? AND key_hash = ?",
                (payload_bytes, payload_hash, artifact, key_hash),
            )
            assert cursor.rowcount == 1
            stored = connection.execute(
                f"SELECT payload_bytes, payload_sha256 "
                f"FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE artifact = ? AND key_hash = ?",
                (artifact, key_hash),
            ).fetchone()
        assert stored == (payload_bytes, payload_hash)
    else:
        entry = capture._entries[_key_hash(key)]
        entry["payload"] = copy.deepcopy(corrupt_payload)
        entry["payload_hash"] = rrd._sha256(
            rrd._payload_integrity_bytes(corrupt_payload)
        )
    if persistent:
        assert _persistent_artifact_count(db_path, artifact) == 1
    else:
        assert rrd._payload_integrity_bytes(
            capture._entries[_key_hash(key)]["payload"]
        ) == rrd._payload_integrity_bytes(corrupt_payload)
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    with pytest.raises(PT0CacheMiss):
        replay._lookup(artifact, key, sim=sim)
    assert replay.hits == 0
    assert disclosure_calls == []

    capture._store(artifact, key, current_payload, law_disclosures=[])
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    assert replay._lookup(artifact, key, sim=sim) == current_payload
    assert replay.hits == 1


def _valid_test_gate_payload() -> dict[str, Any]:
    return {
        "curve": rrd._curve_payload(
            {
                "source": "gate_liquid_fraction",
                "solidus_T_C": 1200.0,
                "liquidus_T_C": 1300.0,
                "path": (
                    (1200.0, 0.0),
                    (1300.0, 1.0),
                ),
            }
        ),
    }


def test_pt0_gate_curve_codec_misses_floor_rows_without_magemin_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.vapour_rail import run_disclosure
    from simulator.evaporation import _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE

    db_path = tmp_path / 'markerless-gate-curve.db'
    store = PT0DeterminismStore('capture', db_path=db_path)
    key = _freeze_gate_key()
    assert 'gate_curve_codec_version' not in key
    assert rrd.PT0_GATE_CURVE_CODEC_VERSION == 3
    ordinary_curve = rrd._curve_payload({
        'source': 'gate_liquid_fraction',
        'solidus_T_C': 950.0,
        'liquidus_T_C': 1630.0,
        'path': (),
    })
    assert ordinary_curve['source'] != _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    markerless_payload = {
        'curve': {
            'source': 'gate_liquid_fraction:fallback:magemin-shadow',
            'solidus_T_C': 1200.0,
            'liquidus_T_C': 1200.000001,
            'path': [
                {'temperature_C': 1200.0, 'liquid_fraction': 0.0},
                {'temperature_C': 1200.000001, 'liquid_fraction': 1.0},
            ],
            'gate_provider_step_down': {
                'failed_providers': [],
                'realized_provider': 'magemin-shadow',
            },
        },
    }
    markerless_disclosure = {
        'law_id': 'markerless-test',
        'provenance': 'test',
        'authority': 'extrapolated',
        'certified_band_K': [1200.0, 1600.0],
        'anchor_gaps_dex': {},
        'closer': 'test',
        'certification_route': [],
        'evaluation_count': 1,
    }
    _store_raw_replay_payload(
        store,
        'freeze_gate_curve',
        key,
        markerless_payload,
        law_disclosures=[markerless_disclosure],
    )
    old_replay = PT0DeterminismStore('replay', db_path=db_path)
    with pytest.raises(PT0CacheMiss):
        old_replay._lookup('freeze_gate_curve', key)
    assert old_replay.hits == 0
    alternate_key = dict(key)
    alternate_pressure = float(key['controls']['pressure_bar']) + 0.01
    alternate_controls = dict(key['controls'])
    alternate_controls['pressure_bar'] = alternate_pressure
    alternate_key['controls'] = alternate_controls
    cache_key = key['freeze_gate_cache_key']._replace(
        pressure_bar=alternate_pressure,
    )
    alternate_key['freeze_gate_cache_key'] = cache_key
    valid_payload = {
        'curve': {
            'source': 'gate_liquid_fraction:fallback:magemin-shadow',
            'solidus_T_C': 1200.0,
            'liquidus_T_C': 1200.000001,
            'path': [
                {'temperature_C': 1200.0, 'liquid_fraction': 0.0},
                {'temperature_C': 1200.000001, 'liquid_fraction': 1.0},
            ],
            'gate_provider_step_down': {
                'failed_providers': [],
                'realized_provider': 'magemin-shadow',
                'magemin_sourced': True,
            },
        },
    }
    store._store(
        'freeze_gate_curve',
        alternate_key,
        valid_payload,
        law_disclosures=[],
    )

    replay = PT0DeterminismStore('replay', db_path=db_path)
    accepted = []
    original_accept = run_disclosure._accept_stored_gate_memo

    def record_accepted(entry, *, owner=None):
        accepted.append(entry)
        return original_accept(entry, owner=owner)

    monkeypatch.setattr(
        run_disclosure,
        "_accept_stored_gate_memo",
        record_accepted,
    )
    payload = replay._lookup_first_available(
        'freeze_gate_curve', (key, alternate_key),
    )
    assert payload == valid_payload
    assert replay.hits == 1
    assert len(accepted) == 1
    assert rrd.canonical_json_bytes(accepted[0]['key']) == (
        rrd.canonical_json_bytes(alternate_key)
    )
    assert replay._accepted_hit_disclosures == []
    assert rrd.canonical_json_bytes(replay.replay_sequence[-1]['key']) == (
        rrd.canonical_json_bytes(alternate_key)
    )

    store._store('freeze_gate_curve', key, valid_payload)
    recapture = PT0DeterminismStore('replay', db_path=db_path)
    assert recapture._lookup('freeze_gate_curve', key) == valid_payload
    assert recapture.hits == 1


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_markerless_gate_curve_row_is_a_miss_and_can_be_replaced(
    tmp_path: Path,
    persistent: bool,
) -> None:
    from simulator.evaporation import _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE

    db_path = tmp_path / "markerless-gate-row-recapture.sqlite" if persistent else None
    store = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    legacy_payload = {
        "curve": {
            "source": "gate_liquid_fraction",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1200.000001,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1200.000001, "liquid_fraction": 1.0},
            ],
        },
    }
    current_payload = {
        "curve": {
            **legacy_payload["curve"],
            "source": _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE,
        },
    }

    _store_unadmitted_test_payload(
        store,
        "freeze_gate_curve",
        key,
        legacy_payload,
        law_disclosures=[],
    )
    with pytest.raises(PT0CacheMiss):
        store._lookup("freeze_gate_curve", key)

    store._store(
        "freeze_gate_curve",
        key,
        current_payload,
        law_disclosures=[],
    )
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else store
    )

    assert replay._lookup("freeze_gate_curve", key) == current_payload


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    "bad_band",
    (None, [0.0, 100.0]),
    ids=("missing-band", "wrong-band"),
)
def test_extrapolated_gate_rows_that_miss_d447_are_replaceable(
    tmp_path: Path,
    persistent: bool,
    bad_band: list[float] | None,
) -> None:
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    db_path = (
        tmp_path / "extrapolated-gate-row-recapture.sqlite"
        if persistent
        else None
    )
    store = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(store)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim._liquid_fraction_provider = "magemin"
    register_synthetic_gate_curve_producer(sim)
    composition_wt_pct = {
        "SiO2": 80.001,
        "MgO": 10.0,
        "FeO": 9.999,
    }
    composition_mol = {
        species: amount
        / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        "process.cleaned_melt",
        composition_mol,
        source="r33 extrapolated cache admission regression",
        material_origin="feedstock",
    )
    sim.atom_ledger = ledger
    sim._chem_kernel = sim._build_chemistry_kernel()
    sim.inventory.inert_melt_components_kg.clear()
    sim._project_cleaned_melt_from_atom_ledger()
    key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=float(sim._current_melt_redox_fO2_log()),
        fe_redox_policy="intrinsic",
        provider_role="fallback",
    )
    identity = key["freeze_gate_cache_key"].magemin_domain_identity
    assert identity.silica_verdict == "extrapolated"
    assert identity.certified_band == (30.0, 80.0)
    stored_identity = rrd._magemin_identity_from_replay_key(
        rrd._json_ready(key)
    )
    assert stored_identity.matches(identity)

    stale_curve = {
        "source": "gate_liquid_fraction:fallback:magemin-shadow",
        "solidus_T_C": 1200.0,
        "liquidus_T_C": 1300.0,
        "path": [
            {"temperature_C": 1200.0, "liquid_fraction": 0.0},
            {"temperature_C": 1300.0, "liquid_fraction": 1.0},
        ],
        "is_liquidus_floor": False,
        "authority": "extrapolated",
        "gate_provider_step_down": {
            "failed_providers": [],
            "realized_provider": None,
            "magemin_sourced": True,
        },
    }
    if bad_band is not None:
        stale_curve["certified_band"] = {"sio2_wt_pct": bad_band}
    current_curve = {
        **stale_curve,
        "certified_band": {"sio2_wt_pct": [30.0, 80.0]},
    }
    _store_unadmitted_test_payload(
        store,
        "freeze_gate_curve",
        key,
        {"curve": stale_curve},
        law_disclosures=[],
    )
    miss = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else store
    )
    with pytest.raises(PT0CacheMiss):
        miss._lookup("freeze_gate_curve", key)

    store._store(
        "freeze_gate_curve",
        key,
        {"curve": current_curve},
        law_disclosures=[],
    )
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else store
    )
    assert replay._lookup("freeze_gate_curve", key) == {
        "curve": current_curve,
    }


def test_extrapolated_gate_admission_uses_query_identity_at_each_reader(
    tmp_path: Path,
) -> None:
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    sim = _build_pt0_sim(None)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim._liquid_fraction_provider = "magemin"
    register_synthetic_gate_curve_producer(sim)
    composition_wt_pct = {"SiO2": 80.001, "MgO": 10.0, "FeO": 9.999}
    composition_mol = {
        species: amount
        / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        "process.cleaned_melt",
        composition_mol,
        source="d447 PT-1 row-admission request key",
        material_origin="feedstock",
    )
    sim.atom_ledger = ledger
    sim._chem_kernel = sim._build_chemistry_kernel()
    sim.inventory.inert_melt_components_kg.clear()
    sim._project_cleaned_melt_from_atom_ledger()
    key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=float(sim._current_melt_redox_fO2_log()),
        fe_redox_policy="intrinsic",
        provider_role="fallback",
    )

    def payload_for(silica_bounds: list[float]) -> dict[str, Any]:
        return {
            "curve": {
                "source": "gate_liquid_fraction:fallback:magemin-shadow",
                "solidus_T_C": 1200.0,
                "liquidus_T_C": 1300.0,
                "path": [
                    {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                    {"temperature_C": 1300.0, "liquid_fraction": 1.0},
                ],
                "is_liquidus_floor": False,
                "authority": "extrapolated",
                "certified_band": {"sio2_wt_pct": silica_bounds},
            }
        }

    def row_for(
        payload: Mapping[str, Any],
        *,
        replay_key: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        key_bytes = canonical_json_bytes(
            key if replay_key is None else replay_key
        )
        payload_bytes = canonical_json_bytes(payload)
        key_hash = rrd._sha256(key_bytes)
        return {
            "artifact": "freeze_gate_curve",
            "key_hash": key_hash,
            "key_sha256": key_hash,
            "key_bytes": key_bytes,
            "payload_bytes": payload_bytes,
            "payload_sha256": rrd._sha256(payload_bytes),
            "payload_codec_version": rrd.PT0_GATE_CURVE_CODEC_VERSION,
        }

    stale_payload = payload_for([0.0, 100.0])
    valid_payload = payload_for([30.0, 80.0])
    assert not rrd._pt1_row_admission(row_for(stale_payload))
    assert rrd._pt1_row_admission(row_for(valid_payload))
    reversed_band_key = copy.deepcopy(rrd._json_ready(key))
    reversed_band_key["freeze_gate_cache_key"][7]["certified_band"] = [
        80.0,
        30.0,
    ]
    reversed_identity = rrd._magemin_identity_from_replay_key(reversed_band_key)
    assert reversed_identity is not None
    assert reversed_identity.silica_verdict == "extrapolated"
    assert reversed_identity.certified_band == (80.0, 30.0)
    assert not rrd._pt1_row_admission(
        row_for(
            payload_for([80.0, 30.0]),
            replay_key=reversed_band_key,
        )
    )

    store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "d447-query-identity-readers.sqlite",
    )
    store._store("freeze_gate_curve", key, valid_payload, law_disclosures=[])
    wrong_query_key = copy.deepcopy(rrd._json_ready(key))
    identity_payload = wrong_query_key["freeze_gate_cache_key"][7]
    identity_payload["certified_band"] = [31.0, 80.0]
    wrong_identity = rrd._magemin_identity_from_replay_key(wrong_query_key)
    assert wrong_identity is not None
    assert wrong_identity.silica_verdict == "extrapolated"
    assert wrong_identity.certified_band == (31.0, 80.0)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    assert canonical_physics_bucket_key_from_replay_key(
        wrong_query_key
    ) == bucket_key
    bucket_bytes = canonical_json_bytes(bucket_key)
    bucket_hash = rrd._sha256(bucket_bytes)

    assert store._entry_for_physics_bucket(
        "freeze_gate_curve",
        bucket_key,
        query_key=wrong_query_key,
    ) is None
    persistent = store.persistent_store
    assert persistent is not None
    assert persistent._get_by_physics_bucket(
        artifact="freeze_gate_curve",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=bucket_hash,
        query_key=wrong_query_key,
    ) is None
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    assert rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        wrong_query_key,
        rung_tag,
    ) == rung_key
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    assert persistent._get_by_physics_ladder_bucket(
        artifact="freeze_gate_curve",
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=rung_hash,
        query_key=wrong_query_key,
    ) is None
    assert persistent._list_interpolation_candidates(
        artifact="freeze_gate_curve",
        replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
        query_key=wrong_query_key,
    ) == []

    # The inverse mismatch also matters: an extrapolated row can be valid
    # for its stored identity and still be incompatible with an in-band query.
    stored_wrong_band_key = copy.deepcopy(rrd._json_ready(key))
    stored_identity_payload = stored_wrong_band_key[
        "freeze_gate_cache_key"
    ][7]
    stored_identity_payload["certified_band"] = [0.0, 100.0]
    in_band_query_key = copy.deepcopy(rrd._json_ready(key))
    in_band_identity_payload = in_band_query_key[
        "freeze_gate_cache_key"
    ][7]
    in_band_identity_payload["silica_verdict"] = "in_band"
    in_band_identity_payload["certified_band"] = None
    stored_identity = rrd._magemin_identity_from_replay_key(
        stored_wrong_band_key
    )
    in_band_identity = rrd._magemin_identity_from_replay_key(
        in_band_query_key
    )
    assert stored_identity is not None
    assert stored_identity.silica_verdict == "extrapolated"
    assert stored_identity.certified_band == (0.0, 100.0)
    assert in_band_identity is not None
    assert in_band_identity.silica_verdict == "in_band"
    assert in_band_identity.certified_band is None

    wrong_band_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "d447-stored-identity-readers.sqlite",
    )
    wrong_band_store._store(
        "freeze_gate_curve",
        stored_wrong_band_key,
        payload_for([0.0, 100.0]),
        law_disclosures=[],
    )
    stored_bucket_key = canonical_physics_bucket_key_from_replay_key(
        stored_wrong_band_key
    )
    in_band_bucket_key = canonical_physics_bucket_key_from_replay_key(
        in_band_query_key
    )
    assert stored_bucket_key == in_band_bucket_key
    stored_bucket_bytes = canonical_json_bytes(stored_bucket_key)
    stored_bucket_hash = rrd._sha256(stored_bucket_bytes)
    assert wrong_band_store._entry_for_physics_bucket(
        "freeze_gate_curve",
        stored_bucket_key,
        query_key=in_band_query_key,
    ) is None
    wrong_band_persistent = wrong_band_store.persistent_store
    assert wrong_band_persistent is not None
    assert wrong_band_persistent._get_by_physics_bucket(
        artifact="freeze_gate_curve",
        physics_bucket_key=in_band_bucket_key,
        physics_bucket_bytes=stored_bucket_bytes,
        physics_bucket_hash=stored_bucket_hash,
        query_key=in_band_query_key,
    ) is None
    stored_rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        stored_wrong_band_key,
        rung_tag,
    )
    in_band_rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        in_band_query_key,
        rung_tag,
    )
    assert stored_rung_key == in_band_rung_key
    stored_rung_hash = rrd._sha256(canonical_json_bytes(stored_rung_key))
    assert wrong_band_store._entry_for_physics_ladder_bucket(
        "freeze_gate_curve",
        rung_tag,
        in_band_rung_key,
        query_key=in_band_query_key,
    ) is None
    assert wrong_band_persistent._get_by_physics_ladder_bucket(
        artifact="freeze_gate_curve",
        rung_tag=rung_tag,
        rung_key=in_band_rung_key,
        rung_hash=stored_rung_hash,
        query_key=in_band_query_key,
    ) is None
    assert wrong_band_persistent._list_interpolation_candidates(
        artifact="freeze_gate_curve",
        replay_scope_sha256=rrd._replay_scope_hash(in_band_bucket_key),
        query_key=in_band_query_key,
    ) == []


def test_extrapolated_gate_admission_uses_query_identity_at_each_reader_with_complete_indexed_row(
    tmp_path: Path,
) -> None:
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    sim = _build_pt0_sim(None)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim._liquid_fraction_provider = "magemin"
    register_synthetic_gate_curve_producer(sim)
    composition_wt_pct = {"SiO2": 80.001, "MgO": 10.0, "FeO": 9.999}
    composition_mol = {
        species: amount
        / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        "process.cleaned_melt",
        composition_mol,
        source="d447 PT-1 row-admission request key",
        material_origin="feedstock",
    )
    sim.atom_ledger = ledger
    sim._chem_kernel = sim._build_chemistry_kernel()
    sim.inventory.inert_melt_components_kg.clear()
    sim._project_cleaned_melt_from_atom_ledger()
    key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=float(sim._current_melt_redox_fO2_log()),
        fe_redox_policy="intrinsic",
        provider_role="fallback",
    )

    def payload_for(silica_bounds: list[float]) -> dict[str, Any]:
        return {
            "curve": {
                "source": "gate_liquid_fraction:fallback:magemin-shadow",
                "solidus_T_C": 1200.0,
                "liquidus_T_C": 1300.0,
                "path": [
                    {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                    {"temperature_C": 1300.0, "liquid_fraction": 1.0},
                ],
                "is_liquidus_floor": False,
                "authority": "extrapolated",
                "certified_band": {"sio2_wt_pct": silica_bounds},
            }
        }

    def row_for(
        payload: Mapping[str, Any],
        *,
        replay_key: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        key_bytes = canonical_json_bytes(
            key if replay_key is None else replay_key
        )
        payload_bytes = canonical_json_bytes(payload)
        key_hash = rrd._sha256(key_bytes)
        selected_key = key if replay_key is None else replay_key
        bucket_key = canonical_physics_bucket_key_from_replay_key(selected_key)
        bucket_bytes = canonical_json_bytes(bucket_key)
        ladder_values = rrd._physics_ladder_values_from_replay_key(selected_key)
        row = {
            "artifact": "freeze_gate_curve",
            "store_schema_version": rrd.PT1_STORE_SCHEMA_VERSION,
            "request_schema_version": rrd.SCHEMA_VERSION,
            "key_hash": key_hash,
            "key_sha256": key_hash,
            "key_bytes": key_bytes,
            "payload_bytes": payload_bytes,
            "payload_sha256": rrd._sha256(payload_bytes),
            "payload_codec_version": rrd.PT0_GATE_CURVE_CODEC_VERSION,
            "code_version": rrd._code_version(),
            "corpus_version": None,
            "engine_version": None,
            "data_digests_json": "{}",
            "repair_notices_json": "[]",
            "physics_bucket_schema_version": rrd.PHYSICS_BUCKET_SCHEMA_VERSION,
            "physics_bucket_sha256": rrd._sha256(bucket_bytes),
            "replay_scope_sha256": rrd._replay_scope_hash(bucket_key),
            "physics_key_bytes": bucket_bytes,
            "created_at": "2026-11-27T00:00:00Z",
            "git_dirty": 0,
        }
        for rung_tag, values in ladder_values.items():
            row[rrd._physics_ladder_hash_column(rung_tag)] = values["sha256"]
            row[rrd._physics_ladder_distance_column(rung_tag)] = values["distance"]
        return row

    stale_payload = payload_for([0.0, 100.0])
    valid_payload = payload_for([30.0, 80.0])
    assert not rrd._pt1_row_admission(row_for(stale_payload))
    assert rrd._pt1_row_admission(row_for(valid_payload))
    reversed_band_key = copy.deepcopy(rrd._json_ready(key))
    reversed_band_key["freeze_gate_cache_key"][7]["certified_band"] = [
        80.0,
        30.0,
    ]
    reversed_identity = rrd._magemin_identity_from_replay_key(reversed_band_key)
    assert reversed_identity is not None
    assert reversed_identity.silica_verdict == "extrapolated"
    assert reversed_identity.certified_band == (80.0, 30.0)
    assert not rrd._pt1_row_admission(
        row_for(
            payload_for([80.0, 30.0]),
            replay_key=reversed_band_key,
        )
    )
    store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "d447-query-identity-readers.sqlite",
    )
    store._store("freeze_gate_curve", key, valid_payload, law_disclosures=[])
    wrong_query_key = copy.deepcopy(rrd._json_ready(key))
    identity_payload = wrong_query_key["freeze_gate_cache_key"][7]
    identity_payload["certified_band"] = [31.0, 80.0]
    wrong_identity = rrd._magemin_identity_from_replay_key(wrong_query_key)
    assert wrong_identity is not None
    assert wrong_identity.silica_verdict == "extrapolated"
    assert wrong_identity.certified_band == (31.0, 80.0)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    assert canonical_physics_bucket_key_from_replay_key(
        wrong_query_key
    ) == bucket_key
    bucket_bytes = canonical_json_bytes(bucket_key)
    bucket_hash = rrd._sha256(bucket_bytes)

    assert store._entry_for_physics_bucket(
        "freeze_gate_curve",
        bucket_key,
        query_key=wrong_query_key,
    ) is None
    persistent = store.persistent_store
    assert persistent is not None
    assert persistent._get_by_physics_bucket(
        artifact="freeze_gate_curve",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=bucket_hash,
        query_key=wrong_query_key,
    ) is None
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    assert rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        wrong_query_key,
        rung_tag,
    ) == rung_key
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    assert persistent._get_by_physics_ladder_bucket(
        artifact="freeze_gate_curve",
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=rung_hash,
        query_key=wrong_query_key,
    ) is None
    assert persistent._list_interpolation_candidates(
        artifact="freeze_gate_curve",
        replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
        query_key=wrong_query_key,
    ) == []

    # The inverse mismatch also matters: an extrapolated row can be valid
    # for its stored identity and still be incompatible with an in-band query.
    stored_wrong_band_key = copy.deepcopy(rrd._json_ready(key))
    stored_identity_payload = stored_wrong_band_key[
        "freeze_gate_cache_key"
    ][7]
    stored_identity_payload["certified_band"] = [0.0, 100.0]
    in_band_query_key = copy.deepcopy(rrd._json_ready(key))
    in_band_identity_payload = in_band_query_key[
        "freeze_gate_cache_key"
    ][7]
    in_band_identity_payload["silica_verdict"] = "in_band"
    in_band_identity_payload["certified_band"] = None
    stored_identity = rrd._magemin_identity_from_replay_key(
        stored_wrong_band_key
    )
    in_band_identity = rrd._magemin_identity_from_replay_key(
        in_band_query_key
    )
    assert stored_identity is not None
    assert stored_identity.silica_verdict == "extrapolated"
    assert stored_identity.certified_band == (0.0, 100.0)
    assert in_band_identity is not None
    assert in_band_identity.silica_verdict == "in_band"
    assert in_band_identity.certified_band is None

    wrong_band_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "d447-stored-identity-readers.sqlite",
    )
    wrong_band_store._store(
        "freeze_gate_curve",
        stored_wrong_band_key,
        payload_for([0.0, 100.0]),
        law_disclosures=[],
    )
    stored_bucket_key = canonical_physics_bucket_key_from_replay_key(
        stored_wrong_band_key
    )
    in_band_bucket_key = canonical_physics_bucket_key_from_replay_key(
        in_band_query_key
    )
    assert stored_bucket_key == in_band_bucket_key
    stored_bucket_bytes = canonical_json_bytes(stored_bucket_key)
    stored_bucket_hash = rrd._sha256(stored_bucket_bytes)
    assert wrong_band_store._entry_for_physics_bucket(
        "freeze_gate_curve",
        stored_bucket_key,
        query_key=in_band_query_key,
    ) is None
    wrong_band_persistent = wrong_band_store.persistent_store
    assert wrong_band_persistent is not None
    assert wrong_band_persistent._get_by_physics_bucket(
        artifact="freeze_gate_curve",
        physics_bucket_key=in_band_bucket_key,
        physics_bucket_bytes=stored_bucket_bytes,
        physics_bucket_hash=stored_bucket_hash,
        query_key=in_band_query_key,
    ) is None
    stored_rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        stored_wrong_band_key,
        rung_tag,
    )
    in_band_rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        in_band_query_key,
        rung_tag,
    )
    assert stored_rung_key == in_band_rung_key
    stored_rung_hash = rrd._sha256(canonical_json_bytes(stored_rung_key))
    assert wrong_band_store._entry_for_physics_ladder_bucket(
        "freeze_gate_curve",
        rung_tag,
        in_band_rung_key,
        query_key=in_band_query_key,
    ) is None
    assert wrong_band_persistent._get_by_physics_ladder_bucket(
        artifact="freeze_gate_curve",
        rung_tag=rung_tag,
        rung_key=in_band_rung_key,
        rung_hash=stored_rung_hash,
        query_key=in_band_query_key,
    ) is None
    assert wrong_band_persistent._list_interpolation_candidates(
        artifact="freeze_gate_curve",
        replay_scope_sha256=rrd._replay_scope_hash(in_band_bucket_key),
        query_key=in_band_query_key,
    ) == []


def test_legacy_magemin_gate_curve_replays_with_d447_feo_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    _select_car_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    composition_wt_pct = {
        "SiO2": 79.9,
        "MgO": 14.6,
        "MnO": 0.5,
        "FeO": 5.0,
    }
    db_path = tmp_path / "legacy-magemin-domain-curve.sqlite"

    def configure_sim(store):
        sim = _build_pt0_sim(store)
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        sim._liquid_fraction_provider = "magemin"
        register_synthetic_gate_curve_producer(sim)
        composition_mol = {
            species: amount
            / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            "process.cleaned_melt",
            composition_mol,
            source="r47 markerless MAGEMin step-down replay regression",
            material_origin="feedstock",
        )
        sim.atom_ledger = ledger
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim.inventory.inert_melt_components_kg.clear()
        sim._project_cleaned_melt_from_atom_ledger()
        _install_magemin_subprocess_gate(sim, monkeypatch)
        alpha_provider = sim._chem_registry.gate_provider_order[1]
        monkeypatch.setattr(alpha_provider, "_ensure_backend", lambda: None)
        return sim

    live_sim = configure_sim(PT0DeterminismStore("capture"))
    live_curve = live_sim._freeze_gate_curve_record()["curve"]
    assert live_curve["authority"] == "extrapolated"
    assert live_curve["certified_band"] == {
        "sio2_wt_pct": [30.0, 80.0],
    }
    from simulator.evaporation import _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE

    assert live_curve["source"] != _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    assert live_curve["gate_provider_step_down"]["magemin_sourced"] is True

    fO2_log = float(live_sim._current_melt_redox_fO2_log())
    key = canonical_replay_key(
        live_sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=fO2_log,
        fe_redox_policy="intrinsic",
        provider_role="fallback",
    )
    payload = {"curve": rrd._curve_payload(live_curve)}
    store = PT0DeterminismStore("capture", db_path=db_path)
    legacy_payload = copy.deepcopy(payload)
    legacy_curve = legacy_payload["curve"]
    legacy_curve["gate_provider_step_down"].pop("magemin_sourced")
    _store_unadmitted_test_payload(
        store,
        "freeze_gate_curve",
        key,
        legacy_payload,
        law_disclosures=[],
    )

    legacy_replay = PT0DeterminismStore("replay", db_path=db_path)
    with pytest.raises(PT0CacheMiss):
        legacy_replay._lookup("freeze_gate_curve", key)

    store._store(
        "freeze_gate_curve",
        key,
        payload,
        law_disclosures=[],
    )
    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim = configure_sim(replay)
    curve = replay_sim._establish_melt_redox_gate_authority_for_current_hour()
    assert curve["authority"] == "extrapolated"
    assert replay.last_cache_state == "cached_exact"

    activity = replay_sim._native_fe_saturation_state(
        composition_wt_pct,
        fe3_over_sigma_fe=0.1,
        T_K=1800.0 + 273.15,
        pressure_bar=float(replay_sim.melt.p_total_mbar) / 1000.0,
        fO2_log=float(replay_sim._current_melt_redox_fO2_log()),
    )
    identity_notice = next(
        notice
        for notice in activity["notices"]
        if notice.get("kind") == "magemin_domain_identity"
    )
    assert identity_notice["authority"] == "extrapolated"
    assert identity_notice["certified_band"] == {
        "sio2_wt_pct": [30.0, 80.0],
    }


def test_projected_magemin_step_down_replay_keeps_d447_feo_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    _select_car_synthetic_gate_curve_binding(tmp_path, monkeypatch)
    composition_wt_pct = {
        "SiO2": 79.9,
        "MgO": 14.6,
        "MnO": 0.5,
        "FeO": 5.0,
    }
    db_path = tmp_path / "projected-magemin-step-down.sqlite"

    def configure_sim(store):
        sim = _build_pt0_sim(store)
        sim.start_campaign(CampaignPhase.C2A_STAGED)
        sim._liquid_fraction_provider = "magemin"
        register_synthetic_gate_curve_producer(sim)
        composition_mol = {
            species: amount
            / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            "process.cleaned_melt",
            composition_mol,
            source="r33 projected MAGEMin step-down replay regression",
            material_origin="feedstock",
        )
        sim.atom_ledger = ledger
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim.inventory.inert_melt_components_kg.clear()
        sim._project_cleaned_melt_from_atom_ledger()
        trace = _install_magemin_subprocess_gate(sim, monkeypatch)
        alpha_provider = sim._chem_registry.gate_provider_order[1]
        monkeypatch.setattr(alpha_provider, "_ensure_backend", lambda: None)
        return sim, trace

    live_store = PT0DeterminismStore("capture")
    live_sim, trace = configure_sim(live_store)
    live_curve = live_sim._establish_melt_redox_gate_authority_for_current_hour()
    assert trace["provider_diagnostics"][0]["backend_status"] == "out_of_domain"
    assert (
        trace["provider_diagnostics"][0]["backend_diagnostics"][
            "projected_liquidus_status"
        ]
        == "ok"
    )
    assert live_curve["authority"] == "extrapolated"
    assert live_curve["certified_band"] == {
        "sio2_wt_pct": [30.0, 80.0],
    }
    step_down = live_curve["gate_provider_step_down"]
    assert len(step_down["failed_providers"]) == 2
    assert step_down["failed_providers"][0]["status"] == "out_of_domain"
    assert step_down["failed_providers"][1]["status"] != "ok"
    assert step_down["realized_provider"] is None
    assert step_down["magemin_sourced"] is True

    key = canonical_replay_key(
        live_sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=float(live_sim._current_melt_redox_fO2_log()),
        fe_redox_policy="intrinsic",
        provider_role="fallback",
    )
    payload = {"curve": rrd._curve_payload(live_curve)}
    key_hash = rrd._sha256(rrd.canonical_json_bytes(key))
    captured_entry = live_store._entries[key_hash]
    assert captured_entry["payload"] == payload
    store = PT0DeterminismStore("capture", db_path=db_path)
    legacy_payload = copy.deepcopy(captured_entry["payload"])
    legacy_step_down = legacy_payload["curve"]["gate_provider_step_down"]
    assert legacy_step_down["realized_provider"] is None
    legacy_step_down.pop("magemin_sourced")
    _store_unadmitted_test_payload(
        store,
        "freeze_gate_curve",
        key,
        legacy_payload,
        law_disclosures=[],
    )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    with pytest.raises(PT0CacheMiss):
        replay._lookup("freeze_gate_curve", key)
    assert replay.hits == 0

    store._store(
        "freeze_gate_curve",
        key,
        payload,
        law_disclosures=[],
    )
    replay = PT0DeterminismStore("replay", db_path=db_path)
    replay_sim, _replay_trace = configure_sim(replay)
    curve = replay_sim._establish_melt_redox_gate_authority_for_current_hour()
    assert curve["authority"] == "extrapolated"
    assert replay.last_cache_state == "cached_exact"

    activity = replay_sim._native_fe_saturation_state(
        composition_wt_pct,
        fe3_over_sigma_fe=0.1,
        T_K=1800.0 + 273.15,
        pressure_bar=float(replay_sim.melt.p_total_mbar) / 1000.0,
        fO2_log=float(replay_sim._current_melt_redox_fO2_log()),
    )
    identity_notice = next(
        notice
        for notice in activity["notices"]
        if notice.get("kind") == "magemin_domain_identity"
    )
    assert identity_notice["authority"] == "extrapolated"
    assert identity_notice["certified_band"] == {
        "sio2_wt_pct": [30.0, 80.0],
    }


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_decoder_unreadable_gate_row_misses_before_hit_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = tmp_path / "unreadable-gate-row.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    current_payload = {
        "curve": {
            "source": "gate_liquid_fraction",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1300.0,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1300.0, "liquid_fraction": 1.0},
            ],
            "is_liquidus_floor": False,
        },
    }
    unreadable_payload = copy.deepcopy(current_payload)
    unreadable_payload["curve"].pop("liquidus_T_C")
    _store_unadmitted_test_payload(
        capture,
        "freeze_gate_curve",
        key,
        unreadable_payload,
        law_disclosures=[],
    )

    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    with pytest.raises(PT0CacheMiss):
        replay._lookup("freeze_gate_curve", key)
    assert replay.hits == 0

    capture._store(
        "freeze_gate_curve",
        key,
        current_payload,
        law_disclosures=[],
    )
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    assert replay._lookup("freeze_gate_curve", key) == current_payload


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_empty_gate_curve_path_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = tmp_path / "empty-gate-path.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    current_payload = {
        "curve": {
            "source": "gate_liquid_fraction",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1300.0,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1300.0, "liquid_fraction": 1.0},
            ],
            "is_liquidus_floor": False,
        },
    }
    empty_path_payload = copy.deepcopy(current_payload)
    empty_path_payload["curve"]["path"] = []
    _store_unadmitted_test_payload(
        capture,
        "freeze_gate_curve",
        key,
        empty_path_payload,
        law_disclosures=[],
    )

    with pytest.raises(PT0CacheMiss):
        capture._lookup("freeze_gate_curve", key)
    assert capture.hits == 0

    capture._store(
        "freeze_gate_curve",
        key,
        current_payload,
        law_disclosures=[],
    )
    replay = PT0DeterminismStore("replay", db_path=db_path) if persistent else capture
    assert replay._lookup("freeze_gate_curve", key) == current_payload


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_empty_gate_curve_capture_is_a_reader_miss_and_can_be_replaced(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = tmp_path / "empty-gate-capture.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    register_synthetic_gate_curve_producer(sim)
    curve = {
        "source": "unit-test:empty-measured-path",
        "solidus_T_C": 1200.0,
        "liquidus_T_C": 1300.0,
        "path": (),
    }
    seed_gate_curve_memo_record(sim, curve)

    capture.capture_gate_curve(
        sim,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        curve=curve,
        repair_notices=[],
        law_disclosures=[],
    )

    key = capture.capture_sequence[-1]["key"]
    assert capture.last_cache_state is None
    if persistent:
        assert capture._entries == {}
        assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 1
    else:
        assert capture._entries[_key_hash(key)]["payload"] == {
            "curve": rrd._curve_payload(curve)
        }
    assert capture._lookup_optional("freeze_gate_curve", key) is None
    notices = getattr(sim, rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE, None)
    assert isinstance(notices, list)
    assert len(notices) == 1
    assert notices[0]["kind"] == "reduced_real_cache_capture_readback_miss"

    replacement_curve = {**curve, "path": ((1200.0, 0.0), (1300.0, 1.0))}
    seed_gate_curve_memo_record(sim, replacement_curve)
    capture.capture_gate_curve(
        sim,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        curve=replacement_curve,
        repair_notices=[],
        law_disclosures=[],
    )
    key = capture.capture_sequence[-1]["key"]
    assert capture._lookup("freeze_gate_curve", key) == {
        "curve": rrd._curve_payload(replacement_curve)
    }
    assert capture.hits == 1
    if persistent:
        assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 1


def test_pt1_legacy_store_stamp_upgrade_preserves_reader_miss_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "legacy-stamp-empty-gate.sqlite"
    _capture, _sim, _curve, key, baseline = _capture_recursive_gate_row(
        db_path,
        persistent=True,
    )
    key_hash = _key_hash(key)
    invalid_payload = copy.deepcopy(baseline)
    invalid_payload["curve"]["path"] = []
    _write_pt1_payload_for_invariant(db_path, key_hash, invalid_payload)
    index_columns = (
        "physics_bucket_schema_version",
        "physics_bucket_sha256",
        "replay_scope_sha256",
        "physics_key_bytes",
        "physics_bucket_h40_sha256",
        "physics_bucket_h40_distance",
        "physics_bucket_h30_sha256",
        "physics_bucket_h30_distance",
        "physics_bucket_h40c_sha256",
        "physics_bucket_h40c_distance",
        "physics_bucket_h30c_sha256",
        "physics_bucket_h30c_distance",
    )
    index_select = ", ".join(index_columns)
    with sqlite3.connect(db_path) as conn:
        original_indexes = conn.execute(
            f"SELECT {index_select} FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET store_schema_version = ? "
            "WHERE key_hash = ?",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION, key_hash),
        )
        conn.execute(
            f"UPDATE {rrd.PT1_METADATA_TABLE} SET value = ? "
            "WHERE key = 'store_schema_version'",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )

    gate_calls: list[dict[str, Any]] = []
    original_gate = rrd._gate_row_for_write

    def record_gate_call(row):
        result = original_gate(row)
        gate_calls.append(result)
        return result

    monkeypatch.setattr(rrd, "_gate_row_for_write", record_gate_call)
    store = rrd.PT1PersistentEquilibriumStore(db_path)
    key_bytes = canonical_json_bytes(key)
    assert store.get(
        artifact="freeze_gate_curve",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is None
    assert gate_calls == []
    with sqlite3.connect(db_path) as conn:
        store_stamp, payload_bytes = conn.execute(
            f"SELECT store_schema_version, payload_bytes "
            f"FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        migrated_indexes = conn.execute(
            f"SELECT {index_select} FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert store_stamp == rrd.PT1_STORE_SCHEMA_VERSION
    assert migrated_indexes == original_indexes
    assert bytes(payload_bytes) == canonical_json_bytes(invalid_payload)


def test_pt1_write_gate_maps_nonfinite_caller_bucket_key_to_uncacheable_key(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "nonfinite-caller-bucket.sqlite"
    key = _freeze_gate_key()
    payload = _valid_test_gate_payload()
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    bucket_key = {"replay_scope": {"x": float("inf")}}
    noncanonical_bucket_bytes = b'{"replay_scope":{"x":Infinity}}'

    with pytest.raises(rrd.UncacheableKey):
        PT1PersistentEquilibriumStore(db_path).put(
            artifact="freeze_gate_curve",
            key=key,
            key_bytes=key_bytes,
            key_hash=rrd._sha256(key_bytes),
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=rrd._sha256(payload_bytes),
            physics_bucket_key=bucket_key,
            physics_bucket_bytes=noncanonical_bucket_bytes,
            physics_bucket_hash=rrd._sha256(noncanonical_bucket_bytes),
        )

    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 0


def test_pt1_write_gate_rejects_key_artifact_mismatch_before_insert(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "embedded-artifact-mismatch.sqlite"
    key = _freeze_gate_key()
    key["artifact"] = "equilibrium_post_record"
    payload = _valid_test_gate_payload()
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)

    with pytest.raises(rrd.UncacheableKey):
        PT1PersistentEquilibriumStore(db_path).put(
            artifact="freeze_gate_curve",
            key=key,
            key_bytes=key_bytes,
            key_hash=hashlib.sha256(key_bytes).hexdigest(),
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
        )

    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 0


def test_pt1_exact_write_and_lookup_treat_none_control_as_absent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "none-control-exact-hit.sqlite"
    key = _freeze_gate_key()
    key["controls"]["optional_control"] = None
    payload = _valid_test_gate_payload()
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    store = PT1PersistentEquilibriumStore(db_path)

    store.put(
        artifact="freeze_gate_curve",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )

    assert store.get(
        artifact="freeze_gate_curve",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is not None


def test_pt1_exact_reader_does_not_validate_source_provenance_columns(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "exact-read-source-metadata.sqlite"
    key = _freeze_gate_key()
    payload = _valid_test_gate_payload()
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = hashlib.sha256(key_bytes).hexdigest()
    store = PT1PersistentEquilibriumStore(db_path)
    store.put(
        artifact="freeze_gate_curve",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET created_at = 'not-a-timestamp', git_dirty = 2 "
            "WHERE key_hash = ?",
            (key_hash,),
        )

    assert store.get(
        artifact="freeze_gate_curve",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is not None


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_omitted_gate_curve_path_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "omitted-gate-path.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    current_payload = _valid_test_gate_payload()
    omitted_path_payload = copy.deepcopy(current_payload)
    omitted_path_payload["curve"].pop("path")

    _assert_corrupt_cache_row_misses_and_replaces(
        capture,
        artifact="freeze_gate_curve",
        key=key,
        corrupt_payload=omitted_path_payload,
        current_payload=current_payload,
        persistent=persistent,
        db_path=db_path,
        monkeypatch=monkeypatch,
    )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_fixture_style_gate_row_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "fixture-style-gate-row.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    current_payload = _valid_test_gate_payload()
    fixture_payload = {
        "curve": {
            "status": "ok",
            "tag": "fixture-only",
            "is_liquidus_floor": False,
        },
    }

    _assert_corrupt_cache_row_misses_and_replaces(
        capture,
        artifact="freeze_gate_curve",
        key=key,
        corrupt_payload=fixture_payload,
        current_payload=current_payload,
        persistent=persistent,
        db_path=db_path,
        monkeypatch=monkeypatch,
    )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_gate_codec_admission_uses_the_row_version(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = tmp_path / "gate-codec-current.sqlite" if persistent else None
    store = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    payload = {
        "curve": {
            "source": "gate_liquid_fraction",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1300.0,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1300.0, "liquid_fraction": 1.0},
            ],
            "is_liquidus_floor": False,
        },
    }
    store._store("freeze_gate_curve", key, payload, law_disclosures=[])
    key_hash = _key_hash(key)
    stored_entry = store._entries[key_hash]
    assert "payload_codec_version" not in stored_entry["payload"]
    assert stored_entry["payload_codec_version"] == rrd.PT0_GATE_CURVE_CODEC_VERSION
    if persistent:
        assert store.persistent_store is not None
        persisted_entry = store.persistent_store.get(
            artifact="freeze_gate_curve",
            key=key,
            key_bytes=canonical_json_bytes(key),
            key_hash=key_hash,
        )
        assert persisted_entry is not None
        assert persisted_entry["payload_codec_version"] == (
            rrd.PT0_GATE_CURVE_CODEC_VERSION
        )

    replay = PT0DeterminismStore("replay", db_path=db_path) if persistent else store

    decoded = replay._lookup_first_available(
        "freeze_gate_curve",
        (key,),
        return_decoded=True,
    )

    assert decoded["path"] == ((1200.0, 0.0), (1300.0, 1.0))
    assert replay.hits == 1


def _set_pt1_payload_codec_version(
    db_path: Path,
    key_hash: str,
    version: int | None,
) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = ? WHERE key_hash = ?",
            (version, key_hash),
        )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    "row_version",
    (None, rrd.PT0_GATE_CURVE_CODEC_VERSION - 1),
    ids=("missing", "old"),
)
def test_gate_codec_admission_rejects_and_replaces_a_stale_row_version(
    tmp_path: Path,
    persistent: bool,
    row_version: int | None,
) -> None:
    db_path = tmp_path / "gate-codec-stale.sqlite" if persistent else None
    store = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    current_payload = {
        "curve": {
            "source": "gate_liquid_fraction",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1300.0,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1300.0, "liquid_fraction": 1.0},
            ],
            "is_liquidus_floor": False,
        },
    }
    store._store("freeze_gate_curve", key, current_payload, law_disclosures=[])
    key_hash = _key_hash(key)
    store._entries[key_hash]["payload_codec_version"] = row_version
    if persistent:
        assert db_path is not None
        _set_pt1_payload_codec_version(db_path, key_hash, row_version)

    miss_store = (
        PT0DeterminismStore("replay", db_path=db_path) if persistent else store
    )
    with pytest.raises(PT0CacheMiss):
        miss_store._lookup("freeze_gate_curve", key)
    assert miss_store.hits == 0

    store._store("freeze_gate_curve", key, current_payload, law_disclosures=[])
    entry = store._entries[key_hash]
    assert entry["payload_codec_version"] == rrd.PT0_GATE_CURVE_CODEC_VERSION
    assert entry["payload"] == current_payload
    replay = PT0DeterminismStore("replay", db_path=db_path) if persistent else store
    assert replay._lookup("freeze_gate_curve", key) == current_payload
    assert replay.hits == 1


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_gate_codec_stale_row_with_different_payload_bytes_is_replaceable(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = tmp_path / "gate-codec-different-payload.sqlite" if persistent else None
    store = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    legacy_payload = {
        "curve": {
            "source": "gate_liquid_fraction",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1300.0,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1300.0, "liquid_fraction": 1.0},
            ],
            "is_liquidus_floor": False,
        },
    }
    current_payload = copy.deepcopy(legacy_payload)
    current_payload["curve"]["solidus_T_C"] = 1190.0
    current_payload["curve"]["path"][0]["temperature_C"] = 1190.0
    assert canonical_json_bytes(legacy_payload) != canonical_json_bytes(
        current_payload
    )
    store._store("freeze_gate_curve", key, legacy_payload, law_disclosures=[])
    key_hash = _key_hash(key)
    old_version = rrd.PT0_GATE_CURVE_CODEC_VERSION - 1
    store._entries[key_hash]["payload_codec_version"] = old_version
    if persistent:
        assert db_path is not None
        _set_pt1_payload_codec_version(db_path, key_hash, old_version)

    store._store("freeze_gate_curve", key, current_payload, law_disclosures=[])

    entry = store._entries[key_hash]
    assert entry["payload"] == current_payload
    assert entry["payload_codec_version"] == rrd.PT0_GATE_CURVE_CODEC_VERSION
    replay = PT0DeterminismStore("replay", db_path=db_path) if persistent else store
    assert replay._lookup("freeze_gate_curve", key) == current_payload
    assert replay.hits == 1


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    "row_version",
    (None, rrd.PT1_EQUILIBRIUM_PAYLOAD_CODEC_VERSION - 1),
    ids=("missing", "old"),
)
def test_equilibrium_codec_row_version_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
    row_version: int | None,
) -> None:
    db_path = tmp_path / "equilibrium-codec-stale.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    key = capture._equilibrium_key(sim)
    key_hash = _key_hash(key)
    entry = capture._entries[key_hash]
    current_payload = copy.deepcopy(entry["payload"])
    assert "payload_codec_version" not in current_payload
    assert entry["payload_codec_version"] == (
        rrd.PT1_EQUILIBRIUM_PAYLOAD_CODEC_VERSION
    )
    entry["payload_codec_version"] = row_version
    if persistent:
        assert db_path is not None
        _set_pt1_payload_codec_version(db_path, key_hash, row_version)

    miss_store = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    with pytest.raises(PT0CacheMiss):
        miss_store._lookup("equilibrium_post_record", key, sim=sim)
    assert miss_store.hits == 0

    capture.capture_equilibrium(sim, result)
    entry = capture._entries[key_hash]
    assert entry["payload_codec_version"] == (
        rrd.PT1_EQUILIBRIUM_PAYLOAD_CODEC_VERSION
    )
    assert entry["payload"] == current_payload
    if persistent:
        assert capture.persistent_store is not None
        persisted_entry = capture.persistent_store.get(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=canonical_json_bytes(key),
            key_hash=key_hash,
        )
        assert persisted_entry is not None
        assert persisted_entry["payload_codec_version"] == (
            rrd.PT1_EQUILIBRIUM_PAYLOAD_CODEC_VERSION
        )
    replay = PT0DeterminismStore("replay", db_path=db_path) if persistent else capture
    assert replay._lookup("equilibrium_post_record", key, sim=sim) == current_payload
    assert replay.hits == 1


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_current_equilibrium_capture_hits_after_admission(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = tmp_path / "current-equilibrium-hit.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    capture.capture_equilibrium(sim, result)
    key = capture._equilibrium_key(sim)
    current_payload = capture._entries[_key_hash(key)]["payload"]

    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    assert replay._lookup("equilibrium_post_record", key, sim=sim) == current_payload
    assert replay.hits == 1


def test_equilibrium_activity_standard_state_diagnostics_are_optional() -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record",
        sim,
        result,
    )
    last_diagnostic = payload["last_vapor_pressure_diagnostic"]
    last_diagnostic["activities"] = {"SiO": 1.0}
    last_diagnostic.pop("activities_standard_state", None)
    result_diagnostic = payload["equilibrium_result"]["diagnostics"]
    result_diagnostic["activities"] = {"SiO": 1.0}
    result_diagnostic["activities_standard_state"] = {
        "reference_pressure_bar": 1.0,
    }

    decoded = rrd._decode_payload_for_admission(
        "equilibrium_post_record",
        payload,
        payload_codec_version=rrd._payload_codec_version(
            "equilibrium_post_record"
        ),
        keys=(key,),
    )

    assert decoded is not None


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_unreadable_equilibrium_replay_side_row_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = tmp_path / "unreadable-equilibrium.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    unreadable_payload = copy.deepcopy(current_payload)
    unreadable_payload["last_vapor_pressure_diagnostic"] = 7
    _store_unadmitted_test_payload(
        capture,
        "equilibrium_post_record",
        key,
        unreadable_payload,
        law_disclosures=[],
    )

    with pytest.raises(PT0CacheMiss):
        capture._lookup("equilibrium_post_record", key)
    assert capture.hits == 0

    capture._store(
        "equilibrium_post_record",
        key,
        current_payload,
        law_disclosures=[],
    )
    replay = PT0DeterminismStore("replay", db_path=db_path) if persistent else capture
    assert replay._lookup("equilibrium_post_record", key) == current_payload


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    "bad_value",
    (7, None, {"SiO": 7}),
    ids=("scalar", "null", "non-mapping-species-value"),
)
def test_nested_equilibrium_vapor_provenance_must_be_a_mapping(
    tmp_path: Path,
    persistent: bool,
    bad_value: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "nested-equilibrium-provenance.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    corrupt_payload = copy.deepcopy(current_payload)
    corrupt_payload["last_vapor_pressure_diagnostic"][
        "vapor_pressure_numerator_provenance"
    ] = bad_value

    _assert_corrupt_cache_row_misses_and_replaces(
        capture,
        artifact="equilibrium_post_record",
        key=key,
        corrupt_payload=corrupt_payload,
        current_payload=current_payload,
        persistent=persistent,
        db_path=db_path,
        monkeypatch=monkeypatch,
        sim=sim,
    )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_nested_equilibrium_payload_shape_precedes_authority_identity(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = (
        tmp_path / "nested-shape-before-authority.sqlite" if persistent else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    corrupt_payload = copy.deepcopy(current_payload)
    corrupt_payload["last_vapor_pressure_diagnostic"][
        "vapor_pressure_numerator_provenance"
    ] = 7
    corrupt_payload["authority"]["schema"] = "invalid-authority-schema"

    _assert_corrupt_cache_row_misses_and_replaces(
        capture,
        artifact="equilibrium_post_record",
        key=key,
        corrupt_payload=corrupt_payload,
        current_payload=current_payload,
        persistent=persistent,
        db_path=db_path,
        monkeypatch=monkeypatch,
        sim=sim,
    )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_invalid_authority_schema_is_refused_before_payload_write(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = tmp_path / "invalid-authority-schema.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    current_payload["authority"]["schema"] = "invalid-authority-schema"

    with pytest.raises(
        rrd._ReducedRealAuthoritySchemaInvalid,
        match="reduced-real-authority-v1 metadata",
    ):
        capture._store(
            "equilibrium_post_record",
            key,
            current_payload,
            law_disclosures=[],
        )
    assert capture._entries == {}
    assert capture.capture_sequence == []
    if persistent:
        assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 0


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    ("field", "bad_value"),
    (
        ("vapor_pressures_Pa", 7),
        ("vapor_pressures_Pa", {"SiO": "not-a-number"}),
        ("vapor_pressures_Pa", {"SiO": "infinite"}),
        ("warnings", 7),
        ("warnings", ["valid warning", 7]),
    ),
)
def test_unreadable_equilibrium_result_field_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
    field: str,
    bad_value: Any,
) -> None:
    db_path = tmp_path / "unreadable-equilibrium-result.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    unreadable_payload = copy.deepcopy(current_payload)
    unreadable_payload["equilibrium_result"][field] = bad_value
    _store_unadmitted_test_payload(
        capture,
        "equilibrium_post_record",
        key,
        unreadable_payload,
        law_disclosures=[],
    )

    with pytest.raises(PT0CacheMiss):
        capture._lookup("equilibrium_post_record", key)
    assert capture.hits == 0

    capture._store(
        "equilibrium_post_record",
        key,
        current_payload,
        law_disclosures=[],
    )
    replay = PT0DeterminismStore("replay", db_path=db_path) if persistent else capture
    assert replay._lookup("equilibrium_post_record", key) == current_payload


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_encodable_unreadable_warning_payload_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = (
        tmp_path / "encodable-unreadable-warning.sqlite" if persistent else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    artifact = "equilibrium_post_record"
    current_payload = rrd.canonical_replay_output_projection(
        artifact,
        sim,
        result,
    )
    unreadable_payload = copy.deepcopy(current_payload)
    unreadable_payload["equilibrium_result"]["warnings"] = [{1: "warning"}]

    assert capture._store(
        artifact,
        key,
        unreadable_payload,
        law_disclosures=[],
    ) is True
    key_hash = _key_hash(key)
    if persistent:
        assert _persistent_artifact_count(db_path, artifact) == 1
        with sqlite3.connect(db_path) as conn:
            (payload_bytes,) = conn.execute(
                f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        stored_payload = json.loads(bytes(payload_bytes).decode("utf-8"))
        assert stored_payload["equilibrium_result"]["warnings"] == [
            {"1": "warning"}
        ]
    else:
        assert capture.entries[key_hash]["payload"] == unreadable_payload

    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    with pytest.raises(PT0CacheMiss):
        replay._lookup(artifact, key, sim=sim)
    assert replay.hits == 0

    assert capture._store(
        artifact,
        key,
        current_payload,
        law_disclosures=[],
    ) is False
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    assert replay._lookup(artifact, key, sim=sim) == current_payload
    assert replay.hits == 1


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_nonfinite_equilibrium_vapor_pressure_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = (
        tmp_path / "nonfinite-equilibrium-vapor-pressure.sqlite"
        if persistent
        else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    artifact = "equilibrium_post_record"
    current_payload = rrd.canonical_replay_output_projection(
        artifact,
        sim,
        result,
    )
    capture._store(artifact, key, current_payload, law_disclosures=[])

    corrupt_payload = copy.deepcopy(current_payload)
    corrupt_payload["equilibrium_result"]["vapor_pressures_Pa"]["SiO"] = float(
        "inf"
    )
    assert math.isinf(
        corrupt_payload["equilibrium_result"]["vapor_pressures_Pa"]["SiO"]
    )
    corrupt_payload_bytes = rrd._payload_integrity_bytes(corrupt_payload)
    corrupt_payload_hash = rrd._sha256(corrupt_payload_bytes)
    key_hash = _key_hash(key)
    memory_row = capture._entries[key_hash]
    memory_row["payload"] = copy.deepcopy(corrupt_payload)
    memory_row["payload_hash"] = corrupt_payload_hash
    if persistent:
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
                (
                    sqlite3.Binary(corrupt_payload_bytes),
                    corrupt_payload_hash,
                    key_hash,
                ),
            )
            (stored_payload_bytes, stored_payload_hash) = conn.execute(
                f"SELECT payload_bytes, payload_sha256 "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert bytes(stored_payload_bytes) == corrupt_payload_bytes
        assert stored_payload_hash == rrd._sha256(bytes(stored_payload_bytes))
    else:
        assert memory_row["payload_hash"] == rrd._sha256(
            rrd._payload_integrity_bytes(memory_row["payload"])
        )

    from simulator.vapour_rail import run_disclosure

    disclosure_calls: list[None] = []
    original_accept = run_disclosure.accept_stored_memo

    def record_disclosure(*args: Any, **kwargs: Any) -> Any:
        disclosure_calls.append(None)
        return original_accept(*args, **kwargs)

    monkeypatch.setattr(run_disclosure, "accept_stored_memo", record_disclosure)
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    with pytest.raises(PT0CacheMiss):
        replay._lookup(artifact, key, sim=sim)
    assert replay.hits == 0
    assert disclosure_calls == []

    capture._store(artifact, key, current_payload, law_disclosures=[])
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    assert replay._lookup(artifact, key, sim=sim) == current_payload
    assert replay.hits == 1


def test_epoch_seed_classifies_stale_invalid_authority_as_stale(
    tmp_path: Path,
) -> None:
    from scripts import epoch_grind

    base_db = tmp_path / "stale-invalid-authority-base.sqlite"
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    schema = epoch_grind.RecipeSchema()
    key.update(
        {
            "allowlist_version": "allowlist-old",
            "recipe_schema_version": schema.recipe_schema_version,
            "recipe_id": "stale-invalid-authority",
        }
    )
    artifact = "equilibrium_post_record"
    payload = rrd.canonical_replay_output_projection(artifact, sim, result)
    payload["authority"]["schema"] = "invalid-authority-schema"
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    key_hash = rrd._sha256(key_bytes)
    PT1PersistentEquilibriumStore(base_db).put(
        artifact=artifact,
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=rrd._sha256(payload_bytes),
        law_disclosures=[],
    )

    summary = epoch_grind.seed_job_cache(
        tmp_path / "stale-invalid-authority-shard.sqlite",
        base_db,
        point_sources=[{"point_id": key_hash, "source": "ladder_polish"}],
        job_id="stale-invalid-authority",
        expected_seed_epoch=epoch_grind._current_seed_epoch_identity(),
    )

    assert summary["seed_rows"] == 0
    assert summary["rejected_seed_rows"] == 1
    assert summary["rejected_seed_point_sources"][0]["rejected"] == (
        "stale_seed_epoch"
    )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    "field",
    (
        "vapor_pressures_Pa",
        "vapor_pressures_source",
        "warnings",
        "diagnostics",
        "phase_masses_kg",
        "liquid_composition_wt_pct",
        "activity_coefficients",
    ),
)
def test_missing_equilibrium_replay_field_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
    field: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "missing-equilibrium-field.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    corrupt_payload = copy.deepcopy(current_payload)
    corrupt_payload["equilibrium_result"].pop(field)

    _assert_corrupt_cache_row_misses_and_replaces(
        capture,
        artifact="equilibrium_post_record",
        key=key,
        corrupt_payload=corrupt_payload,
        current_payload=current_payload,
        persistent=persistent,
        db_path=db_path,
        monkeypatch=monkeypatch,
        sim=sim,
    )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    "field_path",
    (
        ("equilibrium_result", "temperature_C"),
        ("last_vapor_pressures_source",),
        ("last_vapor_pressure_diagnostic",),
    ),
    ids=(
        "temperature_C",
        "last_vapor_pressures_source",
        "last_vapor_pressure_diagnostic",
    ),
)
def test_missing_encoder_equilibrium_field_misses_and_is_replaceable(
    tmp_path: Path,
    persistent: bool,
    field_path: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "missing-encoder-equilibrium-field.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    corrupt_payload = copy.deepcopy(current_payload)
    parent = corrupt_payload
    for path_part in field_path[:-1]:
        parent = parent[path_part]
    parent.pop(field_path[-1])

    _assert_corrupt_cache_row_misses_and_replaces(
        capture,
        artifact="equilibrium_post_record",
        key=key,
        corrupt_payload=corrupt_payload,
        current_payload=current_payload,
        persistent=persistent,
        db_path=db_path,
        monkeypatch=monkeypatch,
        sim=sim,
    )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_equilibrium_vapor_provenance_rejects_wrong_consumer_field_types(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "bad-vapor-provenance-type.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    corrupt_payload = copy.deepcopy(current_payload)
    corrupt_payload["last_vapor_pressure_diagnostic"][
        "vapor_pressure_numerator_provenance"
    ] = {"Fe": {"pressure_rail": ["condensed_raoult_psat"]}}

    _assert_corrupt_cache_row_misses_and_replaces(
        capture,
        artifact="equilibrium_post_record",
        key=key,
        corrupt_payload=corrupt_payload,
        current_payload=current_payload,
        persistent=persistent,
        db_path=db_path,
        monkeypatch=monkeypatch,
        sim=sim,
    )


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_corrupt_repair_notices_raise_before_stale_codec_miss(
    tmp_path: Path,
    persistent: bool,
) -> None:
    db_path = (
        tmp_path / "corrupt-notices-stale-codec.sqlite"
        if persistent
        else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    artifact = "equilibrium_post_record"
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(artifact, sim, result)
    capture._store(artifact, key, payload, law_disclosures=[])
    key_hash = _key_hash(key)

    if persistent:
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET repair_notices_json = ?, payload_codec_version = ? "
                "WHERE key_hash = ?",
                ("{", -1, key_hash),
            )
        reader = PT0DeterminismStore("replay", db_path=db_path)
    else:
        capture._entries[key_hash]["repair_notices_json"] = "{"
        capture._entries[key_hash]["payload_codec_version"] = -1
        reader = capture

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="repair_notices_json is invalid JSON",
    ):
        reader._lookup(artifact, key, sim=sim)


@pytest.mark.parametrize("lookup_path", ("exact", "optional"))
def test_pt0_exact_and_optional_paths_check_codec_before_invalid_controls(
    tmp_path: Path,
    lookup_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "pt0-invalid-controls-corrupt-codec.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    artifact = "equilibrium_post_record"
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(artifact, sim, result)
    capture._store(artifact, key, payload, law_disclosures=[])

    original_key_hash = _key_hash(key)
    invalid_controls_key = {**key, "controls": None}
    key_bytes = canonical_json_bytes(invalid_controls_key)
    key_hash = rrd._sha256(key_bytes)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET key_hash = ?, key_sha256 = ?, key_bytes = ?, "
            "payload_codec_version = -1 WHERE key_hash = ?",
            (
                key_hash,
                key_hash,
                sqlite3.Binary(key_bytes),
                original_key_hash,
            ),
        )
        (
            stored_key_hash,
            stored_key_sha256,
            stored_key_bytes,
            payload_sha256,
            payload_bytes,
        ) = connection.execute(
            f"SELECT key_hash, key_sha256, key_bytes, payload_sha256, "
            f"payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert stored_key_hash == key_hash
    assert stored_key_sha256 == key_hash
    assert bytes(stored_key_bytes) == key_bytes
    assert payload_sha256 == rrd._sha256(bytes(payload_bytes))

    replay = PT0DeterminismStore("replay", db_path=db_path)
    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="payload codec stamp is unknown: -1",
    ):
        if lookup_path == "exact":
            replay._lookup(artifact, invalid_controls_key)
        else:
            monkeypatch.setattr(
                capture,
                "_equilibrium_key",
                lambda _sim: invalid_controls_key,
            )
            capture.cached_equilibrium(sim)


def test_optional_controls_none_exact_miss_returns_miss_without_bucket_key() -> None:
    key = _freeze_gate_key()
    key["controls"] = None
    assert isinstance(rrd._ladder_indexability(key), rrd.UncacheableKey)
    assert not rrd._pt1_exact_query_is_unindexable(key)

    store = PT0DeterminismStore("capture")
    store.last_cache_state = "cached_exact"
    assert store._lookup_optional("freeze_gate_curve", key) is None
    assert store.last_cache_state is None
    assert store.replay_sequence == []


@pytest.mark.parametrize(
    ("tier_ceiling", "miss_kind"),
    (
        ("cached_exact", "controls_none"),
        (None, "indexable"),
        ("cached_exact", "indexable"),
    ),
    ids=("certify-controls-none", "default-tier", "indexable-exact-tier"),
)
def test_optional_miss_clears_last_cache_state_after_hit(
    tier_ceiling: str | None,
    miss_kind: str,
) -> None:
    key = _freeze_gate_key()
    payload = _valid_test_gate_payload()
    store = PT0DeterminismStore("capture")
    store._store("freeze_gate_curve", key, payload, law_disclosures=[])

    assert store._lookup_optional("freeze_gate_curve", key) == payload
    assert store.last_cache_state == "cached_exact"
    if tier_ceiling is not None:
        store.cache_tier_ceiling = tier_ceiling
    else:
        assert store.cache_tier_ceiling == "cached_interpolated"

    miss_key = copy.deepcopy(key)
    if miss_kind == "controls_none":
        miss_key["controls"] = None
    else:
        miss_key["controls"]["log_fO2"] += 1.0
    assert not rrd._pt1_exact_query_is_unindexable(miss_key)
    assert store._lookup_optional("freeze_gate_curve", miss_key) is None
    assert store.last_cache_state is None


@pytest.mark.parametrize("lookup_path", ("exact", "optional"))
def test_pt0_exact_and_optional_lookup_refuse_corrupt_codec_stamp(
    tmp_path: Path,
    lookup_path: str,
) -> None:
    db_path = tmp_path / f"pt0-corrupt-codec-{lookup_path}.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    artifact = "equilibrium_post_record"
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(artifact, sim, result)
    capture._store(artifact, key, payload, law_disclosures=[])
    assert rrd._ladder_indexability(key) is None
    key_hash = _key_hash(key)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = -1 WHERE key_hash = ?",
            (key_hash,),
        )

    replay = PT0DeterminismStore("replay", db_path=db_path)
    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="payload codec stamp is unknown: -1",
    ):
        if lookup_path == "exact":
            replay._lookup(artifact, key)
        else:
            replay._lookup_optional(artifact, key)


def test_pt1_non_mapping_payload_misses_and_is_replaceable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.vapour_rail import run_disclosure

    db_path = tmp_path / "pt1-non-mapping-payload.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    current_payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    capture._store("equilibrium_post_record", key, current_payload, law_disclosures=[])
    key_hash = _key_hash(key)
    corrupt_bytes = b"[7]"
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (corrupt_bytes, rrd._sha256(corrupt_bytes), key_hash),
        )

    disclosure_calls: list[None] = []
    original_accept = run_disclosure.accept_stored_memo

    def record_disclosure(*args: Any, **kwargs: Any) -> Any:
        disclosure_calls.append(None)
        return original_accept(*args, **kwargs)

    monkeypatch.setattr(run_disclosure, "accept_stored_memo", record_disclosure)
    replay = PT0DeterminismStore("replay", db_path=db_path)
    with pytest.raises(PT0CacheMiss):
        replay._lookup("equilibrium_post_record", key, sim=sim)
    assert replay.hits == 0
    assert disclosure_calls == []

    capture._store("equilibrium_post_record", key, current_payload, law_disclosures=[])
    replay = PT0DeterminismStore("replay", db_path=db_path)
    assert replay._lookup("equilibrium_post_record", key, sim=sim) == current_payload
    assert replay.hits == 1


def test_strict_pt1_exact_read_misses_on_non_mapping_payload(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "strict-pt1-non-mapping-payload.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    artifact = "equilibrium_post_record"
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(artifact, sim, result)
    capture._store(artifact, key, payload, law_disclosures=[])
    key_bytes = canonical_json_bytes(key)
    key_hash = _key_hash(key)
    non_mapping_bytes = b"[7]"
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (non_mapping_bytes, rrd._sha256(non_mapping_bytes), key_hash),
        )

    strict_reader = PT1PersistentEquilibriumStore(
        db_path,
        strict_vapor_gate=True,
    )
    assert strict_reader.get(
        artifact=artifact,
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    ) is None


def test_equilibrium_replay_result_is_deep_copied_from_cached_payload() -> None:
    capture = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(capture)
    result.warnings = ["captured warning"]
    result.vapor_pressures_Pa = {"SiO": 2.5}
    key = capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    capture._store(
        "equilibrium_post_record",
        key,
        payload,
        law_disclosures=[],
    )
    entry = capture._entries[_key_hash(key)]
    stored_bytes = canonical_json_bytes(entry["payload"])

    first = capture._equilibrium_from_payload(
        sim,
        capture._lookup(
            "equilibrium_post_record",
            key,
            return_decoded=True,
        ),
    )
    first.warnings.append("caller mutation")
    first.vapor_pressures_Pa["SiO"] = 999.0

    assert canonical_json_bytes(entry["payload"]) == stored_bytes
    second = capture._equilibrium_from_payload(
        sim,
        capture._lookup(
            "equilibrium_post_record",
            key,
            return_decoded=True,
        ),
    )
    assert second.warnings == ["captured warning"]
    assert second.vapor_pressures_Pa == {"SiO": 2.5}
    assert canonical_json_bytes(entry["payload"]) == stored_bytes


@pytest.mark.parametrize("attached", (False, True), ids=("local", "attached"))
def test_pt1_stale_replacement_publishes_fresh_measured_disclosure(
    tmp_path: Path,
    attached: bool,
) -> None:
    from simulator.chemistry.ellingham_graph import (
        effective_equilibrium_pressure_Pa,
    )
    from simulator.vapour_rail.run_disclosure import disclosure_scope

    base_db_path = tmp_path / "stale-disclosure-replacement-base.sqlite"
    local_db_path = tmp_path / "stale-disclosure-replacement-local.sqlite"
    seed_capture = PT0DeterminismStore("capture", db_path=base_db_path)
    sim, result = _pt0_equilibrium_capture_context(seed_capture)
    key = seed_capture._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record", sim, result
    )
    stale_payload = copy.deepcopy(payload)
    stale_payload["last_vapor_pressure_diagnostic"] = 7
    _store_unadmitted_test_payload(
        seed_capture,
        "equilibrium_post_record",
        key,
        stale_payload,
        law_disclosures=[],
    )

    with disclosure_scope(inherit=False) as measured:
        effective_equilibrium_pressure_Pa(
            "FeO_association_gas",
            1800.0,
            1.0e-9,
            vapor_pressure_data=_load_yaml("vapor_pressures.yaml"),
        )
        fresh_disclosures = measured.snapshot()
    assert fresh_disclosures

    db_path = local_db_path if attached else base_db_path
    capture = PT0DeterminismStore(
        "capture",
        db_path=db_path,
        read_only_base_db_path=base_db_path if attached else None,
    )
    capture._store(
        "equilibrium_post_record",
        key,
        payload,
        law_disclosures=fresh_disclosures,
    )
    replay = PT0DeterminismStore(
        "replay",
        db_path=db_path,
        read_only_base_db_path=base_db_path if attached else None,
    )
    with disclosure_scope(inherit=False) as published:
        assert replay._lookup("equilibrium_post_record", key) == payload
        assert published.snapshot() == fresh_disclosures
    assert replay._accepted_hit_disclosures == list(fresh_disclosures)


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_in_band_legacy_step_down_without_source_marker_is_replaceable(
    tmp_path: Path,
    persistent: bool,
) -> None:
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.accounting.ledger import AtomLedger

    db_path = tmp_path / "in-band-step-down-row.sqlite" if persistent else None
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim._liquid_fraction_provider = "magemin"
    register_synthetic_gate_curve_producer(sim)
    composition_wt_pct = {
        "SiO2": 50.0,
        "MgO": 49.5,
        "MnO": 0.5,
    }
    composition_mol = {
        species: amount
        / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        "process.cleaned_melt",
        composition_mol,
        source="r34 in-band legacy step-down regression",
        material_origin="feedstock",
    )
    sim.atom_ledger = ledger
    sim._chem_kernel = sim._build_chemistry_kernel()
    sim.inventory.inert_melt_components_kg.clear()
    sim._project_cleaned_melt_from_atom_ledger()
    key = canonical_replay_key(
        sim,
        artifact="freeze_gate_curve",
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=float(sim._current_melt_redox_fO2_log()),
        fe_redox_policy="intrinsic",
        provider_role="fallback",
    )
    legacy_payload = {
        "curve": {
            "source": "gate_liquid_fraction:fallback:magemin-shadow",
            "solidus_T_C": 1200.0,
            "liquidus_T_C": 1300.0,
            "path": [
                {"temperature_C": 1200.0, "liquid_fraction": 0.0},
                {"temperature_C": 1300.0, "liquid_fraction": 1.0},
            ],
            "is_liquidus_floor": False,
            "gate_provider_step_down": {
                "failed_providers": [],
                "realized_provider": None,
            },
        },
    }
    current_payload = copy.deepcopy(legacy_payload)
    current_payload["curve"]["gate_provider_step_down"][
        "magemin_sourced"
    ] = True
    _store_unadmitted_test_payload(
        capture,
        "freeze_gate_curve",
        key,
        legacy_payload,
        law_disclosures=[],
    )

    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    with pytest.raises(PT0CacheMiss):
        replay._lookup("freeze_gate_curve", key)
    assert replay.hits == 0

    capture._store(
        "freeze_gate_curve",
        key,
        current_payload,
        law_disclosures=[],
    )
    replay = (
        PT0DeterminismStore("replay", db_path=db_path)
        if persistent
        else capture
    )
    assert replay._lookup("freeze_gate_curve", key) == current_payload


def test_pt1_old_equilibrium_notice_row_misses_and_recapture_is_stable(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / 'old-equilibrium-notice-row.db'
    capture = PT0DeterminismStore('capture', db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    notices = [{
        'kind': 'liquidus_unknown',
        'authority': 'unknown',
        'source': 'none:liquidus_gate_not_established',
    }]
    result.diagnostics = {
        'a_FeO_calphad': {
            'a_FeO_authoritative': 0.5,
            'notices': notices,
        },
    }
    new_key = capture._equilibrium_key(sim)
    assert 'equilibrium_payload_codec_version' not in new_key
    assert rrd.PT1_EQUILIBRIUM_PAYLOAD_CODEC_VERSION == 2
    old_payload = rrd.canonical_replay_output_projection(
        'equilibrium_post_record', sim, result,
    )
    assert 'payload_codec_version' not in old_payload
    old_payload['equilibrium_result']['diagnostics'][
        'a_FeO_calphad'
    ]['notices'] = notices
    _store_raw_replay_payload(
        capture,
        'equilibrium_post_record',
        new_key,
        old_payload,
    )

    replay = PT0DeterminismStore('replay', db_path=db_path)
    with pytest.raises(PT0CacheMiss):
        replay._lookup(
            'equilibrium_post_record',
            replay._equilibrium_key(sim),
            sim=sim,
        )
    assert replay.hits == 0

    capture.capture_equilibrium(sim, result)
    result.diagnostics['a_FeO_calphad']['notices'] = [{
        'kind': 'liquidus_unknown',
        'authority': 'unknown',
        'source': 'none:second-read-state',
    }]
    capture.capture_equilibrium(sim, result)
    assert len(capture._entries) == 1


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


def test_gate_capture_keeps_live_result_on_postwrite_policy_miss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "pt1-gate-readback-policy-miss.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim = _build_pt0_sim(capture)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    fO2_log = sim._compute_intrinsic_melt_fO2()
    curve = {
        "source": "unit-test",
        "status": "ok",
        "solidus_T_C": 1210.0,
        "liquidus_T_C": 1320.0,
        "path": ((1210.0, 0.0), (1320.0, 1.0)),
    }
    seed_gate_curve_memo_record(sim, curve)
    monkeypatch.setattr(capture.persistent_store, "get", lambda **_kwargs: None)
    live_fills_before = capture.live_fills

    capture.capture_gate_curve(sim, fO2_log=fO2_log, curve=curve)

    notices = getattr(sim, rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE)
    assert len(notices) == 1
    assert notices[0]["kind"] == "reduced_real_cache_capture_readback_miss"
    assert capture.last_cache_state is None
    assert sim._last_reduced_real_cache_state is None
    assert capture.capture_sequence[-1]["hash"] not in capture._entries
    assert capture.live_fills == live_fills_before
    assert _persistent_artifact_count(db_path, "freeze_gate_curve") == 1


def test_equilibrium_capture_keeps_live_result_on_postwrite_policy_miss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "pt1-equilibrium-readback-policy-miss.db"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    original_projection = rrd.canonical_replay_output_projection

    def omit_replay_diagnostic(artifact, projected_sim, projected_result):
        payload = original_projection(artifact, projected_sim, projected_result)
        if artifact == "equilibrium_post_record":
            payload.pop("last_vapor_pressure_diagnostic")
        return payload

    live_fills_before = capture.live_fills
    with monkeypatch.context() as patch:
        patch.setattr(
            rrd,
            "canonical_replay_output_projection",
            omit_replay_diagnostic,
        )
        capture.capture_equilibrium(sim, result)

    notices = getattr(sim, rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE)
    assert len(notices) == 1
    assert notices[0]["kind"] == "reduced_real_cache_capture_readback_miss"
    assert capture.last_cache_state is None
    assert sim._last_reduced_real_cache_state is None
    assert capture.capture_sequence[-1]["hash"] not in capture._entries
    assert capture.live_fills == live_fills_before
    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 1

    capture.capture_equilibrium(sim, result)
    key = capture._equilibrium_key(sim)
    assert capture._lookup("equilibrium_post_record", key) == original_projection(
        "equilibrium_post_record",
        sim,
        result,
    )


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
    assert replay._entries == capture._entries
    assert replay._entries is not capture._entries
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


def test_pt2_subnormal_write_through_query_runs_live_without_cache_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "pt2-subnormal-query.sqlite"
    store = PT0DeterminismStore("capture", db_path=db_path)
    provider = _CountingSilicateEquilibriumProvider()
    sim = _build_pt0_sim(store)

    class AlphaMELTSBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS

        def is_available(self) -> bool:
            return True

        def get_engine_version(self) -> str:
            return provider.engine_version

    sim.backend = AlphaMELTSBackend()
    sim.backend.equilibrate = lambda **_kwargs: pytest.fail(
        "authoritative silicate equilibrium bypassed its registered provider"
    )
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    make_key = store._equilibrium_key

    def uncacheable_query_key(owner):
        key = make_key(owner)
        key["controls"]["T_K"] = 5e-324
        return key

    monkeypatch.setattr(store, "_equilibrium_key", uncacheable_query_key)

    def fail_if_read():
        pytest.fail("uncacheable write-through query read the PT1 store")

    with monkeypatch.context() as patch:
        patch.setattr(store.persistent_store, "_connect", fail_if_read)
        result = sim._get_equilibrium()

    assert result.status == "ok"
    assert provider.calls == 1
    assert not any(
        entry.get("artifact") == "equilibrium_post_record"
        for entry in store._entries.values()
    )
    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 0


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


@pytest.mark.parametrize(
    ("index_kind", "distance_corruption"),
    (
        ("bucket", None),
        ("ladder", "missing"),
        ("ladder", "incorrect"),
    ),
    ids=("bucket-key-bytes", "ladder-distance-missing", "ladder-distance-wrong"),
)
def test_pt1_bucket_and_ladder_integrity_precedes_stale_codec_admission(
    tmp_path: Path,
    index_kind: str,
    distance_corruption: str | None,
) -> None:
    db_path = tmp_path / f"pt1-{index_kind}-{distance_corruption}.sqlite"
    capture = PT0DeterminismStore("capture", db_path=db_path)
    key = _freeze_gate_key()
    payload = _valid_test_gate_payload()
    capture._store("freeze_gate_curve", key, payload, law_disclosures=[])

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    bucket_hash = rrd._sha256(bucket_bytes)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    key_hash = _key_hash(key)

    with sqlite3.connect(db_path) as conn:
        if index_kind == "bucket":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_codec_version = ?, physics_key_bytes = ? "
                "WHERE key_hash = ?",
                (0, b"{}", key_hash),
            )
        else:
            distance_column = rrd._physics_ladder_distance_column(rung_tag)
            if distance_corruption == "missing":
                corrupted_distance = None
            else:
                corrupted_distance = (
                    rrd.physics_ladder_bucket_distance_from_replay_key(
                        key,
                        rung_tag,
                    )
                    + 0.01
                )
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                f"SET payload_codec_version = ?, {distance_column} = ? "
                "WHERE key_hash = ?",
                (0, corrupted_distance, key_hash),
            )

    persistent = PT1PersistentEquilibriumStore(db_path)
    with pytest.raises(PT1PersistentStoreCorrupt):
        if index_kind == "bucket":
            persistent._get_by_physics_bucket(
                artifact="freeze_gate_curve",
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=bucket_hash,
                query_key=key,
            )
        else:
            persistent._get_by_physics_ladder_bucket(
                artifact="freeze_gate_curve",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rung_hash,
                query_key=key,
            )


@pytest.mark.parametrize(
    ("reader", "corruption", "error_type"),
    (
        ("pt0_exact", "artifact", rrd.PT0CacheCollision),
        ("pt0_exact", "key_hash", rrd.PT0CacheCollision),
        ("pt0_exact", "key_bytes", rrd.PT0CacheCollision),
        ("pt0_bucket", "key_bytes", rrd.PT0CacheCollision),
        ("pt0_verify", "payload_checksum", rrd.PT0CacheCollision),
        ("pt0_replace", "artifact", rrd.PT0CacheCollision),
        ("pt1_exact", "artifact", PT1PersistentStoreCorrupt),
        ("pt1_exact", "key_hash", PT1PersistentStoreCorrupt),
        ("pt1_exact", "key_bytes", PT1PersistentStoreCorrupt),
        ("pt1_exact", "payload_checksum", PT1PersistentStoreCorrupt),
        ("pt1_bucket", "physics_key_bytes", PT1PersistentStoreCorrupt),
        ("pt0_ladder", "ladder_distance", PT1PersistentStoreCorrupt),
        ("pt1_ladder", "ladder_distance", PT1PersistentStoreCorrupt),
        ("pt0_interpolation", "replay_scope", PT1PersistentStoreCorrupt),
        (
            "pt1_interpolation_candidates",
            "replay_scope",
            PT1PersistentStoreCorrupt,
        ),
        ("pt1_row_decode", "payload_checksum", PT1PersistentStoreCorrupt),
        ("pt1_row_decode", "malformed_key_json", PT1PersistentStoreCorrupt),
        ("pt1_exact", "malformed_payload_json", PT1PersistentStoreCorrupt),
        ("pt1_exact", "noncanonical_payload_bytes", PT1PersistentStoreCorrupt),
        ("pt1_replace", "malformed_payload_json", PT1PersistentStoreCorrupt),
        ("pt1_replace", "key_hash", PT1PersistentStoreCorrupt),
        (
            "pt1_bucket",
            "compound_key_json_physics_key_bytes",
            PT1PersistentStoreCorrupt,
        ),
        (
            "pt1_ladder",
            "compound_key_json_ladder_distance",
            PT1PersistentStoreCorrupt,
        ),
        (
            "pt1_interpolation_candidates",
            "compound_replay_scope_malformed_payload_json",
            PT1PersistentStoreCorrupt,
        ),
    ),
    ids=(
        "pt0-exact-artifact",
        "pt0-exact-key-hash",
        "pt0-exact-key-bytes",
        "pt0-bucket-key-bytes",
        "pt0-verify-payload-checksum",
        "pt0-replace-artifact",
        "pt1-exact-artifact",
        "pt1-exact-key-hash",
        "pt1-exact-key-bytes",
        "pt1-exact-payload-checksum",
        "pt1-bucket-physics-key-bytes",
        "pt0-ladder-distance",
        "pt1-ladder-distance",
        "pt0-interpolation-replay-scope",
        "pt1-interpolation-replay-scope",
        "pt1-row-decode-payload-checksum",
        "pt1-row-decode-malformed-key-json",
        "pt1-exact-malformed-payload-json",
        "pt1-exact-noncanonical-payload-bytes",
        "pt1-replace-malformed-payload-json",
        "pt1-replace-key-hash",
        "pt1-bucket-key-json-before-physics-index",
        "pt1-ladder-key-json-before-distance",
        "pt1-interpolation-scope-before-payload-json",
    ),
)
def test_stale_codec_integrity_checks_precede_admission_for_every_reader(
    tmp_path: Path,
    reader: str,
    corruption: str,
    error_type: type[Exception],
) -> None:
    interpolation_reader = "interpolation" in reader
    persistent_reader = reader.startswith("pt1_") or reader in {
        "pt0_ladder",
        "pt0_interpolation",
    }
    db_path = tmp_path / f"{reader}-{corruption}.sqlite" if persistent_reader else None
    if interpolation_reader:
        assert db_path is not None
        artifact = "equilibrium_post_record"
        key = _c3a_ladder_key(
            "stored",
            feo_fraction=0.20,
            temperature_K=1490.0,
        )
        key["model"]["model"] = "other-binding"
        query_key = _c3a_ladder_key(
            "query",
            feo_fraction=0.20,
            temperature_K=1500.0,
        )
        _put_c3a_payload(db_path, key, "stored")
        capture = PT0DeterminismStore("replay", db_path=db_path)
        payload = None
    else:
        artifact = "freeze_gate_curve"
        key = _freeze_gate_key()
        query_key = key
        payload = _valid_test_gate_payload()
        capture = PT0DeterminismStore("capture", db_path=db_path)
        capture._store(artifact, key, payload, law_disclosures=[])

    key_hash = _key_hash(key)
    entry = capture._entries.get(key_hash)
    if entry is not None:
        entry["payload_codec_version"] = 0
    if persistent_reader:
        assert db_path is not None
        _set_pt1_payload_codec_version(db_path, key_hash, 0)

    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    if persistent_reader:
        assert db_path is not None
        if corruption == "malformed_key_json":
            malformed_key = sqlite3.Binary(b"{")
            corrupted_key_hash = rrd._sha256(bytes(malformed_key))
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET key_bytes = ?, key_hash = ?, key_sha256 = ? "
                    "WHERE key_hash = ?",
                    (
                        malformed_key,
                        corrupted_key_hash,
                        corrupted_key_hash,
                        key_hash,
                    ),
                )
            key_hash = corrupted_key_hash
        elif corruption == "malformed_payload_json":
            malformed_payload = sqlite3.Binary(b"{")
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
                    (
                        malformed_payload,
                        rrd._sha256(bytes(malformed_payload)),
                        key_hash,
                    ),
                )
        elif corruption == "noncanonical_payload_bytes":
            with sqlite3.connect(db_path) as conn:
                payload_bytes = bytes(
                    conn.execute(
                        f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
                        "WHERE key_hash = ?",
                        (key_hash,),
                    ).fetchone()[0]
                )
                noncanonical_payload = sqlite3.Binary(b" " + payload_bytes)
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
                    (
                        noncanonical_payload,
                        rrd._sha256(bytes(noncanonical_payload)),
                        key_hash,
                    ),
                )
        elif corruption == "compound_key_json_physics_key_bytes":
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET key_bytes = ?, physics_key_bytes = ? WHERE key_hash = ?",
                    (sqlite3.Binary(b"{"), sqlite3.Binary(b"{}"), key_hash),
                )
        elif corruption == "compound_key_json_ladder_distance":
            distance_column = rrd._physics_ladder_distance_column(rung_tag)
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    f"SET key_bytes = ?, {distance_column} = NULL "
                    "WHERE key_hash = ?",
                    (sqlite3.Binary(b"{"), key_hash),
                )
        elif corruption == "compound_replay_scope_malformed_payload_json":
            malformed_payload = sqlite3.Binary(b"{")
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET replay_scope_sha256 = ?, payload_bytes = ?, "
                    "payload_sha256 = ? WHERE key_hash = ?",
                    (
                        rrd._replay_scope_hash(
                            canonical_physics_bucket_key_from_replay_key(query_key)
                        ),
                        malformed_payload,
                        rrd._sha256(bytes(malformed_payload)),
                        key_hash,
                    ),
                )
        elif corruption in {"replay_scope", "ladder_distance"}:
            bad_value = (
                rrd._replay_scope_hash(
                    canonical_physics_bucket_key_from_replay_key(query_key)
                )
                if corruption == "replay_scope"
                else None
            )
            column = (
                "replay_scope_sha256"
                if corruption == "replay_scope"
                else rrd._physics_ladder_distance_column(rung_tag)
            )
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {column} = ? "
                    "WHERE key_hash = ?",
                    (bad_value, key_hash),
                )
        else:
            bad_value = {
                "artifact": "corrupt-artifact",
                "key_hash": "0" * 64,
                "key_bytes": sqlite3.Binary(b"{}"),
                "payload_checksum": "0" * 64,
                "physics_key_bytes": sqlite3.Binary(b"{}"),
            }[corruption]
            column = {
                "artifact": "artifact",
                "key_hash": "key_sha256",
                "key_bytes": "key_bytes",
                "payload_checksum": "payload_sha256",
                "physics_key_bytes": "physics_key_bytes",
                "ladder_distance": rrd._physics_ladder_distance_column(rung_tag),
                "replay_scope": "replay_scope_sha256",
            }[corruption]
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {column} = ? "
                    "WHERE key_hash = ?",
                    (bad_value, key_hash),
                )
    else:
        assert entry is not None
        entry_field, bad_value = {
            "artifact": ("artifact", "corrupt-artifact"),
            "key_hash": ("key_hash", "0" * 64),
            "key_bytes": ("key_bytes", "{}"),
            "payload_checksum": ("payload_hash", "0" * 64),
        }[corruption]
        entry[entry_field] = bad_value

    with pytest.raises(error_type) as raised:
        if reader == "pt0_exact":
            capture._lookup(artifact, key)
        elif reader == "pt0_bucket":
            capture._entry_for_physics_bucket(
                artifact,
                canonical_physics_bucket_key_from_replay_key(key),
            )
        elif reader == "pt0_verify":
            assert entry is not None
            capture._verify_entry(
                artifact,
                key,
                canonical_json_bytes(key),
                key_hash,
                entry,
            )
        elif reader == "pt0_replace":
            assert payload is not None
            capture._store(artifact, key, payload, law_disclosures=[])
        elif reader == "pt0_ladder":
            rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                key,
                rung_tag,
            )
            capture._entry_for_physics_ladder_bucket(
                artifact,
                rung_tag,
                rung_key,
                query_key=query_key,
            )
        elif reader == "pt0_interpolation":
            capture._lookup_interpolated(artifact, query_key)
        else:
            assert capture.persistent_store is not None
            persistent = capture.persistent_store
            if reader == "pt1_exact":
                persistent._get_with_decoded(
                    artifact=artifact,
                    key=key,
                    key_bytes=canonical_json_bytes(key),
                    key_hash=key_hash,
                )
            elif reader == "pt1_bucket":
                bucket_key = canonical_physics_bucket_key_from_replay_key(key)
                bucket_bytes = canonical_json_bytes(bucket_key)
                persistent._get_by_physics_bucket(
                    artifact=artifact,
                    physics_bucket_key=bucket_key,
                    physics_bucket_bytes=bucket_bytes,
                    physics_bucket_hash=rrd._sha256(bucket_bytes),
                    query_key=query_key,
                )
            elif reader == "pt1_ladder":
                rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                    key,
                    rung_tag,
                )
                persistent._get_by_physics_ladder_bucket(
                    artifact=artifact,
                    rung_tag=rung_tag,
                    rung_key=rung_key,
                    rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
                    query_key=query_key,
                )
            elif reader == "pt1_interpolation_candidates":
                persistent._list_interpolation_candidates(
                    artifact=artifact,
                    replay_scope_sha256=rrd._replay_scope_hash(
                        canonical_physics_bucket_key_from_replay_key(query_key)
                    ),
                    query_key=query_key,
                )
            elif reader == "pt1_row_decode":
                with persistent._connect() as conn:
                    row = persistent._fetch(conn, key_hash)
                    assert row is not None
                    persistent._entry_from_row(
                        row,
                        artifact=artifact,
                        key=key,
                        key_bytes=(
                            b"{"
                            if corruption == "malformed_key_json"
                            else canonical_json_bytes(key)
                        ),
                        key_hash=key_hash,
                        return_decoded=True,
                    )
            elif reader == "pt1_replace":
                assert payload is not None
                payload_bytes = canonical_json_bytes(payload)
                persistent.put(
                    artifact=artifact,
                    key=key,
                    key_bytes=canonical_json_bytes(key),
                    key_hash=key_hash,
                    payload=payload,
                    payload_bytes=payload_bytes,
                    payload_hash=rrd._sha256(payload_bytes),
                    law_disclosures=[],
                )
    assert type(raised.value) is error_type
    if corruption == "compound_key_json_physics_key_bytes":
        assert "key bytes hash mismatch" in str(raised.value)
    elif corruption == "compound_key_json_ladder_distance":
        assert "key bytes hash mismatch" in str(raised.value)
    elif corruption == "compound_replay_scope_malformed_payload_json":
        assert "invalid payload JSON bytes" in str(raised.value)


@pytest.mark.parametrize(
    ("reader", "corruption"),
    (
        ("exact", "payload-and-key"),
        ("bucket", "payload-and-key"),
        ("ladder", "payload-and-key"),
        ("interpolation", "payload-and-key"),
        ("epoch-seed", "payload-and-key"),
        ("rekey-preview", "key-only"),
        ("rekey-update", "key-only"),
        ("rekey-preview", "payload-only"),
        ("rekey-update", "payload-only"),
        ("rekey-preview", "payload-only-current-codec"),
        ("rekey-update", "payload-only-current-codec"),
    ),
)
def test_pt1_every_reader_uses_shared_admission_before_indexes(
    tmp_path: Path,
    reader: str,
    corruption: str,
) -> None:
    from scripts import epoch_grind, rekey_cache_engine_identity

    db_path = tmp_path / f"shared-admission-{reader}.sqlite"
    schema = epoch_grind.RecipeSchema()
    key = _c3a_ladder_key(
        "shared-admission",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key.update(
        {
            "allowlist_version": "allowlist-old",
            "recipe_schema_version": schema.recipe_schema_version,
            "recipe_id": "shared-admission-seed",
        }
    )
    artifact = "equilibrium_post_record"
    _put_c3a_payload(db_path, key, reader)
    key_hash = _key_hash(key)
    schema_stamp = (
        "pt1" if corruption == "payload-only" else rrd.PT1_STORE_SCHEMA_VERSION
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ? WHERE key_hash = ?",
            (schema_stamp, key_hash),
        )
        if corruption == "payload-and-key":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_sha256 = ?, physics_key_bytes = ? "
                "WHERE key_hash = ?",
                ("0" * 64, sqlite3.Binary(b"{}"), key_hash),
            )
        elif corruption == "key-only":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET key_bytes = ? WHERE key_hash = ?",
                (sqlite3.Binary(b"{}"), key_hash),
            )
        elif corruption == "payload-only":
            # Only an unstamped pre-codec row may carry opaque payload bytes.
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_sha256 = ?, payload_codec_version = NULL "
                "WHERE key_hash = ?",
                ("0" * 64, key_hash),
            )
        elif corruption == "payload-only-current-codec":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_sha256 = ? WHERE key_hash = ?",
                ("0" * 64, key_hash),
            )
        if reader.startswith("rekey-") and corruption == "payload-only":
            conn.execute(
                f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} DROP COLUMN git_dirty"
            )
        if reader == "epoch-seed":
            conn.execute(
                f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
                "ADD COLUMN unused_invalid_text TEXT"
            )
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET unused_invalid_text = CAST(X'80' AS TEXT) "
                "WHERE key_hash = ?",
                (key_hash,),
            )
        carried_payload_fields = None
        if corruption == "payload-only":
            payload_bytes, payload_sha256, repair_notices_json = conn.execute(
                f"SELECT payload_bytes, payload_sha256, repair_notices_json "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
            carried_payload_fields = (
                bytes(payload_bytes),
                payload_sha256,
                repair_notices_json,
            )

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    expected_payload_error = (
        "PT-1 row payload hash mismatch (payload_sha256, stored payload bytes): "
        f"{artifact}: {key_hash}"
    )

    def run_reader() -> Any:
        if reader == "exact":
            PT1PersistentEquilibriumStore(db_path)._get_with_decoded(
                artifact=artifact,
                key=key,
                key_bytes=canonical_json_bytes(key),
                key_hash=key_hash,
            )
        elif reader == "bucket":
            PT1PersistentEquilibriumStore(db_path)._get_by_physics_bucket(
                artifact=artifact,
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=rrd._sha256(bucket_bytes),
                query_key=key,
            )
        elif reader == "ladder":
            rung_bytes = canonical_json_bytes(rung_key)
            PT1PersistentEquilibriumStore(db_path)._get_by_physics_ladder_bucket(
                artifact=artifact,
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rrd._sha256(rung_bytes),
                query_key=key,
            )
        elif reader == "interpolation":
            PT1PersistentEquilibriumStore(db_path)._list_interpolation_candidates(
                artifact=artifact,
                replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
                query_key=key,
            )
        elif reader.startswith("rekey-"):
            return rekey_cache_engine_identity.rekey_cache(
                db_path,
                target_corpus_version=current_corpus_version(),
                dry_run=reader == "rekey-preview",
            )
        else:
            epoch_grind.seed_job_cache(
                tmp_path / "epoch-seed-shard.sqlite",
                db_path,
                point_sources=[
                    {"point_id": key_hash, "source": "ladder_polish"}
                ],
                job_id="shared-admission-seed",
                expected_seed_epoch=epoch_grind._current_seed_epoch_identity(),
            )

    if corruption == "payload-only":
        result = run_reader()
        assert result is not None
        assert result.rows_before == 1
        assert result.rows_updated == (0 if reader == "rekey-preview" else 1)
        with sqlite3.connect(db_path) as conn:
            stored_payload_fields = conn.execute(
                f"SELECT payload_bytes, payload_sha256, repair_notices_json "
                f"FROM {PT1_EQUILIBRIUM_TABLE}"
            ).fetchone()
        assert stored_payload_fields is not None
        assert (
            bytes(stored_payload_fields[0]),
            stored_payload_fields[1],
            stored_payload_fields[2],
        ) == carried_payload_fields
    else:
        expected_error = (
            "key bytes hash mismatch"
            if corruption == "key-only"
            else expected_payload_error
        )
        with pytest.raises(PT1PersistentStoreCorrupt) as raised:
            run_reader()
        if corruption == "key-only":
            assert expected_error in str(raised.value)
        else:
            assert str(raised.value) == expected_error


@pytest.mark.parametrize(
    ("defect", "reader"),
    [
        pytest.param(defect, reader, id=f"{reader}-{defect}")
        for defect in (
            "newer-codec-integer",
            "negative-codec-integer",
            "unknown-schema-stamp",
            "malformed-repair-notices-json",
            "malformed-law-disclosures-json",
            "noncanonical-key",
            "wrong-key-bytes-storage-type",
            "wrong-key-checksum-storage-type",
            "wrong-payload-checksum-storage-type",
            "missing-current-full-column",
        )
        for reader in (
            "exact",
            "bucket",
            "ladder",
            "interpolation",
            "rekey-preview",
            "rekey-update",
            "epoch-seed",
            "populate",
        )
    ]
    + [
        pytest.param(
            "missing-precodec-engine-version",
            reader,
            id=f"{reader}-missing-precodec-engine-version",
        )
        for reader in ("rekey-preview", "rekey-update")
    ]
    + [
        pytest.param(
            "missing-engine-version",
            reader,
            id=f"{reader}-missing-engine-version",
        )
        for reader in (
            "exact",
            "bucket",
            "ladder",
            "interpolation",
            "rekey-preview",
            "rekey-update",
            "epoch-seed",
            "populate",
        )
    ]
    + [
        pytest.param(
            "missing-interpolation-replay-scope",
            "interpolation",
            id="interpolation-missing-replay-scope",
        ),
        pytest.param(
            "missing-epoch-seed-key-hash",
            "epoch-seed",
            id="epoch-seed-missing-key-hash",
        ),
    ],
)
def test_pt1_structural_corruption_refuses_in_every_reader_before_staleness(
    tmp_path: Path,
    defect: str,
    reader: str,
) -> None:
    from scripts import epoch_grind, populate_reduced_real_cache
    from scripts import rekey_cache_engine_identity

    error_pattern = {
        "newer-codec-integer": "payload codec stamp is newer than this checkout",
        "negative-codec-integer": "payload codec stamp is unknown",
        "unknown-schema-stamp": "store schema version drift",
        "malformed-repair-notices-json": "repair_notices_json is invalid JSON",
        "noncanonical-key": "non-canonical request bytes",
        "wrong-key-bytes-storage-type": "invalid key bytes",
        "wrong-key-checksum-storage-type": (
            "invalid storage types: fields=key_sha256"
        ),
        "wrong-payload-checksum-storage-type": (
            "invalid storage types: fields=payload_sha256"
        ),
        "missing-current-full-column": "missing full admission columns: fields=.*git_dirty",
    }.get(defect)
    if defect == "missing-engine-version":
        error_pattern = "missing full admission columns: fields=.*engine_version"
    elif defect == "missing-precodec-engine-version":
        error_pattern = "compact rekey row is missing engine_version"
    elif defect == "missing-interpolation-replay-scope":
        error_pattern = "missing query columns: fields=replay_scope_sha256"
    elif defect == "missing-epoch-seed-key-hash":
        error_pattern = "missing query columns: fields=key_hash"
    # Rekey shares the structural validator, so missing engine columns retain
    # the same current and compact row diagnostics as admission.

    db_path = tmp_path / f"structural-{defect}-{reader}.sqlite"
    seed_schema = epoch_grind.RecipeSchema()
    key = _c3a_ladder_key(
        "structural-admission",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key.update(
        {
            "allowlist_version": "allowlist-old",
            "recipe_schema_version": seed_schema.recipe_schema_version,
            "recipe_id": "structural-admission-seed",
        }
    )
    artifact = "equilibrium_post_record"
    _put_c3a_payload(db_path, key, reader)
    key_hash = _key_hash(key)
    attached_path = tmp_path / f"structural-attached-{defect}-{reader}.sqlite"

    def drop_table_column(path: Path, column: str) -> None:
        with sqlite3.connect(path) as conn:
            columns = tuple(
                str(info[1])
                for info in conn.execute(
                    f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"
                )
            )
            assert column in columns
            projection = ", ".join(f'"{name}"' for name in columns if name != column)
            conn.execute(
                f"CREATE TABLE pt1_structural_rebuilt AS "
                f"SELECT {projection} FROM {PT1_EQUILIBRIUM_TABLE}"
            )
            conn.execute(f"DROP TABLE {PT1_EQUILIBRIUM_TABLE}")
            conn.execute(
                f"ALTER TABLE pt1_structural_rebuilt "
                f"RENAME TO {PT1_EQUILIBRIUM_TABLE}"
            )

    if defect == "malformed-law-disclosures-json" and reader == "populate":
        with sqlite3.connect(db_path) as conn:
            (stored_payload_bytes,) = conn.execute(
                f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
            payload = json.loads(bytes(stored_payload_bytes).decode("utf-8"))
            payload["last_vapor_pressures_source"] = {
                "Na": "builtin_authoritative"
            }
            payload_bytes = canonical_json_bytes(payload)
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
                (sqlite3.Binary(payload_bytes), rrd._sha256(payload_bytes), key_hash),
            )

    with sqlite3.connect(db_path) as conn:
        if defect == "newer-codec-integer":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_codec_version = 9999 WHERE key_hash = ?",
                (key_hash,),
            )
        elif defect == "negative-codec-integer":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_codec_version = -1 WHERE key_hash = ?",
                (key_hash,),
            )
        elif defect == "unknown-schema-stamp":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET store_schema_version = 'pt1-unknown' WHERE key_hash = ?",
                (key_hash,),
            )
        elif defect == "malformed-repair-notices-json":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET repair_notices_json = '[' WHERE key_hash = ?",
                (key_hash,),
            )
        elif defect == "malformed-law-disclosures-json":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET law_disclosures_json = '[' WHERE key_hash = ?",
                (key_hash,),
            )
        elif defect == "noncanonical-key":
            noncanonical_key_bytes = json.dumps(
                key,
                sort_keys=True,
                separators=(",", ": "),
            ).encode("utf-8")
            noncanonical_hash = rrd._sha256(noncanonical_key_bytes)
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET key_hash = ?, key_sha256 = ?, key_bytes = ? "
                "WHERE key_hash = ?",
                (
                    noncanonical_hash,
                    noncanonical_hash,
                    sqlite3.Binary(noncanonical_key_bytes),
                    key_hash,
                ),
            )
            key_hash = noncanonical_hash
        elif defect == "wrong-key-bytes-storage-type":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET key_bytes = CAST(key_bytes AS TEXT) WHERE key_hash = ?",
                (key_hash,),
            )
        elif defect == "wrong-key-checksum-storage-type":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET key_sha256 = CAST(key_sha256 AS BLOB) WHERE key_hash = ?",
                (key_hash,),
            )
        elif defect == "wrong-payload-checksum-storage-type":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_sha256 = CAST(payload_sha256 AS BLOB) "
                "WHERE key_hash = ?",
                (key_hash,),
            )
        elif defect == "missing-current-full-column":
            conn.execute(
                f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} DROP COLUMN git_dirty"
            )
        elif defect in {
            "missing-engine-version",
            "missing-precodec-engine-version",
        }:
            conn.execute(
                f"DROP INDEX IF EXISTS idx_{PT1_EQUILIBRIUM_TABLE}_engine_version"
            )
            if defect == "missing-precodec-engine-version":
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET payload_codec_version = NULL WHERE key_hash = ?",
                    (key_hash,),
                )

    if defect in {"missing-engine-version", "missing-precodec-engine-version"}:
        drop_table_column(db_path, "engine_version")
    elif defect == "missing-interpolation-replay-scope":
        _put_c3a_payload(attached_path, key, reader)
        drop_table_column(attached_path, "replay_scope_sha256")
    elif defect == "missing-epoch-seed-key-hash":
        drop_table_column(db_path, "key_hash")

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )

    def run_reader() -> Any:
        if reader == "exact":
            return PT1PersistentEquilibriumStore(db_path)._get_with_decoded(
                artifact=artifact,
                key=key,
                key_bytes=canonical_json_bytes(key),
                key_hash=key_hash,
            )
        if reader == "bucket":
            return PT1PersistentEquilibriumStore(db_path)._get_by_physics_bucket(
                artifact=artifact,
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=rrd._sha256(bucket_bytes),
                query_key=key,
            )
        if reader == "ladder":
            rung_bytes = canonical_json_bytes(rung_key)
            return PT1PersistentEquilibriumStore(
                db_path
            )._get_by_physics_ladder_bucket(
                artifact=artifact,
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rrd._sha256(rung_bytes),
                query_key=key,
            )
        if reader == "interpolation":
            store = (
                PT1PersistentEquilibriumStore(
                    db_path,
                    read_only_base_db_path=attached_path,
                )
                if defect == "missing-interpolation-replay-scope"
                else PT1PersistentEquilibriumStore(db_path)
            )
            return store._list_interpolation_candidates(
                artifact=artifact,
                replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
                query_key=key,
            )
        if reader.startswith("rekey-"):
            return rekey_cache_engine_identity.rekey_cache(
                db_path,
                target_corpus_version=current_corpus_version(),
                dry_run=reader == "rekey-preview",
            )
        if reader == "epoch-seed":
            return epoch_grind.seed_job_cache(
                tmp_path / "structural-epoch-seed.sqlite",
                db_path,
                point_sources=[
                    {"point_id": key_hash, "source": "ladder_polish"}
                ],
                job_id="structural-admission-seed",
                expected_seed_epoch=epoch_grind._current_seed_epoch_identity(),
            )
        row = populate_reduced_real_cache._cache_payload_rows(db_path)[0]
        return populate_reduced_real_cache._validated_cache_payload_row(row)

    if defect == "malformed-law-disclosures-json":
        result = run_reader()
        if reader == "exact":
            assert result is not None
            assert not rrd._disclosures_known(result[0])
        elif reader in {"bucket", "ladder"}:
            assert result is not None
            assert not rrd._disclosures_known(result)
        elif reader == "interpolation":
            assert result
            assert all(
                not rrd._disclosures_known(candidate)
                for candidate in result
            )
        assert not rrd._disclosures_known(
            {"law_disclosures": rrd._law_disclosures_from_json("[")}
        )
        with sqlite3.connect(db_path) as conn:
            (stored_disclosures,) = conn.execute(
                f"SELECT CAST(law_disclosures_json AS BLOB) "
                f"FROM {PT1_EQUILIBRIUM_TABLE}"
            ).fetchone()
        assert stored_disclosures == b"["
        return

    assert error_pattern is not None
    with pytest.raises(PT1PersistentStoreCorrupt, match=error_pattern) as raised:
        run_reader()
    assert type(raised.value) is PT1PersistentStoreCorrupt


def test_rekey_and_epoch_seed_select_shared_admission_columns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import epoch_grind, rekey_cache_engine_identity

    required_rekey_columns = {
        "key_hash",
        "artifact",
        "store_schema_version",
        "key_sha256",
        "key_bytes",
        "payload_codec_version",
        "engine_version",
        "payload_bytes",
        "payload_sha256",
        "repair_notices_json",
        "law_disclosures_json",
        "_law_disclosures_json_sqlite_type",
    }
    required_full_columns = {
        "key_hash",
        "artifact",
        "store_schema_version",
        "request_schema_version",
        "key_sha256",
        "payload_sha256",
        "code_version",
        "data_digests_json",
        "created_at",
        "key_bytes",
        "payload_bytes",
        "payload_codec_version",
        "corpus_version",
        "engine_version",
        "git_dirty",
        "repair_notices_json",
        "law_disclosures_json",
        "physics_bucket_schema_version",
        "physics_bucket_sha256",
        "replay_scope_sha256",
        "physics_key_bytes",
        "physics_bucket_h40_sha256",
        "physics_bucket_h40_distance",
        "physics_bucket_h30_sha256",
        "physics_bucket_h30_distance",
        "physics_bucket_h40c_sha256",
        "physics_bucket_h40c_distance",
        "physics_bucket_h30c_sha256",
        "physics_bucket_h30c_distance",
    }
    required_full_projection_columns = required_full_columns | {
        "_law_disclosures_json_sqlite_type",
    }
    schema = epoch_grind.RecipeSchema()

    rekey_key = _c3a_ladder_key(
        "admission-projection-rekey",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    rekey_key["allowlist_version"] = "allowlist-old"
    rekey_db = tmp_path / "admission-projection-rekey.sqlite"
    _put_c3a_payload(rekey_db, rekey_key, "admission-projection-rekey")
    rekey_rows: list[tuple[set[str], bool]] = []
    original_key_from_stored_row = (
        rekey_cache_engine_identity._key_from_stored_row
    )

    def record_rekey_projection(
        row: sqlite3.Row,
        *,
        current_layout: bool = False,
    ) -> dict[str, Any]:
        rekey_rows.append((set(row.keys()), current_layout))
        return original_key_from_stored_row(
            row,
            current_layout=current_layout,
        )

    monkeypatch.setattr(
        rekey_cache_engine_identity,
        "_key_from_stored_row",
        record_rekey_projection,
    )
    rekey_result = rekey_cache_engine_identity.rekey_cache(
        rekey_db,
        target_corpus_version=current_corpus_version(),
    )
    assert rekey_result.rows_updated == 1
    assert rekey_rows
    assert all(
        columns == required_full_projection_columns and current_layout
        for columns, current_layout in rekey_rows
    )

    legacy_rekey_key = _c3a_ladder_key(
        "admission-projection-legacy-rekey",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    legacy_rekey_db = tmp_path / "admission-projection-legacy-rekey.sqlite"
    _put_c3a_payload(
        legacy_rekey_db,
        legacy_rekey_key,
        "admission-projection-legacy-rekey",
    )
    with sqlite3.connect(legacy_rekey_db) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'pt1', payload_codec_version = NULL"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} DROP COLUMN git_dirty"
        )
    legacy_rekey_rows: list[tuple[set[str], bool]] = []

    def record_legacy_rekey_projection(
        row: sqlite3.Row,
        *,
        current_layout: bool = False,
    ) -> dict[str, Any]:
        legacy_rekey_rows.append((set(row.keys()), current_layout))
        return original_key_from_stored_row(
            row,
            current_layout=current_layout,
        )

    monkeypatch.setattr(
        rekey_cache_engine_identity,
        "_key_from_stored_row",
        record_legacy_rekey_projection,
    )
    legacy_rekey_result = rekey_cache_engine_identity.rekey_cache(
        legacy_rekey_db,
        target_corpus_version=current_corpus_version(),
    )
    assert legacy_rekey_result.rows_updated == 1
    assert legacy_rekey_rows
    assert all(
        columns == required_rekey_columns and not current_layout
        for columns, current_layout in legacy_rekey_rows
    )

    epoch_key = _c3a_ladder_key(
        "admission-projection-epoch",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    epoch_key.update(
        {
            "allowlist_version": schema.allowlist_version,
            "recipe_schema_version": schema.recipe_schema_version,
            "recipe_id": "admission-projection-epoch",
        }
    )
    epoch_db = tmp_path / "admission-projection-epoch.sqlite"
    _put_c3a_payload(epoch_db, epoch_key, "admission-projection-epoch")
    with sqlite3.connect(epoch_db) as conn:
        epoch_columns = {
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"
            )
        }
    assert required_full_columns <= epoch_columns

    epoch_rows: list[set[str]] = []
    original_admission = epoch_grind._admit_stored_row

    def record_epoch_projection(
        row: Mapping[str, Any],
        **kwargs: Any,
    ) -> Any:
        epoch_rows.append(set(row.keys()))
        return original_admission(row, **kwargs)

    monkeypatch.setattr(
        epoch_grind,
        "_admit_stored_row",
        record_epoch_projection,
    )
    epoch_grind.seed_job_cache(
        tmp_path / "admission-projection-shard.sqlite",
        epoch_db,
        point_sources=[
            {"point_id": _key_hash(epoch_key), "source": "ladder_polish"}
        ],
        job_id="admission-projection-epoch",
        expected_seed_epoch=epoch_grind._current_seed_epoch_identity(),
    )
    assert epoch_rows
    assert all(
        columns == required_full_projection_columns for columns in epoch_rows
    )


_PT1_LADDER_ORDER_TEST_RUNG = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]


def _pt1_ladder_defects(
    field: str,
    column: str,
    variants: tuple[tuple[str, Any, str], ...],
) -> tuple[tuple[str, str, Any, str], ...]:
    return tuple(
        (f"{field}:{variant}", column, value, expected_error)
        for variant, value, expected_error in variants
    )


_PT1_LADDER_ROW_DEFECT_GROUPS = (
    (
        "selected-rung-hash",
        _pt1_ladder_defects(
            "selected-rung-hash",
            rrd._physics_ladder_hash_column(_PT1_LADDER_ORDER_TEST_RUNG),
            (
                ("missing", None, "physics bucket hash mismatch"),
                ("invalid", "bad", "physics bucket hash mismatch"),
                ("finite-wrong", "0" * 64, "physics bucket hash mismatch"),
            ),
        ),
    ),
    (
        "replay-scope",
        _pt1_ladder_defects(
            "replay-scope",
            "replay_scope_sha256",
            (
                ("missing", None, "replay scope hash mismatch"),
                ("invalid", "bad", "replay scope hash mismatch"),
                ("finite-wrong", "0" * 64, "replay scope hash mismatch"),
            ),
        ),
    ),
    (
        "selected-rung-distance",
        _pt1_ladder_defects(
            "selected-rung-distance",
            rrd._physics_ladder_distance_column(_PT1_LADDER_ORDER_TEST_RUNG),
            (
                ("missing", None, "distance is missing"),
                ("invalid", "bad", "distance is invalid"),
                ("finite-wrong", -1.0, "distance mismatch"),
            ),
        ),
    ),
    (
        "key-bytes-decode",
        _pt1_ladder_defects(
            "key-bytes-decode",
            "key_bytes",
            (
                ("invalid-storage-type", -1, "invalid key bytes"),
                (
                    "invalid-json",
                    sqlite3.Binary(b"{"),
                    "invalid key JSON bytes",
                ),
            ),
        ),
    ),
    (
        "key-hash",
        _pt1_ladder_defects(
            "key-hash",
            "key_sha256",
            (
                ("invalid", "bad", "key hash mismatch"),
                ("finite-wrong", "0" * 64, "key hash mismatch"),
            ),
        ),
    ),
    (
        "key-bytes-hash",
        _pt1_ladder_defects(
            "key-bytes-hash",
            "key_bytes",
            (
                (
                    "finite-wrong",
                    "canonical-key-with-whitespace",
                    "key bytes hash mismatch",
                ),
            ),
        ),
    ),
    (
        "payload-checksum",
        _pt1_ladder_defects(
            "payload-checksum",
            "payload_sha256",
            (
                ("invalid", "bad", "payload hash mismatch"),
                ("finite-wrong", "0" * 64, "payload hash mismatch"),
            ),
        ),
    ),
    (
        "repair-notices",
        _pt1_ladder_defects(
            "repair-notices",
            "repair_notices_json",
            (
                ("invalid-json", "[", "repair_notices_json"),
                ("wrong-shape", "{}", "repair_notices_json"),
            ),
        ),
    ),
    (
        "provenance",
        _pt1_ladder_defects(
            "provenance",
            "created_at",
            (
                ("invalid-timestamp", "bad", "canonical/provenance mismatch"),
                ("invalid-short-timestamp", "123", "canonical/provenance mismatch"),
            ),
        ),
    ),
)
_PT1_LADDER_ROW_LOUDNESS_PAIRS = tuple(
    (earlier, later)
    for earlier_index, (_earlier_field, earlier_variants) in enumerate(
        _PT1_LADDER_ROW_DEFECT_GROUPS
    )
    for _later_field, later_variants in _PT1_LADDER_ROW_DEFECT_GROUPS[
        earlier_index + 1 :
    ]
    for earlier in earlier_variants
    for later in later_variants
    if earlier[1] != later[1]
)


def test_pt1_ladder_row_admission_keeps_paired_defects_loudly_typed(
    tmp_path: Path,
) -> None:
    """Defects in different stored columns remain loud when combined."""
    db_path = tmp_path / "ladder-order-matrix.sqlite"
    key = _freeze_gate_key()
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        "freeze_gate_curve",
        key,
        _valid_test_gate_payload(),
        law_disclosures=[],
    )
    key_hash = _key_hash(key)
    rung_tag = _PT1_LADDER_ORDER_TEST_RUNG
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    persistent = PT1PersistentEquilibriumStore(db_path)
    with persistent._connect() as conn:
        base_row = conn.execute(
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert base_row is not None
    columns = tuple(
        sorted(
            {
                column
                for _field, variants in _PT1_LADDER_ROW_DEFECT_GROUPS
                for _name, column, _value, _expected_error in variants
            }
        )
    )
    original_values = {column: base_row[column] for column in columns}
    reset_sql = ", ".join(f"{column} = ?" for column in columns)

    for first_defect, second_defect in _PT1_LADDER_ROW_LOUDNESS_PAIRS:
        assert first_defect[1] != second_defect[1]
        with persistent._connect() as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {reset_sql} "
                "WHERE key_hash = ?",
                (*(original_values[column] for column in columns), key_hash),
            )
            for defect in (first_defect, second_defect):
                _, column, value, _expected_error = defect
                if value == "canonical-key-with-whitespace":
                    value = sqlite3.Binary(
                        b" " + bytes(original_values["key_bytes"])
                    )
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {column} = ? "
                    "WHERE key_hash = ?",
                    (value, key_hash),
                )
            row = conn.execute(
                f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert row is not None
        with pytest.raises(PT1PersistentStoreCorrupt):
            persistent._entry_from_physics_ladder_bucket_row(
                row,
                artifact="freeze_gate_curve",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rung_hash,
            )


@pytest.mark.parametrize(
    "reader",
    ("exact", "bucket", "ladder", "interpolation", "replace"),
)
@pytest.mark.parametrize(
    "column",
    ("key_bytes", "payload_bytes", "physics_key_bytes"),
)
def test_pt1_readers_type_check_blob_columns_before_conversion(
    tmp_path: Path,
    reader: str,
    column: str,
) -> None:
    db_path = tmp_path / f"blob-type-{reader}-{column}.sqlite"
    artifact = "freeze_gate_curve"
    key = _freeze_gate_key()
    payload = _valid_test_gate_payload()
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        artifact,
        key,
        payload,
        law_disclosures=[],
    )
    key_hash = _key_hash(key)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {column} = ? "
            "WHERE key_hash = ?",
            (2**60, key_hash),
        )

    persistent = PT1PersistentEquilibriumStore(db_path)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    def read() -> Any:
        if reader == "exact":
            return persistent._get_with_decoded(
                artifact=artifact,
                key=key,
                key_bytes=canonical_json_bytes(key),
                key_hash=key_hash,
            )
        if reader == "bucket":
            return persistent._get_by_physics_bucket(
                artifact=artifact,
                physics_bucket_key=bucket_key,
                physics_bucket_bytes=bucket_bytes,
                physics_bucket_hash=rrd._sha256(bucket_bytes),
                query_key=key,
            )
        if reader == "ladder":
            rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
            rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                key,
                rung_tag,
            )
            return persistent._get_by_physics_ladder_bucket(
                artifact=artifact,
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
                query_key=key,
            )
        if reader == "interpolation":
            return persistent._list_interpolation_candidates(
                artifact=artifact,
                replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
                query_key=key,
            )
        else:
            payload_bytes = canonical_json_bytes(payload)
            return persistent.put(
                artifact=artifact,
                key=key,
                key_bytes=canonical_json_bytes(key),
                key_hash=key_hash,
                payload=payload,
                payload_bytes=payload_bytes,
                payload_hash=rrd._sha256(payload_bytes),
                law_disclosures=[],
            )

    if column == "physics_key_bytes" and reader in {
        "exact",
        "ladder",
        "interpolation",
    }:
        assert read() is not None
    else:
        with pytest.raises(PT1PersistentStoreCorrupt):
            read()


@pytest.mark.parametrize("reader", ("exact", "ladder"))
@pytest.mark.parametrize(
    "bad_distance",
    ("not-a-number", str(10**400)),
    ids=("nonnumeric", "overflowing"),
)
def test_pt1_unconvertible_ladder_distance_is_typed_corruption(
    tmp_path: Path,
    reader: str,
    bad_distance: str,
) -> None:
    db_path = tmp_path / f"unconvertible-distance-{reader}.sqlite"
    key = _freeze_gate_key()
    capture = PT0DeterminismStore("capture", db_path=db_path)
    capture._store(
        "freeze_gate_curve",
        key,
        _valid_test_gate_payload(),
        law_disclosures=[],
    )
    key_hash = _key_hash(key)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    distance_column = rrd._physics_ladder_distance_column(rung_tag)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {distance_column} = ? "
            "WHERE key_hash = ?",
            (bad_distance, key_hash),
        )

    persistent = PT1PersistentEquilibriumStore(db_path)
    if reader == "exact":
        assert persistent._get_with_decoded(
            artifact="freeze_gate_curve",
            key=key,
            key_bytes=canonical_json_bytes(key),
            key_hash=key_hash,
        ) is not None
    else:
        expected_error = (
            "distance mismatch"
            if bad_distance == str(10**400)
            else "distance is invalid"
        )
        with pytest.raises(
            PT1PersistentStoreCorrupt,
            match=expected_error,
        ):
            rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
                key,
                rung_tag,
            )
            persistent._get_by_physics_ladder_bucket(
                artifact="freeze_gate_curve",
                rung_tag=rung_tag,
                rung_key=rung_key,
                rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
                query_key=key,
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


def _run_interpolation_class_guard_hour(
    store: PT0DeterminismStore,
    *,
    monkeypatch: pytest.MonkeyPatch | None = None,
    replay_interpolation_into_flux: bool = False,
    run_step: bool = True,
    temperature_C: float = 1500.0,
    interpolation_pO2_bar: float = 1.0e-8,
) -> tuple[Any, Any, int]:
    sim = _build_pt0_sim(store)
    if store.read_only_base_db_path is not None:
        store._entry_for_physics_bucket = lambda *_args, **_kwargs: None
        store._entry_for_physics_ladder_bucket = (
            lambda *_args, **_kwargs: None
        )
    class CappedDeterministicBackend(RealBackendAuthority):
        real_backend_family = RealBackendFamily.THERMOENGINE
        name = "thermoengine"
        calls = 0

        def is_available(self):
            return True

        def get_engine_version(self) -> str:
            return "thermoengine-deterministic-test-stub"

        def equilibrate(
            self,
            *,
            temperature_C: float,
            pressure_bar: float,
            fO2_log: float,
            **_kwargs: Any,
        ) -> EquilibriumResult:
            self.calls += 1
            return EquilibriumResult(
                temperature_C=float(temperature_C),
                pressure_bar=float(pressure_bar),
                phases_present=["liquid"],
                liquid_fraction=1.0,
                liquid_composition_wt_pct={
                    "SiO2": 45.0,
                    "Al2O3": 15.0,
                    "FeO": 10.0,
                    "MgO": 10.0,
                    "CaO": 10.0,
                    "Na2O": 5.0,
                    "K2O": 5.0,
                },
                fO2_log=float(fO2_log),
                diagnostics={"deterministic_engine_stub": "thermoengine"},
            )

    backend = CappedDeterministicBackend()
    sim.backend = backend
    from simulator.chemistry.kernel import ChemistryIntent

    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    provider._backend = backend
    provider._backend_initialised = True
    from simulator.engine_binding_admission import publish_live_backend_admission

    publish_live_backend_admission(backend)
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim.melt.temperature_C = float(temperature_C)
    sim._commanded_pO2_bar = lambda: float(interpolation_pO2_bar)
    sim._headspace_transport_pO2_bar = lambda: float(interpolation_pO2_bar)
    sim._vapor_pressure_dispatch_pO2_bar = (
        lambda: float(interpolation_pO2_bar)
    )
    seed_gate_curve_memo_record(
        sim,
        {
            "source": "unit-test:interpolation-class-guard",
            "solidus_T_C": 1000.0,
            "liquidus_T_C": 1600.0,
            "path": ((1000.0, 0.0), (1600.0, 1.0)),
        },
    )
    gate_curve = {
        "source": "unit-test:interpolation-class-guard",
        "status": "ok",
        "solidus_T_C": 1000.0,
        "liquidus_T_C": 1600.0,
        "path": ((1000.0, 0.0), (1600.0, 1.0)),
    }
    sim._freeze_gate_curve_from_gate_dispatch = lambda *_args, **_kwargs: (
        _classified_gate_curve_for_test(sim, gate_curve)
    )
    assert store._cached_real_binding_eligible(sim)
    if replay_interpolation_into_flux:
        assert monkeypatch is not None
        original_lookup = store._lookup_interpolated

        def unguarded_flux_lookup(
            artifact: str,
            key: Mapping[str, Any],
            *,
            sim: Any | None = None,
            return_decoded: bool = False,
            flux_consumer: bool = False,
        ) -> Any | None:
            return original_lookup(
                artifact,
                key,
                sim=sim,
                return_decoded=return_decoded,
                flux_consumer=False,
            )

        monkeypatch.setattr(store, "_lookup_interpolated", unguarded_flux_lookup)
    snapshot = sim.step() if run_step else None
    return sim, snapshot, backend.calls


def _capture_interpolation_class_guard_neighbors(
    store: PT0DeterminismStore,
    *,
    query_temperature_C: float,
    interpolation_pO2_bar: float = 1.0e-8,
    expected_refusal_reason: str | None = None,
) -> None:
    """Capture real equilibrium rows on either side of the query temperature."""
    import simulator.reduced_real_cache_interpolation as interpolation

    store.cache_tier_ceiling = "cached_exact"
    for temperature_C in (
        query_temperature_C - 1.0,
        query_temperature_C + 1.0,
    ):
        candidate_sim, _, _ = _run_interpolation_class_guard_hour(
            store,
            run_step=False,
            temperature_C=temperature_C,
            interpolation_pO2_bar=interpolation_pO2_bar,
        )
        candidate_sim._get_equilibrium()
    query_sim, _, _ = _run_interpolation_class_guard_hour(
        store,
        run_step=False,
        temperature_C=query_temperature_C,
        interpolation_pO2_bar=interpolation_pO2_bar,
    )
    query_key = store._equilibrium_key(query_sim)
    assert store.persistent_store is not None
    candidates = store.persistent_store.list_interpolation_candidates(
        artifact="equilibrium_post_record",
        replay_scope_sha256=interpolation.replay_scope_for_interpolation(
            query_key
        ),
        exclude_key_hash=_key_hash(query_key),
    )
    neighbors = interpolation.greedy_nearest_neighbors(query_key, candidates)
    assert len(neighbors) == 2
    gate = interpolation.interpolation_validity_gate(query_key, neighbors)
    if expected_refusal_reason is None:
        for neighbor in neighbors:
            budget = rrd.physics_control_rung_error_budget(
                query_key,
                neighbor["key"],
                "h30c",
                source_payload=neighbor.get("payload"),
            )
            assert budget["accepted"] is True, budget
        assert gate["accepted"] is True, gate
    else:
        assert gate["accepted"] is False, gate
        assert gate["refusal_reason"] == expected_refusal_reason, gate


def test_interpolated_equilibrium_cache_miss_keeps_campaign_flux_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A production-eligible interpolation candidate still runs the live engine."""
    _install_interpolation_test_binding_receipt(tmp_path, monkeypatch)
    cold_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "interpolation-class-cold.sqlite",
    )
    cold_sim, cold_snapshot, cold_calls = _run_interpolation_class_guard_hour(
        cold_store
    )
    assert cold_calls > 0
    warm_base_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "interpolation-class-neighbors.sqlite",
    )
    _capture_interpolation_class_guard_neighbors(
        warm_base_store,
        query_temperature_C=1250.0,
    )

    attempted_interpolations: list[Mapping[str, Any]] = []
    import simulator.reduced_real_cache_interpolation as interpolation

    production_attempt = interpolation.attempt_cached_interpolation

    def record_interpolation_attempt(
        query_key: Mapping[str, Any],
        neighbors: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any] | None:
        attempt = production_attempt(query_key, neighbors)
        if attempt is not None:
            attempted_interpolations.append(attempt)
        return attempt

    admitted_interpolations: list[rrd._DecodedEquilibriumReplayPayload] = []
    production_admission = rrd._decode_payload_for_admission

    def record_interpolation_admission(
        artifact: str,
        payload: Any,
        **kwargs: Any,
    ) -> Any:
        decoded = production_admission(artifact, payload, **kwargs)
        if (
            kwargs.get("interpolation_synthesized")
            and isinstance(decoded, rrd._DecodedEquilibriumReplayPayload)
        ):
            admitted_interpolations.append(decoded)
        return decoded

    monkeypatch.setattr(
        interpolation,
        "attempt_cached_interpolation",
        record_interpolation_attempt,
    )
    monkeypatch.setattr(
        rrd,
        "_decode_payload_for_admission",
        record_interpolation_admission,
    )
    warm_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "interpolation-class-warm.sqlite",
        read_only_base_db_path=warm_base_store.persistent_path,
    )
    warm_sim, warm_snapshot, warm_calls = _run_interpolation_class_guard_hour(
        warm_store,
    )

    assert attempted_interpolations
    assert admitted_interpolations
    assert all(
        isinstance(item.result, EquilibriumResult)
        for item in admitted_interpolations
    )
    assert warm_calls > 0
    assert not any(
        event.get("artifact") == "equilibrium_post_record"
        and event.get("cache_state") == "cached_interpolated"
        for event in warm_store.replay_sequence
    )
    assert cold_snapshot.evap_flux.species_kg_hr
    assert warm_snapshot.evap_flux.species_kg_hr == pytest.approx(
        cold_snapshot.evap_flux.species_kg_hr,
        rel=1.0e-12,
        abs=1.0e-15,
    )
    cold_ledger = cold_sim.atom_ledger.kg_by_account()
    warm_ledger = warm_sim.atom_ledger.kg_by_account()
    assert set(warm_ledger) == set(cold_ledger)
    for account, cold_species in cold_ledger.items():
        warm_species = warm_ledger[account]
        assert set(warm_species) == set(cold_species)
        assert warm_species == pytest.approx(
            cold_species,
            rel=1.0e-12,
            abs=1.0e-12,
        )


def test_interpolated_flux_replay_mutation_runs_live_equilibrium_before_flux(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_interpolation_test_binding_receipt(tmp_path, monkeypatch)
    cold_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "interpolation-mutation-cold.sqlite",
    )
    _capture_interpolation_class_guard_neighbors(
        cold_store,
        query_temperature_C=1250.0,
    )
    warm_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "interpolation-mutation-warm.sqlite",
        read_only_base_db_path=cold_store.persistent_path,
    )
    from simulator.core import PyrolysisSimulator
    from simulator.reduced_real_cache_interpolation import (
        is_interpolated_equilibrium,
    )

    original_builder = PyrolysisSimulator.build_vapour_batch
    interpolated_builder_inputs = []

    def observe_interpolated_batch_build(self, *args, **kwargs):
        diagnostic = getattr(self, "_last_vapor_pressure_diagnostic", {}) or {}
        if is_interpolated_equilibrium(
            self,
            vapor_pressure_diagnostic=diagnostic,
        ):
            interpolated_builder_inputs.append((args, kwargs))
        return original_builder(self, *args, **kwargs)

    monkeypatch.setattr(
        PyrolysisSimulator,
        "build_vapour_batch",
        observe_interpolated_batch_build,
    )

    _, snapshot, live_calls = _run_interpolation_class_guard_hour(
        warm_store,
        monkeypatch=monkeypatch,
        replay_interpolation_into_flux=True,
    )

    assert live_calls > 0
    assert snapshot.evap_flux.species_kg_hr
    assert interpolated_builder_inputs == []


def test_get_equilibrium_returns_evidence_only_interpolation_without_live_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_interpolation_test_binding_receipt(tmp_path, monkeypatch)
    cold_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "evidence-only-interpolation-cold.sqlite",
    )
    _capture_interpolation_class_guard_neighbors(
        cold_store,
        query_temperature_C=1250.0,
    )
    warm_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "evidence-only-interpolation-warm.sqlite",
        read_only_base_db_path=cold_store.persistent_path,
    )
    from simulator.reduced_real_cache_interpolation import (
        is_interpolated_equilibrium,
    )

    sim, _, _ = _run_interpolation_class_guard_hour(
        warm_store,
        run_step=False,
        temperature_C=1250.0,
    )
    backend_calls_before = sim.backend.calls

    result = sim._get_equilibrium(flux_consumer=False)

    assert result is not None
    assert is_interpolated_equilibrium(
        result,
        vapor_pressure_diagnostic=sim._last_vapor_pressure_diagnostic,
    )
    assert sim.backend.calls == backend_calls_before
    assert any(
        event.get("artifact") == "equilibrium_post_record"
        and event.get("cache_state") == "cached_interpolated"
        for event in warm_store.replay_sequence
    )


@pytest.mark.parametrize("consumer", ("live", "capacity"))
def test_repeated_cached_interpolation_is_bypassed_by_each_flux_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    consumer: str,
) -> None:
    _install_interpolation_test_binding_receipt(tmp_path, monkeypatch)
    cold_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / f"repeated-interpolation-cold-{consumer}.sqlite",
    )
    _capture_interpolation_class_guard_neighbors(
        cold_store,
        query_temperature_C=1500.0,
    )
    warm_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / f"repeated-interpolation-warm-{consumer}.sqlite",
        read_only_base_db_path=cold_store.persistent_path,
    )
    from simulator.core import PyrolysisSimulator
    from simulator.reduced_real_cache_interpolation import (
        is_interpolated_equilibrium,
    )

    real_get_equilibrium = PyrolysisSimulator._get_equilibrium
    bypasses = []

    def observe_bypass(self, *args, **kwargs):
        if kwargs.get("bypass_interpolation"):
            bypasses.append(self)
        return real_get_equilibrium(self, *args, **kwargs)

    monkeypatch.setattr(
        PyrolysisSimulator, "_get_equilibrium", observe_bypass
    )
    sim, _, _ = _run_interpolation_class_guard_hour(
        warm_store,
        monkeypatch=monkeypatch,
        replay_interpolation_into_flux=True,
        run_step=False,
    )
    # Retrieve the evidence-only estimate, then pass it to the flux host to
    # verify that the consumer forces a live equilibrium solve.
    interpolated = warm_store.cached_equilibrium(sim, flux_consumer=False)
    assert interpolated is not None
    assert is_interpolated_equilibrium(
        interpolated,
        vapor_pressure_diagnostic=sim._last_vapor_pressure_diagnostic,
    )
    backend_calls_before = sim.backend.calls

    if consumer == "capacity":
        from simulator.thermal_train import FiniteCapacity

        cold_train = SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        )
        monkeypatch.setattr(
            sim,
            "_cold_train_capacity_policy",
            lambda: (FiniteCapacity(1.0), cold_train),
        )
        result = sim._compute_capacity_coupling_shadow_impl(interpolated)
        assert result is not None
        assert result.evaporation_flux_kg_hr is not None
    else:
        result = sim._calculate_evaporation(interpolated)
        assert result.species_kg_hr

    assert bypasses == [sim]
    assert sim.backend.calls > backend_calls_before


def test_interpolation_class_guard_refuses_si_knee_pO2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same cache interpolation flow refuses to coarsen across the SiO knee."""
    _install_interpolation_test_binding_receipt(tmp_path, monkeypatch)
    cold_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "interpolation-class-knee-neighbors.sqlite",
    )
    _capture_interpolation_class_guard_neighbors(
        cold_store,
        query_temperature_C=1500.0,
        interpolation_pO2_bar=1.0e-9,
        expected_refusal_reason="pO2_knee_bucket",
    )
    warm_store = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "interpolation-class-knee-warm.sqlite",
        read_only_base_db_path=cold_store.persistent_path,
    )
    sim, _, _ = _run_interpolation_class_guard_hour(
        warm_store,
        run_step=False,
        temperature_C=1500.0,
        interpolation_pO2_bar=1.0e-9,
    )

    assert warm_store.cached_equilibrium(sim, flux_consumer=False) is None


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


def _capture_recursive_equilibrium_row(
    store: PT0DeterminismStore,
    *,
    temperature_K: float | None = None,
    commanded_pO2_bar: float | None = None,
) -> tuple[Any, EquilibriumResult, dict[str, Any], dict[str, Any]]:
    sim, _fixture_result = _pt0_equilibrium_capture_context(store)
    capture_temperature_K = (
        1599.0 if temperature_K is None else float(temperature_K)
    )
    sim.melt.temperature_C = (
        capture_temperature_K - CELSIUS_TO_KELVIN_OFFSET
    )
    if commanded_pO2_bar is not None:
        sim._commanded_pO2_bar = lambda: float(commanded_pO2_bar)
        sim._vapor_pressure_dispatch_pO2_bar = lambda: float(
            commanded_pO2_bar
        )
    sim.melt.fO2_log = -9.0
    if hasattr(sim.melt, "melt_fO2_log"):
        sim.melt.melt_fO2_log = -9.0
    _fixture_result.temperature_C = float(sim.melt.temperature_C)
    _fixture_result.pressure_bar = float(sim.melt.p_total_mbar) / MBAR_PER_BAR
    _fixture_result.fO2_log = sim._current_melt_redox_fO2_log()
    with pytest.MonkeyPatch.context() as monkeypatch:
        _configure_recursive_gate_sim(sim, monkeypatch)
        result = sim._record_equilibrium_status(
            _fixture_result,
            run_post_equilibrium_sulfsat=False,
        )
        assert (
            store.capture_sequence[-1]["artifact"]
            == "equilibrium_post_record"
        )
        key = store._equilibrium_key(sim)
        payload = copy.deepcopy(store._entries[_key_hash(key)]["payload"])
    return sim, result, key, payload


def _capture_recursive_gate_curve_in_context(
    store: PT0DeterminismStore,
    sim: Any,
) -> dict[str, Any]:
    projected_diagnostic, notice = _lunar_composition_projected_diagnostic(
        sim
    )
    assert projected_diagnostic["backend_status"] == "out_of_domain"
    curve = sim._freeze_gate_curve_from_bounds(
        solidus_T_C=1200.0,
        liquidus_T_C=1500.0,
        source="unit-test:recursive-admission",
        reasons=[],
    )
    assert isinstance(curve, Mapping)
    curve = copy.deepcopy(dict(curve))
    curve["composition_projected_notice"] = notice
    fO2_log = float(sim._current_melt_redox_fO2_log())
    seed_gate_curve_memo_record(
        sim,
        curve,
        repair_notices=[],
    )
    store.capture_gate_curve(
        sim,
        fO2_log=fO2_log,
        curve=curve,
        repair_notices=[],
        law_disclosures=[],
    )
    return curve


def _capture_recursive_gate_row(
    db_path: Path,
    *,
    persistent: bool,
) -> tuple[
    PT0DeterminismStore,
    Any,
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
]:
    capture = PT0DeterminismStore(
        "capture",
        db_path=db_path if persistent else None,
    )
    sim = _build_pt0_sim(capture)
    with pytest.MonkeyPatch.context() as monkeypatch:
        _configure_recursive_gate_sim(sim, monkeypatch)
        curve = _capture_recursive_gate_curve_in_context(capture, sim)
    assert isinstance(curve.get("composition_projected_notice"), Mapping)
    assert capture.capture_sequence[-1]["artifact"] == "freeze_gate_curve"
    key = copy.deepcopy(capture.capture_sequence[-1]["key"])
    baseline = copy.deepcopy(capture._entries[_key_hash(key)]["payload"])
    assert any(
        path and path[-1] == "mass_fraction"
        for path, _value in _recursive_payload_paths(baseline)
    )
    return capture, sim, curve, key, baseline


class _RecursiveMappingKey:
    def __init__(self, key: Any) -> None:
        self.key = key


def _recursive_payload_paths(payload: Any):
    def walk(value: Any, path: tuple[Any, ...]):
        yield path, value
        if isinstance(value, Mapping):
            for key, child in value.items():
                yield (*path, _RecursiveMappingKey(key)), key
                yield from walk(child, (*path, str(key)))
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                yield from walk(child, (*path, index))

    yield from walk(payload, ())


def _curated_recursive_mutations(
    payload: Mapping[str, Any],
    artifact: str,
    source_name: str,
) -> list[tuple[tuple[Any, ...], str, Any]]:
    """Return representative admission mutations for a single captured row."""
    if artifact == "equilibrium_post_record":
        diagnostic = payload["last_vapor_pressure_diagnostic"]
        provenance = diagnostic.get("vapor_pressure_numerator_provenance")
        assert isinstance(provenance, Mapping) and provenance
        species = sorted(provenance)[0]
        source_names = payload["last_vapor_pressures_source"]
        assert isinstance(source_names, Mapping) and source_names
        source_species = sorted(source_names)[0]
        mutations = [
            (("equilibrium_result", "temperature_C"), "delete", None),
            (
                ("equilibrium_result", "status"),
                "wrong-scalar",
                0,
            ),
            (("equilibrium_result", "pressure_bar"), "none", None),
            (
                ("last_vapor_pressure_diagnostic", "source_reaction_fO2_bar"),
                "bool",
                True,
            ),
            (
                ("last_vapor_pressure_diagnostic", "source_reaction_fO2_bar"),
                "non-finite",
                math.inf,
            ),
            (
                ("last_vapor_pressure_diagnostic", "high_t_melt_activity"),
                "empty-map",
                {},
            ),
            (
                (
                    "last_vapor_pressure_diagnostic",
                    "high_t_melt_activity",
                    "vaporock_cap_K",
                ),
                "wrong-scalar",
                "wrong-type",
            ),
            (
                (
                    "last_vapor_pressure_diagnostic",
                    "vapor_pressure_numerator_provenance",
                    species,
                ),
                "malformed-provenance",
                [],
            ),
            (("last_vapor_pressures_source",), "wrong-scalar", []),
            # Keep a real source-entry deletion: it remains admitted and the
            # full replay consumer completes for both stores.
            (
                (
                    "last_vapor_pressures_source",
                    _RecursiveMappingKey(source_species),
                ),
                "delete",
                None,
            ),
            (("last_vapor_pressure_diagnostic",), "none", None),
        ]
        equilibrium_result = payload["equilibrium_result"]
        result_diagnostics = equilibrium_result.get("diagnostics")
        diagnostic_sources = [
            (("last_vapor_pressure_diagnostic",), diagnostic)
        ]
        if isinstance(result_diagnostics, Mapping):
            diagnostic_sources.append(
                (("equilibrium_result", "diagnostics"), result_diagnostics)
            )
        for field_name in ("vaporock_full_speciation_Pa", "activities"):
            for prefix, diagnostic_source in diagnostic_sources:
                values = diagnostic_source.get(field_name)
                if isinstance(values, Mapping) and values:
                    species = sorted(values)[0]
                    mutations.append(
                        (
                            (*prefix, field_name, species),
                            "wrong-scalar",
                            "wrong-type",
                        )
                    )
                    break
        return [
            (path, mutation, replacement)
            for path, mutation, replacement in mutations
            if _payload_path_exists(payload, path)
        ]

    if artifact != "freeze_gate_curve":
        raise AssertionError(f"unexpected recursive payload artifact: {artifact}")
    if source_name == "real-gate-step-down-output":
        return [
            # This optional producer detail can be removed while the stored
            # curve still replays through the real consumer in both stores.
            (
                (
                    "curve",
                    "gate_provider_step_down",
                    "failed_providers",
                    0,
                    "status",
                ),
                "delete",
                None,
            ),
            (
                ("curve", "gate_provider_step_down", "realized_provider"),
                "delete",
                None,
            )
        ]
    curve = payload["curve"]
    mutations = [
        (("curve", "solidus_T_C"), "delete", None),
        (("curve", "source"), "wrong-scalar", 0),
        (("curve", "liquidus_T_C"), "none", None),
        (("curve", "solidus_T_C"), "bool", True),
        (("curve", "liquidus_T_C"), "non-finite", math.inf),
        (("curve",), "empty-map", {}),
    ]
    projected_notice = curve.get("composition_projected_notice")
    if isinstance(projected_notice, Mapping):
        for path, _value in _recursive_payload_paths(projected_notice):
            if path and path[-1] == "mass_fraction":
                mutations.append(
                    (
                        ("curve", "composition_projected_notice", *path),
                        "wrong-scalar",
                        "wrong-type",
                    )
                )
                break
    return [
        (path, mutation, replacement)
        for path, mutation, replacement in mutations
        if _payload_path_exists(payload, path)
    ]


def _payload_path_exists(payload: Any, path: tuple[Any, ...]) -> bool:
    value = payload
    for part in path:
        if isinstance(part, _RecursiveMappingKey):
            if not isinstance(value, Mapping) or part.key not in value:
                return False
            value = value[part.key]
            continue
        if isinstance(value, Mapping):
            if part not in value:
                return False
            value = value[part]
        elif isinstance(value, (list, tuple)) and isinstance(part, int):
            if part < 0 or part >= len(value):
                return False
            value = value[part]
        else:
            return False
    return True


def _recursive_mutation_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return []
    if isinstance(value, (list, tuple)):
        return 0
    if isinstance(value, bool) or value is None:
        return "wrong-type"
    if isinstance(value, str):
        return 0
    if isinstance(value, (int, float)):
        return "wrong-type"
    return []


def _mutate_recursive_payload(
    payload: Any,
    path: tuple[Any, ...],
    mutation: str,
    replacement: Any = None,
) -> Any:
    def mutate(value: Any, depth: int) -> Any:
        if depth == len(path):
            return copy.deepcopy(replacement)
        part = path[depth]
        is_last = depth == len(path) - 1
        if isinstance(part, _RecursiveMappingKey):
            if not is_last or not isinstance(value, Mapping):
                raise TypeError("mapping-key mutation path is malformed")
            updated = copy.deepcopy(dict(value))
            original_key = part.key
            if mutation == "delete":
                del updated[original_key]
            else:
                child = updated.pop(original_key)
                updated[copy.deepcopy(replacement)] = child
            return updated
        if isinstance(value, Mapping):
            updated = copy.deepcopy(dict(value))
            if is_last and mutation == "delete":
                del updated[part]
            else:
                updated[part] = mutate(updated[part], depth + 1)
            return updated
        if isinstance(value, list):
            updated = copy.deepcopy(value)
            if is_last and mutation == "delete":
                updated.pop(part)
            else:
                updated[part] = mutate(updated[part], depth + 1)
            return updated
        if isinstance(value, tuple):
            updated = list(copy.deepcopy(value))
            if is_last and mutation == "delete":
                updated.pop(part)
            else:
                updated[part] = mutate(updated[part], depth + 1)
            return tuple(updated)
        raise TypeError(f"cannot mutate path through {type(value).__name__}")

    return mutate(payload, 0)


def _recursive_path_label(path: tuple[Any, ...]) -> str:
    label = "root"
    for part in path:
        if isinstance(part, _RecursiveMappingKey):
            label += f"[key={part.key!r}]"
        elif isinstance(part, int):
            label += f"[{part}]"
        else:
            label += f".{part}"
    return label


def _write_pt1_payload_for_invariant(
    db_path: Path,
    key_hash: str,
    payload: Any,
) -> None:
    payload_bytes = rrd._payload_integrity_bytes(payload)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (payload_bytes, rrd._sha256(payload_bytes), key_hash),
        )


def _recursive_cache_reader(
    capture: PT0DeterminismStore,
    *,
    persistent: bool,
    db_path: Path,
) -> PT0DeterminismStore:
    if persistent:
        return PT0DeterminismStore("replay", db_path=db_path)
    reader = PT0DeterminismStore("replay")
    reader._entries = copy.deepcopy(capture._entries)
    reader.physics_bucket_entries = copy.deepcopy(
        capture.physics_bucket_entries
    )
    return reader


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
@pytest.mark.parametrize(
    "missing_field",
    (
        "empty",
        "min_T_C",
        "max_T_C",
        "source",
        "empty-source",
        "null-projection-band",
    ),
    ids=(
        "empty-band",
        "missing-min",
        "missing-max",
        "missing-source",
        "empty-source",
        "null-projection-band",
    ),
)
def test_projected_floor_cache_notice_requires_full_producer_certified_band(
    tmp_path: Path,
    persistent: bool,
    missing_field: str,
) -> None:
    db_path = tmp_path / f"projected-floor-band-{persistent}.sqlite"
    capture, sim, _curve, key, baseline = _capture_recursive_gate_row(
        db_path,
        persistent=persistent,
    )
    _, projection_notice = _lunar_composition_projected_diagnostic(sim)
    ordinary_band = projection_notice["certified_band"]
    assert {
        "engine",
        "database",
        "bulk_components",
    }.issubset(ordinary_band)
    assert isinstance(ordinary_band["engine"], str)
    assert isinstance(ordinary_band["database"], str)
    assert isinstance(ordinary_band["bulk_components"], (list, tuple))
    assert all(
        isinstance(item, str)
        for item in ordinary_band["bulk_components"]
    )
    assert "projection_certified_band" not in projection_notice
    floor_curve = sim._freeze_gate_kress_floor_curve(projection_notice, [])
    assert floor_curve is not None
    floor_notice = floor_curve["composition_projected_notice"]
    assert floor_notice["projection_certified_band"]
    assert {
        "min_T_C",
        "max_T_C",
        "source",
    }.issubset(floor_notice["certified_band"])

    valid_notice = (
        projection_notice
        if missing_field == "null-projection-band"
        else floor_notice
    )
    valid_payload = copy.deepcopy(baseline)
    valid_payload["curve"]["composition_projected_notice"] = copy.deepcopy(
        valid_notice
    )
    key_hash = _key_hash(key)
    capture_entry = capture._entries[key_hash]
    assert rrd._decode_payload_for_admission(
        "freeze_gate_curve",
        valid_payload,
        payload_codec_version=capture_entry.get("payload_codec_version"),
        keys=(key,),
    ) is not None
    malformed_payload = copy.deepcopy(valid_payload)
    certified_band = malformed_payload["curve"][
        "composition_projected_notice"
    ]["certified_band"]
    if missing_field == "empty":
        malformed_payload["curve"]["composition_projected_notice"][
            "certified_band"
        ] = {}
    elif missing_field == "empty-source":
        certified_band["source"] = ""
    elif missing_field == "null-projection-band":
        malformed_payload["curve"]["composition_projected_notice"][
            "projection_certified_band"
        ] = None
    else:
        del certified_band[missing_field]

    capture._entries[key_hash]["payload"] = copy.deepcopy(malformed_payload)
    capture._entries[key_hash]["payload_hash"] = rrd._sha256(
        canonical_json_bytes(malformed_payload)
    )
    if persistent:
        _write_pt1_payload_for_invariant(db_path, key_hash, malformed_payload)
    reader = _recursive_cache_reader(
        capture,
        persistent=persistent,
        db_path=db_path,
    )
    with pytest.raises(PT0CacheMiss):
        reader._lookup("freeze_gate_curve", key)
    assert reader.hits == 0

    original_entry = capture._entries[key_hash]
    capture._store(
        "freeze_gate_curve",
        key,
        valid_payload,
        law_disclosures=original_entry.get("law_disclosures", ()),
    )
    if not persistent:
        reader._entries[key_hash] = copy.deepcopy(capture._entries[key_hash])
    assert reader._lookup("freeze_gate_curve", key) == valid_payload
    assert reader.hits == 1


def _assert_authorityless_pt1_reads_miss_and_replace(
    capture: PT0DeterminismStore,
    *,
    key: Mapping[str, Any],
    baseline: Mapping[str, Any],
    db_path: Path,
) -> None:
    key_hash = _key_hash(dict(key))
    key_bytes = canonical_json_bytes(key)
    authorityless = copy.deepcopy(dict(baseline))
    authorityless.pop("authority")
    entry = capture._entries[key_hash]
    entry["payload"] = copy.deepcopy(authorityless)
    entry["payload_hash"] = rrd._sha256(canonical_json_bytes(authorityless))
    _write_pt1_payload_for_invariant(db_path, key_hash, authorityless)

    assert capture._verify_entry(
        "equilibrium_post_record",
        key,
        key_bytes,
        key_hash,
        entry,
    ) is None
    assert rrd._decode_payload_for_admission(
        "equilibrium_post_record",
        authorityless,
        payload_codec_version=entry["payload_codec_version"],
    ) is None

    persistent = capture.persistent_store
    assert persistent is not None
    exact = persistent._get_with_decoded(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    )
    assert exact is None

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    bucket_hash = rrd._sha256(bucket_bytes)
    assert persistent._get_by_physics_bucket(
        artifact="equilibrium_post_record",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=bucket_hash,
        query_key=key,
    ) is None

    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    assert persistent._get_by_physics_ladder_bucket(
        artifact="equilibrium_post_record",
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=rung_hash,
        query_key=key,
    ) is None

    replay_scope_sha256 = rrd._replay_scope_hash(bucket_key)
    assert persistent._list_interpolation_candidates(
        artifact="equilibrium_post_record",
        replay_scope_sha256=replay_scope_sha256,
        query_key=key,
    ) == []

    capture._store("equilibrium_post_record", key, baseline)
    repaired = PT1PersistentEquilibriumStore(db_path)._get_with_decoded(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=key_bytes,
        key_hash=key_hash,
    )
    assert repaired is not None


def _exercise_equilibrium_replay_consumers(
    store: PT0DeterminismStore,
    sim: Any | None = None,
    *,
    allow_typed_batch_failure: bool = False,
) -> Any:
    if sim is None:
        sim, _ = _pt0_equilibrium_capture_context(store)
    result = sim._get_equilibrium()
    assert store.hits == 1
    assert store.last_cache_state in {
        "cached_exact",
        "cached_physics_bucket",
        "cached_interpolated",
    }
    _exercise_equilibrium_consumers_from_result(
        sim,
        result,
        allow_typed_batch_failure=allow_typed_batch_failure,
    )
    return sim


def _exercise_equilibrium_consumers_from_result(
    sim: Any,
    result: EquilibriumResult,
    *,
    allow_typed_batch_failure: bool = False,
) -> None:
    resolved = sim._resolve_evaporation_batch_flux_state(
        result,
        temperature_K=(
            float(result.temperature_C) + CELSIUS_TO_KELVIN_OFFSET
        ),
    )
    assert isinstance(resolved, tuple) and len(resolved) == 6
    if not allow_typed_batch_failure:
        assert resolved[3].get("status") != "unavailable"
    assert isinstance(
        getattr(sim, "_langmuir_flux_closure_context", None), Mapping
    )
    assert {
        "publication_Pa",
        "temperature_K",
        "film_partials_Pa",
        "film_pressure_Pa",
        "root_closed",
    }.issubset(sim._langmuir_flux_closure_context)


def _exercise_gate_replay_consumer(
    sim: Any,
    curve: Mapping[str, Any],
) -> None:
    midpoint_C = (float(curve["solidus_T_C"]) + float(curve["liquidus_T_C"])) / 2.0
    liquid_fraction = sim._melt_redox_liquid_fraction_at_temperature(
        curve,
        midpoint_C,
    )
    assert isinstance(liquid_fraction, float)
    if "composition_projected_notice" in curve:
        assert isinstance(
            sim.composition_projected_liquidus_run_notice(), Mapping
        )


def _accepted_hit_disclosures_for_test(store: PT0DeterminismStore) -> Any:
    return copy.deepcopy(getattr(store, "_accepted_hit_disclosures", None))


def _configure_recursive_gate_sim(
    sim: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim._liquid_fraction_provider = "magemin"
    register_synthetic_gate_curve_producer(sim)
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)
    alpha_provider = sim._chem_registry.gate_provider_order[1]
    monkeypatch.setattr(alpha_provider, "_ensure_backend", lambda: None)
    if not callable(getattr(sim.backend, "equilibrate", None)):
        def unexpected_equilibrium(
            *,
            composition_mol_by_account: Any = None,
        ) -> None:
            raise AssertionError(
                "gate cache fixture unexpectedly used the equilibrium backend"
            )

        sim.backend.equilibrate = unexpected_equilibrium
    return trace


def _exercise_cache_payload_replay(
    store: PT0DeterminismStore,
    artifact: str,
    *,
    sim: Any | None = None,
    allow_typed_batch_failure: bool = False,
) -> Any:
    if artifact == "equilibrium_post_record":
        if sim is not None:
            sim.configure_pt0_determinism_store(store)
            sim._freeze_gate_liquid_fraction_cache = None
        return _exercise_equilibrium_replay_consumers(
            store,
            sim,
            allow_typed_batch_failure=allow_typed_batch_failure,
        )
    if sim is None:
        sim = _build_pt0_sim(store)
        with pytest.MonkeyPatch.context() as monkeypatch:
            _configure_recursive_gate_sim(sim, monkeypatch)
    sim.configure_pt0_determinism_store(store)
    sim._freeze_gate_liquid_fraction_cache = None
    curve = sim._freeze_gate_curve()
    assert store.hits == 1
    assert store.last_cache_state == "cached_exact"
    _exercise_gate_replay_consumer(sim, curve)
    return sim


_SIO_REPORT_DIAGNOSTIC_FIELDS = (
    "high_t_melt_activity",
    "vaporock_full_speciation_Pa",
)


def _exercise_sio_yield_report_diagnostic(sim: Any) -> None:
    import simulator.runner as runner_module

    session = SimpleNamespace(simulator=sim)
    completed_result = {
        "status": "complete",
        "final_state": {},
        "per_hour_summary": [{"mass_balance_pct": 0.0}],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            runner_module.PyrolysisRun,
            "_start_session",
            lambda _run: session,
        )
        monkeypatch.setattr(
            runner_module.PyrolysisRun,
            "_run_session",
            lambda _run, _session: completed_result,
        )
        monkeypatch.setattr(
            runner_module,
            "_prepare_sio_campaign_start",
            lambda *_args, **_kwargs: None,
        )
        monkeypatch.setattr(
            runner_module,
            "_apply_sio_wall_sweep_controls",
            lambda *_args, **_kwargs: None,
        )
        report, diagnostics = runner_module.build_sio_yield_report(
            feedstock_id="lunar_mare_low_ti",
            hours=0,
            include_diagnostics=True,
            allow_unmeasured_alpha_fallback=True,
        )

    assert isinstance(report, Mapping)
    assert isinstance(diagnostics, Mapping)
    for field_name in _SIO_REPORT_DIAGNOSTIC_FIELDS:
        if field_name in diagnostics:
            assert isinstance(diagnostics[field_name], Mapping)
    source_diagnostic = getattr(
        sim,
        "_last_vapor_pressure_diagnostic",
        {},
    ) or {}
    source_speciation = source_diagnostic.get("vaporock_full_speciation_Pa")
    vaporock_speciation = diagnostics.get("vaporock_full_speciation_Pa")
    if isinstance(vaporock_speciation, Mapping):
        assert isinstance(source_speciation, Mapping)
        assert vaporock_speciation == dict(source_speciation)
        assert all(
            isinstance(pressure, (int, float))
            and not isinstance(pressure, bool)
            and math.isfinite(float(pressure))
            for pressure in vaporock_speciation.values()
        )
        if "SiO" in vaporock_speciation:
            assert vaporock_speciation["SiO"] == source_speciation["SiO"]
            assert math.isfinite(float(vaporock_speciation["SiO"]))


def _is_sio_report_diagnostic_path(path: tuple[Any, ...]) -> bool:
    return (
        len(path) >= 2
        and path[0] == "last_vapor_pressure_diagnostic"
        and path[1] in _SIO_REPORT_DIAGNOSTIC_FIELDS
    )


def _real_gate_step_down_mutation_source(
    payload: dict[str, Any],
    key: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    with pytest.MonkeyPatch.context() as monkeypatch:
        trace = _configure_recursive_gate_sim(sim, monkeypatch)
        successful_curve = sim._establish_melt_redox_gate_authority_for_current_hour()
        assert isinstance(successful_curve, Mapping)
        completed_hour = int(sim.melt.hour)
        sim._clear_melt_redox_gate_authority_for_completed_hour(completed_hour)
        sim.melt.hour += 1
        sim._freeze_gate_liquid_fraction_cache = None
        sim._freeze_gate_liquid_fraction_curve_memo.clear()
        sim._freeze_gate_shared_curve_cache = {}
        trace["fail"] = True
        held_curve = sim._establish_melt_redox_gate_authority_for_current_hour()

    step_down = held_curve.get("gate_provider_step_down")
    assert isinstance(step_down, Mapping)
    assert "realized_provider" in step_down
    assert type(step_down.get("magemin_sourced")) is bool
    mutation_payload = copy.deepcopy(payload)
    mutation_payload["curve"]["gate_provider_step_down"] = copy.deepcopy(
        step_down
    )
    assert rrd._decode_payload_for_admission(
        "freeze_gate_curve",
        mutation_payload,
        payload_codec_version=rrd._payload_codec_version(
            "freeze_gate_curve"
        ),
        keys=(key,),
    ) is not None
    return "real-gate-step-down-output", mutation_payload


def _recursive_capture_for_kind(
    payload_kind: str,
    *,
    tmp_path: Path,
    persistent: bool,
) -> tuple[
    PT0DeterminismStore,
    str,
    dict[str, Any],
    dict[str, Any],
    Path,
    Any,
]:
    db_path = tmp_path / f"recursive-{payload_kind}.sqlite"
    capture: PT0DeterminismStore
    key: dict[str, Any]
    baseline: dict[str, Any]
    sim: Any
    if payload_kind == "gate":
        capture, sim, _curve, key, baseline = _capture_recursive_gate_row(
            db_path,
            persistent=persistent,
        )
        artifact = "freeze_gate_curve"
    else:
        capture = PT0DeterminismStore(
            "capture",
            db_path=db_path if persistent else None,
        )
        artifact = "equilibrium_post_record"
        sim, _result, key, baseline = _capture_recursive_equilibrium_row(
            capture,
            temperature_K=2073.15,
        )
        replay_diagnostic = baseline["last_vapor_pressure_diagnostic"]
        assert isinstance(replay_diagnostic, Mapping)
        assert isinstance(
            replay_diagnostic.get("high_t_melt_activity"), Mapping
        )
        assert any(
            path
            and path[-1] == "activities"
            and isinstance(value, Mapping)
            for path, value in _recursive_payload_paths(baseline)
        )
    return capture, artifact, key, baseline, db_path, sim


@pytest.mark.parametrize(
    "payload_kind",
    ("equilibrium", "gate"),
    ids=("production-equilibrium-capture", "production-gate-capture"),
)
@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_real_cache_payload_recursive_mutations_miss_or_replay_identically(
    tmp_path: Path,
    payload_kind: str,
    persistent: bool,
) -> None:
    """Replay a compact representative admission matrix through both stores.

    The equilibrium cases delete a required temperature, use an invalid
    status scalar, set pressure to None, use bool and infinity for a numeric
    diagnostic, empty the required high-temperature map, corrupt its numeric
    cap, replace a nested provenance species mapping, sample one VapoRock and
    activity species value, and corrupt replay-side fields. Gate cases delete
    a required bound, use an invalid source scalar, set a bound to None, bool,
    or infinity, empty the curve, corrupt one projected mass fraction, and
    remove step-down provenance. Each keeps real recapture or replay while
    leaving repetitive leaves to nightly.
    """
    _run_real_cache_payload_recursive_mutations(
        tmp_path,
        payload_kind,
        persistent,
        exhaustive_sweep=False,
    )


@pytest.mark.nightly
@pytest.mark.timeout(21600)
@pytest.mark.parametrize(
    "payload_kind",
    ("equilibrium", "gate"),
    ids=("production-equilibrium-capture", "production-gate-capture"),
)
@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_real_cache_payload_recursive_mutations_exhaustive_nightly(
    tmp_path: Path,
    payload_kind: str,
    persistent: bool,
) -> None:
    _run_real_cache_payload_recursive_mutations(
        tmp_path,
        payload_kind,
        persistent,
        exhaustive_sweep=True,
    )


def _run_real_cache_payload_recursive_mutations(
    tmp_path: Path,
    payload_kind: str,
    persistent: bool,
    *,
    exhaustive_sweep: bool,
) -> None:
    from simulator.evaporation import EvaporationFluxRefusal

    (
        capture,
        artifact,
        key,
        baseline,
        db_path,
        replay_sim,
    ) = _recursive_capture_for_kind(
        payload_kind,
        tmp_path=tmp_path,
        persistent=persistent,
    )
    if artifact == "equilibrium_post_record":
        assert rrd._admission_rejection(
            artifact,
            baseline,
            payload_codec_version=rrd._payload_codec_version(artifact),
            keys=(key,),
        ) is None
        assert rrd._decode_payload_for_admission(
            artifact,
            baseline,
            payload_codec_version=rrd._payload_codec_version(artifact),
            keys=(key,),
        ) is not None
    key_hash = _key_hash(key)
    reader = _recursive_cache_reader(
        capture,
        persistent=persistent,
        db_path=db_path,
    )
    if artifact == "equilibrium_post_record":
        # Keep the nested gate identity separate from the mutated equilibrium
        # row. The curve itself comes from the real gate capture path; gate
        # payload admission is exercised by its own memory/PT1 sweep below.
        gate_curve = _capture_recursive_gate_row(
            tmp_path / "recursive-consumer-gate.sqlite",
            persistent=False,
        )[2]
        reader.replay_gate_curve = lambda *_args, **_kwargs: copy.deepcopy(
            gate_curve
        )
    replay_sim.configure_pt0_determinism_store(reader)
    _exercise_cache_payload_replay(reader, artifact, sim=replay_sim)
    if artifact == "equilibrium_post_record":
        _exercise_sio_yield_report_diagnostic(replay_sim)
    if payload_kind == "equilibrium" and persistent:
        _assert_authorityless_pt1_reads_miss_and_replace(
            capture,
            key=key,
            baseline=baseline,
            db_path=db_path,
        )
    if (
        payload_kind == "equilibrium"
        and not persistent
        and not exhaustive_sweep
    ):
        _assert_pt0_store_writer_admission_boundaries(
            tmp_path,
            key=key,
            valid_payload=baseline,
        )
    failures: list[str] = []
    paths_seen = 0
    cases_expected = 0
    outcomes: dict[str, str] = {}
    executed_sources: set[str] = set()
    mutation_sources = [("encoded-row", copy.deepcopy(baseline))]
    if artifact == "freeze_gate_curve":
        mutation_sources.append(
            _real_gate_step_down_mutation_source(baseline, key)
        )
    if exhaustive_sweep:
        mutation_paths = [
            (source_name, mutation_baseline, path, value, None, None)
            for source_name, mutation_baseline in mutation_sources
            for path, value in _recursive_payload_paths(mutation_baseline)
        ]
    else:
        mutation_paths = [
            (
                source_name,
                mutation_baseline,
                path,
                None,
                mutation,
                replacement,
            )
            for source_name, mutation_baseline in mutation_sources
            for path, mutation, replacement in _curated_recursive_mutations(
                mutation_baseline,
                artifact,
                source_name,
            )
        ]
        malformed_root_payloads = (
            ("non-mapping", 7),
            ("non-mapping-list", []),
            ("null", None),
            ("subnormal", 5e-324),
            ("root-non-finite", math.inf),
        )
        mutation_paths.extend(
            (
                source_name,
                mutation_baseline,
                (),
                None,
                mutation,
                replacement,
            )
            for source_name, mutation_baseline in mutation_sources
            for mutation, replacement in malformed_root_payloads
        )
        assert len(mutation_paths) <= 30

    def reset_reader_for_next_row() -> None:
        reader.hits = 0
        reader.misses.clear()
        reader.replay_sequence.clear()
        reader.capture_sequence.clear()
        reader.cache_events.clear()
        reader.last_cache_state = None
        reader._accepted_hit_disclosures = None

    for (
        source_name,
        mutation_baseline,
        path,
        value,
        selected_mutation,
        selected_replacement,
    ) in mutation_paths:
        executed_sources.add(source_name)
        paths_seen += 1
        mutations: list[tuple[str, Any]] = []
        if selected_mutation is not None:
            mutations.append((selected_mutation, selected_replacement))
        else:
            if path:
                mutations.append(("delete", None))
            mutations.extend(
                (
                    ("wrong-scalar", _recursive_mutation_value(value)),
                    ("none", None),
                )
            )
            if path[-1:] == ("source_reaction_fO2_bar",):
                mutations.append(("bool", True))
            if len(path) == 2 and _is_sio_report_diagnostic_path(path):
                mutations.append(("scalar-map", 7))
        for mutation, replacement in mutations:
            cases_expected += 1
            path_name = f"{source_name}: {_recursive_path_label(path)}"
            case_name = f"{path_name} {mutation}"
            outcomes[case_name] = "error"
            mutated = _mutate_recursive_payload(
                mutation_baseline,
                path,
                mutation,
                replacement,
            )
            capture._entries[key_hash]["payload"] = copy.deepcopy(mutated)
            capture._entries[key_hash]["payload_hash"] = rrd._sha256(
                rrd._payload_integrity_bytes(mutated)
            )
            if persistent:
                _write_pt1_payload_for_invariant(db_path, key_hash, mutated)
                reader._entries.pop(key_hash, None)
            else:
                reader._entries[key_hash] = copy.deepcopy(
                    capture._entries[key_hash]
                )
            reset_reader_for_next_row()
            before_disclosures = _accepted_hit_disclosures_for_test(reader)
            nonfinite_mutation = mutation == "non-finite"
            malformed_root = not path and mutation in {
                "non-mapping",
                "non-mapping-list",
                "null",
                "subnormal",
                "root-non-finite",
            }
            typed_rejection = False
            try:
                admitted = reader._lookup(
                    artifact,
                    key,
                    return_decoded=(artifact == "equilibrium_post_record"),
                )
            except PT0CacheMiss:
                admitted = None
            except PT0NonFinitePayload as exc:
                if persistent or not (nonfinite_mutation or malformed_root):
                    failures.append(
                        f"{path_name} {mutation}: admission lookup raised "
                        f"{type(exc).__name__}: {exc}"
                    )
                    continue
                admitted = None
                typed_rejection = True
            except PT1PersistentStoreCorrupt as exc:
                if not persistent or not (nonfinite_mutation or malformed_root):
                    failures.append(
                        f"{path_name} {mutation}: admission lookup raised "
                        f"{type(exc).__name__}: {exc}"
                    )
                    continue
                admitted = None
                typed_rejection = True
            except Exception as exc:
                failures.append(
                    f"{path_name} {mutation}: admission lookup raised "
                    f"{type(exc).__name__}: {exc}"
                )
                continue
            if (nonfinite_mutation or malformed_root) and admitted is not None:
                failures.append(
                    f"{path_name} {mutation}: malformed payload was admitted"
                )
                continue
            if admitted is None:
                outcomes[case_name] = (
                    "typed-rejection" if typed_rejection else "miss"
                )
                if (
                    reader.hits != 0
                    or _accepted_hit_disclosures_for_test(reader)
                    != before_disclosures
                ):
                    failures.append(
                        f"{path_name} {mutation}: miss changed hit/disclosure state"
                    )
                original = capture._entries[key_hash]
                try:
                    capture._store(
                        artifact,
                        key,
                        baseline,
                        law_disclosures=original.get("law_disclosures", ()),
                    )
                except Exception as exc:
                    failures.append(
                        f"{path_name} {mutation}: recapture raised "
                        f"{type(exc).__name__}: {exc}"
                    )
                    continue
                if persistent:
                    reader._entries.pop(key_hash, None)
                else:
                    reader._entries[key_hash] = copy.deepcopy(
                        capture._entries[key_hash]
                    )
                reset_reader_for_next_row()
                try:
                    recaptured = reader._lookup(
                        artifact,
                        key,
                        return_decoded=(
                            artifact == "equilibrium_post_record"
                        ),
                    )
                    if recaptured is None or reader.hits != 1:
                        failures.append(
                            f"{path_name} {mutation}: recaptured original row "
                            f"did not hit exactly once (hits={reader.hits})"
                        )
                except Exception as exc:
                    failures.append(
                        f"{path_name} {mutation}: recaptured original row "
                        f"lookup raised "
                        f"{type(exc).__name__}: {exc}"
                    )
            else:
                outcomes[case_name] = "admitted"
                reset_reader_for_next_row()
                report_diagnostic_mutation = (
                    artifact == "equilibrium_post_record"
                    and _is_sio_report_diagnostic_path(path)
                )
                try:
                    replay_sim = _exercise_cache_payload_replay(
                        reader,
                        artifact,
                        sim=replay_sim,
                        allow_typed_batch_failure=True,
                    )
                except EvaporationFluxRefusal:
                    outcomes[case_name] = "typed-outcome"
                    target_hits = sum(
                        replay.get("artifact") == artifact
                        for replay in reader.replay_sequence
                    )
                    if target_hits != 1:
                        failures.append(
                            f"{path_name} {mutation}: typed replay outcome recorded "
                            f"{target_hits} {artifact} hits across "
                            f"{reader.hits} total cache hits"
                        )
                    if report_diagnostic_mutation:
                        try:
                            _exercise_sio_yield_report_diagnostic(replay_sim)
                        except Exception as exc:
                            failures.append(
                                f"{path_name} {mutation}: SiO report consumer "
                                f"raised {type(exc).__name__}: {exc}"
                            )
                    continue
                except Exception as exc:
                    failures.append(
                        f"{path_name} {mutation}: admitted replay raised "
                        f"{type(exc).__name__}: {exc}"
                    )
                    continue
                target_hits = sum(
                    replay.get("artifact") == artifact
                    for replay in reader.replay_sequence
                )
                if target_hits != 1:
                    failures.append(
                        f"{path_name} {mutation}: admitted replay recorded "
                        f"{target_hits} {artifact} hits across "
                        f"{reader.hits} total cache hits"
                    )
                if report_diagnostic_mutation:
                    try:
                        _exercise_sio_yield_report_diagnostic(replay_sim)
                    except Exception as exc:
                        failures.append(
                            f"{path_name} {mutation}: SiO report consumer "
                            f"raised {type(exc).__name__}: {exc}"
                        )
            if reader.hits == 0 and (
                _accepted_hit_disclosures_for_test(reader) != before_disclosures
            ):
                failures.append(
                    f"{path_name} {mutation}: miss changed disclosure state"
                )

    assert paths_seen > 0
    assert executed_sources == {name for name, _source in mutation_sources}
    assert not failures, "\n".join(failures)
    assert len(outcomes) == cases_expected
    assert all(
        outcome in {"miss", "admitted", "typed-outcome", "typed-rejection"}
        for outcome in outcomes.values()
    ), (
        "recursive mutation cases did not each take exactly one admission branch: "
        + "; ".join(
            f"{case}={outcome}" for case, outcome in outcomes.items()
        )
    )
    if not exhaustive_sweep:
        nonfinite_outcomes = [
            outcome
            for case, outcome in outcomes.items()
            if case.endswith(" non-finite")
        ]
        assert len(nonfinite_outcomes) == 1
        assert nonfinite_outcomes[0] in {"miss", "typed-rejection"}
    assert "miss" in outcomes.values()
    assert any(
        outcome in {"admitted", "typed-outcome"}
        for outcome in outcomes.values()
    )
    if artifact == "equilibrium_post_record":
        source_species = sorted(baseline["last_vapor_pressures_source"])[0]
        admitted_source_path = (
            "encoded-row: root.last_vapor_pressures_source"
            f"[key={source_species!r}] delete"
        )
        assert outcomes[admitted_source_path] == "admitted"
        source_reaction_path = (
            "encoded-row: "
            "root.last_vapor_pressure_diagnostic.source_reaction_fO2_bar"
        )
        assert outcomes[f"{source_reaction_path} bool"] == "miss"
        high_t_cap_path = (
            "encoded-row: "
            "root.last_vapor_pressure_diagnostic.high_t_melt_activity."
            "vaporock_cap_K wrong-scalar"
        )
        assert outcomes[high_t_cap_path] == "miss"
    else:
        admitted_step_down_path = (
            "real-gate-step-down-output: "
            "root.curve.gate_provider_step_down.failed_providers[0].status delete"
        )
        assert outcomes[admitted_step_down_path] == "admitted"
        realized_provider_path = (
            "real-gate-step-down-output: "
            "root.curve.gate_provider_step_down.realized_provider delete"
        )
        assert outcomes[realized_provider_path] == "miss"


def _assert_pt0_store_writer_admission_boundaries(
    tmp_path: Path,
    *,
    key: Mapping[str, Any],
    valid_payload: Mapping[str, Any],
) -> None:
    artifact = "equilibrium_post_record"
    disallowed_payload = copy.deepcopy(dict(valid_payload))
    disallowed_payload["last_vapor_pressures_source"] = {
        "Na": "builtin_fallback"
    }
    disallowed_payload["authority"]["vapor_pressure"][
        "fallback_allowed"
    ] = False
    for persistent_enabled in (False, True):
        db_path = (
            tmp_path / f"strict-writer-admission-{persistent_enabled}.sqlite"
            if persistent_enabled
            else None
        )
        store = PT0DeterminismStore(
            "capture",
            db_path=db_path,
            strict_vapor_gate=True,
        )
        with pytest.raises(GrindSourceGateError, match="builtin_fallback"):
            store._store(
                artifact,
                key,
                disallowed_payload,
                law_disclosures=[],
            )
        with pytest.raises(RuntimeError, match="typed row authority metadata"):
            store._store(artifact, key, 7, law_disclosures=[])
        key_hash = _key_hash(dict(key))
        if persistent_enabled:
            assert store.entries == {}
            assert _persistent_artifact_count(db_path, artifact) == 0
            assert store.persistent_store is not None
            assert store.persistent_store.get(
                artifact=artifact,
                key=key,
                key_bytes=canonical_json_bytes(key),
                key_hash=key_hash,
            ) is None
        else:
            assert store.entries == {}
            assert store._lookup_optional(artifact, key) is None
        assert store.live_fills == 0
        assert store.last_cache_state is None
        if db_path is not None:
            assert _persistent_artifact_count(db_path, artifact) == 0

    memory = PT0DeterminismStore("capture")
    with pytest.raises(RuntimeError, match="typed row authority metadata"):
        memory._store(artifact, key, 7, law_disclosures=[])
    assert memory.entries == {}
    assert memory.capture_sequence == []
    assert memory.live_fills == 0
    assert memory.last_cache_state is None

    db_path = tmp_path / "non-strict-scalar-writer-admission.sqlite"
    persistent = PT0DeterminismStore("capture", db_path=db_path)
    with pytest.raises(RuntimeError, match="typed row authority metadata"):
        persistent._store(artifact, key, 7, law_disclosures=[])
    assert persistent.entries == {}
    assert persistent.capture_sequence == []
    assert persistent.live_fills == 0
    assert _persistent_artifact_count(db_path, artifact) == 0
    assert persistent.persistent_store is not None
    key_bytes = canonical_json_bytes(key)
    assert persistent.persistent_store.get(
        artifact=artifact,
        key=key,
        key_bytes=key_bytes,
        key_hash=rrd._sha256(key_bytes),
    ) is None


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_pt0_fresh_write_categories_respect_store_admission(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = "equilibrium_post_record"
    db_path = (
        tmp_path / f"r81-fresh-payload-{persistent}.sqlite"
        if persistent
        else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    original_projection = rrd.canonical_replay_output_projection
    valid_payload = original_projection(artifact, sim, result)

    invalid_authority = copy.deepcopy(valid_payload)
    invalid_authority["authority"]["schema"] = "invalid-schema"
    with monkeypatch.context() as patch:
        patch.setattr(
            rrd,
            "canonical_replay_output_projection",
            lambda *_args: copy.deepcopy(invalid_authority),
        )
        with pytest.raises(RuntimeError, match="reduced-real-authority-v1"):
            capture.capture_equilibrium(sim, result)

    assert capture.entries == {}
    assert capture.capture_sequence == []
    assert capture._lookup_optional(artifact, key) is None
    if persistent:
        assert _persistent_artifact_count(db_path, artifact) == 0
    with monkeypatch.context() as patch:
        patch.setattr(
            rrd,
            "canonical_replay_output_projection",
            lambda *_args: copy.deepcopy(invalid_authority),
        )
        with pytest.raises(RuntimeError, match="reduced-real-authority-v1"):
            capture.capture_equilibrium(sim, result)
    assert capture.entries == {}
    assert capture.last_cache_state is None
    if persistent:
        assert _persistent_artifact_count(db_path, artifact) == 0

    uncacheable_key_store = PT0DeterminismStore(
        "capture",
        db_path=(
            tmp_path / f"r82-nonfinite-model-{persistent}.sqlite"
            if persistent
            else None
        ),
    )
    nonfinite_model_key = copy.deepcopy(key)
    nonfinite_model_key["model"]["mode"] = math.inf
    with pytest.raises(rrd.UncacheableKey):
        uncacheable_key_store._store(
            artifact,
            nonfinite_model_key,
            valid_payload,
            law_disclosures=[],
        )
    assert uncacheable_key_store.entries == {}
    assert uncacheable_key_store.capture_sequence == []
    if persistent:
        assert _persistent_artifact_count(
            uncacheable_key_store.persistent_path,
            artifact,
        ) == 0

    nonfinite_sulfur_key_store = PT0DeterminismStore(
        "capture",
        db_path=(
            tmp_path / f"r84-nonfinite-sulfur-{persistent}.sqlite"
            if persistent
            else None
        ),
    )
    nonfinite_sulfur_key = copy.deepcopy(key)
    nonfinite_sulfur_key["sulfur_side"]["inventory"] = {
        "salt_phase": {"CaSO4": math.inf}
    }
    with pytest.raises(rrd.UncacheableKey):
        nonfinite_sulfur_key_store._store(
            artifact,
            nonfinite_sulfur_key,
            valid_payload,
            law_disclosures=[],
        )
    assert nonfinite_sulfur_key_store.entries == {}
    assert nonfinite_sulfur_key_store.capture_sequence == []
    if persistent:
        assert _persistent_artifact_count(
            nonfinite_sulfur_key_store.persistent_path,
            artifact,
        ) == 0

    nonfinite_sulfur_reader = PT0DeterminismStore(
        "replay",
        db_path=(
            tmp_path / f"r84-nonfinite-sulfur-read-{persistent}.sqlite"
            if persistent
            else None
        ),
    )
    with monkeypatch.context() as patch:
        if persistent:
            assert nonfinite_sulfur_reader.persistent_store is not None

            def unexpected_pt1_read(*_args: Any, **_kwargs: Any) -> Any:
                pytest.fail("unindexable key opened the PT-1 database")

            patch.setattr(
                nonfinite_sulfur_reader.persistent_store,
                "_connect",
                unexpected_pt1_read,
            )
        else:
            def unexpected_memory_read(*_args: Any, **_kwargs: Any) -> Any:
                pytest.fail("unindexable key reached the PT-0 memory store")

            patch.setattr(
                nonfinite_sulfur_reader,
                "_entry_for_key",
                unexpected_memory_read,
            )
        assert (
            nonfinite_sulfur_reader._lookup_optional(
                artifact,
                nonfinite_sulfur_key,
            )
            is None
        )

    nonfinite_sulfur_capture = PT0DeterminismStore(
        "capture",
        db_path=(
            tmp_path / f"r84-nonfinite-sulfur-capture-{persistent}.sqlite"
            if persistent
            else None
        ),
    )
    nonfinite_sulfur_sim, nonfinite_sulfur_result = (
        _pt0_equilibrium_capture_context(nonfinite_sulfur_capture)
    )
    nonfinite_capture_key = nonfinite_sulfur_capture._equilibrium_key(
        nonfinite_sulfur_sim
    )
    matching_dependencies = rrd.dependency_vector_from_replay_key(
        nonfinite_capture_key
    )
    assert matching_dependencies is not None
    nonfinite_capture_key["sulfur_side"]["inventory"] = {
        "salt_phase": {"CaSO4": math.inf}
    }
    with monkeypatch.context() as patch:
        patch.setattr(
            nonfinite_sulfur_capture,
            "_equilibrium_key",
            lambda _sim: copy.deepcopy(nonfinite_capture_key),
        )
        patch.setattr(
            rrd,
            "record_dependency_vector",
            lambda *_args, **_kwargs: matching_dependencies,
        )
        nonfinite_sulfur_capture.capture_equilibrium(
            nonfinite_sulfur_sim,
            nonfinite_sulfur_result,
        )
    assert nonfinite_sulfur_capture.entries == {}
    assert nonfinite_sulfur_capture.capture_sequence == []
    if persistent:
        assert _persistent_artifact_count(
            nonfinite_sulfur_capture.persistent_path,
            artifact,
        ) == 0
    sulfur_skip_notice = getattr(
        nonfinite_sulfur_sim,
        rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE,
    )[0]
    assert sulfur_skip_notice["kind"] == "reduced_real_cache_write_skipped"
    assert sulfur_skip_notice["category"] == "invalid-input"

    invalid_notice_store = PT0DeterminismStore(
        "capture",
        db_path=(
            tmp_path / f"r82-invalid-repair-notice-{persistent}.sqlite"
            if persistent
            else None
        ),
    )
    invalid_notices = [{"kind": "valid"}, None]
    with pytest.raises(rrd.UncacheablePayload):
        invalid_notice_store._store(
            artifact,
            key,
            valid_payload,
            repair_notices=invalid_notices,
            law_disclosures=[],
        )
    assert invalid_notice_store.entries == {}
    assert invalid_notice_store.capture_sequence == []
    if persistent:
        assert _persistent_artifact_count(
            invalid_notice_store.persistent_path,
            artifact,
        ) == 0
    invalid_notice_sim, invalid_notice_result = _pt0_equilibrium_capture_context(
        invalid_notice_store
    )
    invalid_notice_store.capture_equilibrium(
        invalid_notice_sim,
        invalid_notice_result,
        repair_notices=invalid_notices,
    )
    assert invalid_notice_store.capture_sequence == []
    assert getattr(
        invalid_notice_sim,
        rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE,
    )[0]["category"] == "invalid-payload"

    nonfinite_store = PT0DeterminismStore(
        "capture",
        db_path=(
            tmp_path / f"r81-nonfinite-{persistent}.sqlite"
            if persistent
            else None
        ),
    )
    nonfinite_sim, nonfinite_result = _pt0_equilibrium_capture_context(
        nonfinite_store
    )
    nonfinite_key = nonfinite_store._equilibrium_key(nonfinite_sim)
    nonfinite_payload = original_projection(
        artifact,
        nonfinite_sim,
        nonfinite_result,
    )
    nonfinite_payload["equilibrium_result"]["vapor_pressures_Pa"][
        "SiO"
    ] = math.inf
    with pytest.raises(rrd.UncacheablePayload):
        nonfinite_store._store(
            artifact,
            nonfinite_key,
            nonfinite_payload,
            law_disclosures=[],
        )
    with monkeypatch.context() as patch:
        patch.setattr(
            rrd,
            "canonical_replay_output_projection",
            lambda *_args: copy.deepcopy(nonfinite_payload),
        )
        nonfinite_store.capture_equilibrium(
            nonfinite_sim,
            nonfinite_result,
        )
    assert nonfinite_store.entries == {}
    assert nonfinite_store.capture_sequence == []
    assert nonfinite_store.last_cache_state is None
    if persistent:
        assert _persistent_artifact_count(
            nonfinite_store.persistent_path,
            artifact,
        ) == 0
    skipped_notice = getattr(
        nonfinite_sim,
        rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE,
    )[0]
    assert skipped_notice["kind"] == "reduced_real_cache_write_skipped"
    assert skipped_notice["category"] == "invalid-payload"

    projected_nonfinite_store = PT0DeterminismStore(
        "capture",
        db_path=(
            tmp_path / f"r83-projected-nonfinite-{persistent}.sqlite"
            if persistent
            else None
        ),
    )
    projected_nonfinite_sim, projected_nonfinite_result = (
        _pt0_equilibrium_capture_context(projected_nonfinite_store)
    )
    projected_nonfinite_result.vapor_pressures_Pa["SiO"] = math.inf
    projected_nonfinite_store.capture_equilibrium(
        projected_nonfinite_sim,
        projected_nonfinite_result,
    )
    assert projected_nonfinite_store.entries == {}
    assert projected_nonfinite_store.capture_sequence == []
    assert projected_nonfinite_store.last_cache_state is None
    if persistent:
        assert _persistent_artifact_count(
            projected_nonfinite_store.persistent_path,
            artifact,
        ) == 0
    projected_nonfinite_notice = getattr(
        projected_nonfinite_sim,
        rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE,
    )[0]
    assert projected_nonfinite_notice["kind"] == "reduced_real_cache_write_skipped"
    assert projected_nonfinite_notice["category"] == "invalid-payload"

    nonfinite_notice_store = PT0DeterminismStore(
        "capture",
        db_path=(
            tmp_path / f"r83-nonfinite-repair-notice-{persistent}.sqlite"
            if persistent
            else None
        ),
    )
    nonfinite_notice_sim, nonfinite_notice_result = (
        _pt0_equilibrium_capture_context(nonfinite_notice_store)
    )
    nonfinite_notice_key = nonfinite_notice_store._equilibrium_key(
        nonfinite_notice_sim
    )
    nonfinite_notices = [{"value": math.inf}]
    with pytest.raises(rrd.UncacheablePayload):
        nonfinite_notice_store._store(
            artifact,
            nonfinite_notice_key,
            original_projection(
                artifact,
                nonfinite_notice_sim,
                nonfinite_notice_result,
            ),
            repair_notices=nonfinite_notices,
            law_disclosures=[],
        )
    assert nonfinite_notice_store.entries == {}
    assert nonfinite_notice_store.capture_sequence == []
    if persistent:
        assert _persistent_artifact_count(
            nonfinite_notice_store.persistent_path,
            artifact,
        ) == 0
    nonfinite_notice_store.capture_equilibrium(
        nonfinite_notice_sim,
        nonfinite_notice_result,
        repair_notices=nonfinite_notices,
    )
    assert nonfinite_notice_store.entries == {}
    assert nonfinite_notice_store.capture_sequence == []
    assert nonfinite_notice_store.last_cache_state is None
    if persistent:
        assert _persistent_artifact_count(
            nonfinite_notice_store.persistent_path,
            artifact,
        ) == 0
    nonfinite_notice = getattr(
        nonfinite_notice_sim,
        rrd.REPAIR_NOTICE_COLLECTOR_ATTRIBUTE,
    )[0]
    assert nonfinite_notice["kind"] == "reduced_real_cache_write_skipped"
    assert nonfinite_notice["category"] == "invalid-payload"

    strict_store = PT0DeterminismStore(
        "capture",
        db_path=(
            tmp_path / f"r81-strict-{persistent}.sqlite"
            if persistent
            else None
        ),
        strict_vapor_gate=True,
    )
    strict_sim, strict_result = _pt0_equilibrium_capture_context(strict_store)
    strict_payload = original_projection(
        artifact,
        strict_sim,
        strict_result,
    )
    strict_payload["last_vapor_pressures_source"] = {
        "Na": "builtin_fallback"
    }
    strict_payload["authority"]["vapor_pressure"][
        "fallback_allowed"
    ] = False
    with monkeypatch.context() as patch:
        patch.setattr(
            rrd,
            "canonical_replay_output_projection",
            lambda *_args: copy.deepcopy(strict_payload),
        )
        with pytest.raises(GrindSourceGateError, match="builtin_fallback"):
            strict_store.capture_equilibrium(strict_sim, strict_result)
    assert strict_store.entries == {}
    assert strict_store.capture_sequence == []
    assert strict_store.last_cache_state is None
    if persistent:
        assert _persistent_artifact_count(
            strict_store.persistent_path,
            artifact,
        ) == 0


def test_pt1_put_refuses_nonfinite_fresh_equilibrium_payload_before_write(
    tmp_path: Path,
) -> None:
    artifact = "equilibrium_post_record"
    key_store = PT0DeterminismStore("capture")
    sim, result = _pt0_equilibrium_capture_context(key_store)
    key = key_store._equilibrium_key(sim)
    payload = rrd.canonical_replay_output_projection(artifact, sim, result)
    payload["equilibrium_result"]["vapor_pressures_Pa"]["SiO"] = math.inf
    key_bytes = canonical_json_bytes(key)
    key_hash = rrd._sha256(key_bytes)
    payload_bytes = rrd._payload_integrity_bytes(payload)
    payload_hash = rrd._sha256(payload_bytes)
    physics_bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    physics_bucket_bytes = canonical_json_bytes(physics_bucket_key)
    db_path = tmp_path / "pt1-nonfinite-fresh-equilibrium.db"
    store = PT1PersistentEquilibriumStore(db_path)

    with pytest.raises(rrd.UncacheablePayload):
        store.put(
            artifact=artifact,
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=payload_hash,
            repair_notices_json="[]",
            physics_bucket_key=physics_bucket_key,
            physics_bucket_bytes=physics_bucket_bytes,
            physics_bucket_hash=rrd._sha256(physics_bucket_bytes),
        )

    assert _persistent_artifact_count(db_path, artifact) == 0


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_pt0_fresh_unrecognized_backend_identity_respects_store_admission(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = "equilibrium_post_record"
    db_path = (
        tmp_path / f"unrecognized-backend-{persistent}.sqlite"
        if persistent
        else None
    )
    capture = PT0DeterminismStore("capture", db_path=db_path)
    sim, result = _pt0_equilibrium_capture_context(capture)
    key = capture._equilibrium_key(sim)
    original_projection = rrd.canonical_replay_output_projection
    invalid_payload = original_projection(artifact, sim, result)
    invalid_payload["authority"]["backend"]["backend_name"] = "UnknownBackend"

    with monkeypatch.context() as patch:
        patch.setattr(
            rrd,
            "canonical_replay_output_projection",
            lambda *_args: copy.deepcopy(invalid_payload),
        )
        with pytest.raises(
            RuntimeError,
            match="row-validated real backend identity.*unrecognized",
        ):
            capture.capture_equilibrium(sim, result)

    assert capture.entries == {}
    assert capture.capture_sequence == []
    assert capture._lookup_optional(artifact, key) is None
    if persistent:
        assert _persistent_artifact_count(db_path, artifact) == 0
    with monkeypatch.context() as patch:
        patch.setattr(
            rrd,
            "canonical_replay_output_projection",
            lambda *_args: copy.deepcopy(invalid_payload),
        )
        with pytest.raises(
            RuntimeError,
            match="row-validated real backend identity.*unrecognized",
        ):
            capture.capture_equilibrium(sim, result)
    assert capture.entries == {}
    assert capture.last_cache_state is None

    if persistent:
        assert _persistent_artifact_count(db_path, artifact) == 0


def _r84_differential_equilibrium_input(
    family: RealBackendFamily,
    provider_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    store = PT0DeterminismStore("capture")
    sim = _build_pt0_sim(store)
    backend_type = type(
        f"R84{family.name.title()}Backend",
        (RealBackendAuthority,),
        {"real_backend_family": family},
    )
    backend = backend_type()
    provider = _CountingSilicateEquilibriumProvider(
        provider_id=provider_id,
        engine_version="r84-differential",
    )
    provider._backend = backend
    sim.backend = backend
    sim._chem_registry.register(
        provider,
        [ChemistryIntent.SILICATE_EQUILIBRIUM],
    )
    result = EquilibriumResult(
        temperature_C=sim.melt.temperature_C,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
        phase_assemblage_available=False,
        status="ok",
    )
    key = store._equilibrium_key(sim)
    key["controls"]["log_fO2"] = 5e-324
    key["controls"]["vapor_transport_pO2_bar"] = 1e308
    payload = rrd.canonical_replay_output_projection(
        "equilibrium_post_record",
        sim,
        result,
    )
    return key, payload


def _r84_wide_finite_key(key: dict[str, Any]) -> dict[str, Any]:
    wide_key = copy.deepcopy(key)
    controls = wide_key["controls"]
    controls.update(
        {
            "T_K": 1e308,
            "log_fO2": 5e-324,
            "pressure_bar": 1e308,
            "pO2_bar": 1e308,
            "vapor_transport_pO2_bar": 1e308,
        }
    )
    species = wide_key["composition_mol_fraction"][0][0]
    wide_key["composition_mol_fraction"][0] = (species, 1e308)
    wide_key["sulfur_side"]["S_input_ppm"] = 1e308
    wide_key["sulfur_side"]["inventory"] = {"r84-probe": 1e308}
    wide_key["model"]["r84_finite_field"] = 1e308
    return wide_key


def test_cache_acceptance_and_bytes_match_r84_parent_table(
    tmp_path: Path,
) -> None:
    parent_table = {
        # The controller derived these four accepted rows by probing parent
        # 3f329c757; see worker report for the probe and output.
        "gate-wide-finite": (
            "accepted",
            "0e2b3a9a08870daacfbd81c0f23e7eb3379a13ad59f50ab24e3cbfe3b9c1abd2",
            # Re-derived after SR23 removed is_liquidus_floor from persisted
            # curves; floor identity is now derived from source.
            "ec81b7eb5da670f8fc2070e5843a17aa522c83f19942708e4f265fe1c1178146",
        ),
        "equilibrium-alphamelts": (
            "accepted",
            "712c393bf3109cd822f1ecb6dd32409a180098771a43b5e2a2b7060c17b962ee",
            "e128802c3159d2b633dbeca1f781030f6f392007ee68796f83b92cfb33805f2c",
        ),
        "equilibrium-thermoengine": (
            "accepted",
            "32fdc3b34c5499a324a550a4629774446dc533d5d1501ed2dbad9d5c07b7b195",
            "eea8b4b05c68cd32b3c7391c0b5c95a64bccbf8c633de35cef305c918cbad00b",
        ),
        "equilibrium-magemin": (
            "accepted",
            "2089cbb42619ad19697341001bae627c4fd7c911a15fc3a2e3c1743c7f2b6f40",
            "0be0278e1141cbc0ef6aacfe187675770451a6a7690554a5d8f5491c7d1c8b67",
        ),
    }
    gate_key = _r84_wide_finite_key(_freeze_gate_key())
    cases: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {
        "gate-wide-finite": (
            "freeze_gate_curve",
            gate_key,
            _valid_test_gate_payload(),
        ),
    }
    for case_name, family, provider_id in (
        (
            "equilibrium-alphamelts",
            RealBackendFamily.ALPHAMELTS,
            "alphamelts-diagnostic",
        ),
        (
            "equilibrium-thermoengine",
            RealBackendFamily.THERMOENGINE,
            "alphamelts-diagnostic",
        ),
        (
            "equilibrium-magemin",
            RealBackendFamily.MAGEMIN,
            "magemin-shadow",
        ),
    ):
        key, payload = _r84_differential_equilibrium_input(
            family,
            provider_id,
        )
        key = _r84_wide_finite_key(key)
        cases[case_name] = ("equilibrium_post_record", key, payload)

    assert set(cases) == set(parent_table)
    for case_name, (artifact, key, payload) in cases.items():
        db_path = tmp_path / f"{case_name}.sqlite"
        store = PT0DeterminismStore("capture", db_path=db_path)
        key_bytes = canonical_json_bytes(key)
        key_hash = rrd._sha256(key_bytes)
        payload_bytes = canonical_json_bytes(payload)
        store._store(
            artifact,
            key,
            payload,
            law_disclosures=[],
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                f"SELECT key_bytes, payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert row is not None
        stored_key_bytes, stored_payload_bytes = bytes(row[0]), bytes(row[1])
        assert stored_key_bytes == key_bytes
        assert stored_payload_bytes == payload_bytes
        assert parent_table[case_name] == (
            "accepted",
            hashlib.sha256(stored_key_bytes).hexdigest(),
            hashlib.sha256(stored_payload_bytes).hexdigest(),
        )

    internal_capture = PT0DeterminismStore(
        "capture",
        db_path=tmp_path / "internal-analytical-capture.sqlite",
    )
    internal_sim = _build_pt0_sim(internal_capture)
    internal_sim.start_campaign(CampaignPhase.C2A_STAGED)
    internal_failed_result = EquilibriumResult(
        temperature_C=internal_sim.melt.temperature_C,
        pressure_bar=internal_sim.melt.p_total_mbar / 1000.0,
        liquid_fraction=None,
        phase_assemblage_available=False,
        status="unavailable",
    )
    internal_result = EquilibriumResult(
        temperature_C=internal_sim.melt.temperature_C,
        pressure_bar=internal_sim.melt.p_total_mbar / 1000.0,
        liquid_fraction=None,
        phase_assemblage_available=False,
        status="ok",
    )
    internal_capture.capture_equilibrium(
        internal_sim,
        internal_failed_result,
    )
    # The parent's unchanged internal-provider test pins this loud refusal;
    # it is separate from the controller's accepted-row byte table.
    with pytest.raises(RuntimeError, match="internal-analytical"):
        internal_capture.capture_equilibrium(internal_sim, internal_result)
    assert internal_capture.summary()["entries"] == 0
    assert internal_capture.summary()["capture_calls"] == 0
    assert _persistent_artifact_count(
        tmp_path / "internal-analytical-capture.sqlite",
        "equilibrium_post_record",
    ) == 0


class _MemoryInterpolationCandidates:
    def __init__(self, capture: PT0DeterminismStore) -> None:
        self.capture = capture

    def _get_with_decoded(self, **_kwargs: Any) -> None:
        return None

    def _get_by_physics_bucket(self, **_kwargs: Any) -> None:
        return None

    def _get_by_physics_ladder_bucket(self, **_kwargs: Any) -> None:
        return None

    def list_interpolation_candidates(
        self,
        *,
        artifact: str,
        replay_scope_sha256: str,
        exclude_key_hash: str | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        return self._list_interpolation_candidates(
            artifact=artifact,
            replay_scope_sha256=replay_scope_sha256,
            exclude_key_hash=exclude_key_hash,
            **kwargs,
        )

    def _list_interpolation_candidates(
        self,
        *,
        artifact: str,
        replay_scope_sha256: str,
        exclude_key_hash: str | None = None,
        **_kwargs: Any,
    ) -> list[dict[str, Any]]:
        rows = []
        for entry in self.capture._entries.values():
            if (
                entry.get("artifact") != artifact
                or entry.get("key_hash") == exclude_key_hash
            ):
                continue
            bucket = canonical_physics_bucket_key_from_replay_key(entry["key"])
            if rrd._replay_scope_hash(bucket) == replay_scope_sha256:
                rows.append(copy.deepcopy(entry))
        return rows


@pytest.mark.parametrize("persistent", (False, True), ids=("memory", "pt1"))
def test_real_interpolated_payload_recursive_mutations_use_admission_and_replay(
    tmp_path: Path,
    persistent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-flux consumers retain recursive admission checks for interpolation."""
    import simulator.reduced_real_cache_interpolation as interpolation

    db_path = tmp_path / "recursive-interpolation.sqlite"
    capture = PT0DeterminismStore(
        "capture",
        db_path=db_path if persistent else None,
    )
    interpolation_pO2_bar = 1.0e-8
    _capture_recursive_equilibrium_row(
        capture,
        temperature_K=1599.0,
        commanded_pO2_bar=interpolation_pO2_bar,
    )
    _capture_recursive_equilibrium_row(
        capture,
        temperature_K=1601.0,
        commanded_pO2_bar=interpolation_pO2_bar,
    )
    production_attempt = interpolation.attempt_cached_interpolation
    query_sim, _ = _pt0_equilibrium_capture_context(capture)
    query_sim.melt.temperature_C = 1600.0 - CELSIUS_TO_KELVIN_OFFSET
    query_sim._commanded_pO2_bar = lambda: interpolation_pO2_bar
    query_sim._vapor_pressure_dispatch_pO2_bar = lambda: interpolation_pO2_bar
    query_sim.melt.fO2_log = -9.0
    if hasattr(query_sim.melt, "melt_fO2_log"):
        query_sim.melt.melt_fO2_log = -9.0
    _configure_recursive_gate_sim(query_sim, monkeypatch)
    query_key = capture._equilibrium_key(query_sim)
    assert capture._equilibrium_key(query_sim) == query_key
    if persistent:
        assert capture.persistent_store is not None
        candidates = capture.persistent_store.list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=interpolation.replay_scope_for_interpolation(
                query_key
            ),
            exclude_key_hash=_key_hash(query_key),
        )
    else:
        candidates = _MemoryInterpolationCandidates(
            capture
        )._list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=interpolation.replay_scope_for_interpolation(
                query_key
            ),
            exclude_key_hash=_key_hash(query_key),
        )
    attempt = production_attempt(query_key, candidates)
    if attempt is None:
        neighbors = interpolation.greedy_nearest_neighbors(query_key, candidates)
        gate = interpolation.interpolation_validity_gate(query_key, neighbors)
        weight_info = interpolation.barycentric_interpolation_weights(
            query_key,
            neighbors,
        )
        dependency_matches = [
            rrd.replay_dependency_vectors_match(query_key, candidate["key"])
            for candidate in candidates
        ]
        pytest.fail(
            "production captures did not synthesize interpolation: "
            f"candidates={len(candidates)}, neighbors={len(neighbors)}, "
            f"dependency_matches={dependency_matches}, gate={gate}, "
            f"weight_info={weight_info}"
        )
    baseline = copy.deepcopy(attempt["payload"])
    synthesized_result = baseline["equilibrium_result"]
    assert not {"phases_present", "phase_thermo"} & set(synthesized_result)
    assert rrd._INTERPOLATED_EQUILIBRIUM_REQUIRED_FIELDS <= set(
        synthesized_result
    )
    assert rrd._admission_rejection(
        "equilibrium_post_record",
        baseline,
        payload_codec_version=rrd._payload_codec_version(
            "equilibrium_post_record"
        ),
        keys=(query_key,),
        interpolation_synthesized=True,
    ) is None

    if not persistent:
        capture.persistent_store = _MemoryInterpolationCandidates(capture)
    capture.cache_tier_ceiling = "cached_interpolated"
    monkeypatch.setattr(capture, "_entry_for_physics_bucket", lambda *_a, **_k: None)
    monkeypatch.setattr(
        capture,
        "_entry_for_physics_ladder_bucket",
        lambda *_a, **_k: None,
    )
    production_admission = rrd._decode_payload_for_admission
    interpolation_admission_keys: list[tuple[Mapping[str, Any], ...]] = []

    def observe_interpolation_admission_keys(
        artifact: str,
        payload: Any,
        **kwargs: Any,
    ) -> Any:
        if kwargs.get("interpolation_synthesized"):
            interpolation_admission_keys.append(tuple(kwargs.get("keys", ())))
        return production_admission(artifact, payload, **kwargs)

    monkeypatch.setattr(
        rrd,
        "_decode_payload_for_admission",
        observe_interpolation_admission_keys,
    )

    def lookup_nonflux() -> EquilibriumResult | None:
        return capture._lookup_optional(
            "equilibrium_post_record",
            query_key,
            physics_bucket_key=canonical_physics_bucket_key_from_replay_key(
                query_key
            ),
            sim=query_sim,
            return_decoded=True,
            flux_consumer=False,
        )

    baseline_result = lookup_nonflux()
    assert isinstance(
        baseline_result,
        rrd._DecodedEquilibriumReplayPayload,
    )
    assert isinstance(baseline_result.result, EquilibriumResult)
    assert capture.hits == 1
    assert capture.last_cache_state == "cached_interpolated"
    capture._equilibrium_from_payload(query_sim, baseline_result)
    _exercise_sio_yield_report_diagnostic(query_sim)
    mutation_sources = [("synthesized-row", copy.deepcopy(baseline))]
    mutation_paths = [
        (source_name, mutation_baseline, path, value)
        for source_name, mutation_baseline in mutation_sources
        for path, value in _recursive_payload_paths(mutation_baseline)
    ]
    outcomes: dict[str, str] = {}
    failures: list[str] = []
    cases_expected = 0
    executed_sources: set[str] = set()
    for source_name, mutation_baseline, path, value in mutation_paths:
        executed_sources.add(source_name)
        mutations: list[tuple[str, Any]] = []
        if path:
            mutations.append(("delete", None))
        mutations.extend(
            (
                ("wrong-scalar", _recursive_mutation_value(value)),
                ("none", None),
            )
        )
        if path[-1:] == ("source_reaction_fO2_bar",):
            mutations.append(("bool", True))
        if len(path) == 2 and _is_sio_report_diagnostic_path(path):
            mutations.append(("scalar-map", 7))
        for mutation, replacement in mutations:
            cases_expected += 1
            case_name = (
                f"{source_name}: {_recursive_path_label(path)} {mutation}"
            )
            mutated_attempt = copy.deepcopy(attempt)
            mutated_attempt["payload"] = _mutate_recursive_payload(
                mutation_baseline,
                path,
                mutation,
                replacement,
            )
            monkeypatch.setattr(
                interpolation,
                "attempt_cached_interpolation",
                lambda *_a, _attempt=mutated_attempt, **_k: copy.deepcopy(
                    _attempt
                ),
            )
            capture.hits = 0
            capture.misses.clear()
            capture.replay_sequence.clear()
            capture.capture_sequence.clear()
            capture.cache_events.clear()
            capture.last_cache_state = None
            capture._accepted_hit_disclosures = None
            before_disclosures = _accepted_hit_disclosures_for_test(capture)
            result = lookup_nonflux()
            if result is None:
                outcomes[case_name] = "miss"
                if capture.hits != 0:
                    failures.append(
                        f"{case_name}: rejected interpolation changed hits"
                    )
                if capture.last_cache_state is not None:
                    failures.append(
                        f"{case_name}: rejected interpolation changed cache state"
                    )
                if capture.replay_sequence or capture.cache_events:
                    failures.append(
                        f"{case_name}: rejected interpolation emitted replay events"
                    )
                if _accepted_hit_disclosures_for_test(capture) != before_disclosures:
                    failures.append(f"{case_name}: rejected interpolation changed disclosures")
            else:
                outcomes[case_name] = "admitted"
                if not isinstance(
                    result,
                    rrd._DecodedEquilibriumReplayPayload,
                ):
                    failures.append(f"{case_name}: admitted result has wrong type")
                if capture.hits != 1:
                    failures.append(
                        f"{case_name}: admitted interpolation recorded "
                        f"{capture.hits} hits"
                    )
                if capture.last_cache_state != "cached_interpolated":
                    failures.append(
                        f"{case_name}: admitted interpolation did not record its tier"
                    )
                if len(capture.replay_sequence) != 1 or len(capture.cache_events) != 1:
                    failures.append(
                        f"{case_name}: admitted interpolation omitted replay events"
                    )
                try:
                    capture._equilibrium_from_payload(query_sim, result)
                    _exercise_sio_yield_report_diagnostic(query_sim)
                except Exception as exc:
                    failures.append(
                        f"{case_name}: SiO report consumer raised "
                        f"{type(exc).__name__}: {exc}"
                    )
            monkeypatch.setattr(
                interpolation,
                "attempt_cached_interpolation",
                production_attempt,
            )
            capture.hits = 0
            capture.misses.clear()
            capture.replay_sequence.clear()
            capture.capture_sequence.clear()
            capture.cache_events.clear()
            capture.last_cache_state = None
            capture._accepted_hit_disclosures = None
            restored_result = lookup_nonflux()
            if not isinstance(
                restored_result,
                rrd._DecodedEquilibriumReplayPayload,
            ):
                failures.append(f"{case_name}: restored interpolation missed")
            if capture.hits != 1:
                failures.append(f"{case_name}: restored interpolation hit {capture.hits} times")
            if capture.last_cache_state != "cached_interpolated":
                failures.append(f"{case_name}: restored interpolation used the wrong tier")
            if (
                len(path) == 2
                and _is_sio_report_diagnostic_path(path)
            ):
                try:
                    capture._equilibrium_from_payload(query_sim, restored_result)
                    _exercise_sio_yield_report_diagnostic(query_sim)
                except Exception as exc:
                    failures.append(
                        f"{case_name}: SiO report consumer raised "
                        f"{type(exc).__name__}: {exc}"
                    )

    assert len(outcomes) == cases_expected
    assert executed_sources == {name for name, _source in mutation_sources}
    assert outcomes
    assert set(outcomes.values()).issubset({"miss", "admitted"})
    assert "miss" in outcomes.values()
    assert "admitted" in outcomes.values()
    assert not failures, "\n".join(failures)
    assert interpolation_admission_keys
    assert all(
        len(keys) == 1
        and canonical_json_bytes(keys[0]) == canonical_json_bytes(query_key)
        for keys in interpolation_admission_keys
    )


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


@pytest.mark.parametrize("artifact", ("equilibrium_post_record", "freeze_gate_curve"))
@pytest.mark.parametrize("payload", (7, [], None), ids=("integer", "list", "null"))
def test_strict_pt1_put_policy_refuses_checksum_valid_non_mapping_payload(
    tmp_path: Path,
    artifact: str,
    payload: Any,
) -> None:
    key = (
        _strict_vapor_key()
        if artifact == "equilibrium_post_record"
        else _freeze_gate_key()
    )
    if artifact == "freeze_gate_curve":
        key.pop("vapor_pressure_provider_selection", None)
        assert key.get("vapor_pressure_provider_selection") is None
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(payload)
    db_path = tmp_path / (
        f"strict-pt1-non-mapping-write-{artifact}-{type(payload).__name__}.sqlite"
    )
    store = rrd.PT1PersistentEquilibriumStore(db_path, strict_vapor_gate=True)

    with pytest.raises(GrindSourceGateError, match="payload must be a mapping"):
        store.put(
            artifact=artifact,
            key=key,
            key_bytes=key_bytes,
            key_hash=hashlib.sha256(key_bytes).hexdigest(),
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
        )

    assert _persistent_artifact_count(db_path, artifact) == 0
    assert store.get(
        artifact=artifact,
        key=key,
        key_bytes=key_bytes,
        key_hash=hashlib.sha256(key_bytes).hexdigest(),
    ) is None


def test_strict_pt1_put_rejects_bad_checksum_before_fallback_policy(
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
    db_path = tmp_path / "strict-pt1-bad-checksum-fallback.sqlite"
    store = rrd.PT1PersistentEquilibriumStore(db_path, strict_vapor_gate=True)

    with pytest.raises(rrd.UncacheablePayload):
        store.put(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=key_bytes,
            key_hash=hashlib.sha256(key_bytes).hexdigest(),
            payload=payload,
            payload_bytes=payload_bytes,
            payload_hash="0" * 64,
        )

    assert _persistent_artifact_count(db_path, "equilibrium_post_record") == 0


def test_strict_pt1_put_gates_the_payload_bytes_it_writes(
    tmp_path: Path,
) -> None:
    key = _strict_vapor_key()
    payload = {
        "authority": _alphamelts_record_authority(),
        "equilibrium_result": {"status": "ok"},
        "last_vapor_pressures_source": {
            "Na": "builtin_authoritative:standard_reaction_term"
        },
    }
    written_payload = copy.deepcopy(payload)
    written_payload["last_vapor_pressures_source"]["Na"] = "builtin_fallback"
    key_bytes = canonical_json_bytes(key)
    payload_bytes = canonical_json_bytes(written_payload)
    db_path = tmp_path / "strict-pt1-mismatched-payload-bytes.sqlite"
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


@pytest.mark.parametrize(
    ("removed_checksum", "corrupted_checksum"),
    (
        ("payload_sha256", "key_sha256"),
        ("key_sha256", "payload_sha256"),
    ),
)
def test_strict_preflight_verifies_each_checksum_column_that_exists(
    tmp_path: Path,
    removed_checksum: str,
    corrupted_checksum: str,
) -> None:
    db_path = tmp_path / f"strict-pt1-only-{corrupted_checksum}.sqlite"
    _put_strict_pt1_equilibrium_row(db_path, source="builtin_authoritative")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} DROP COLUMN {removed_checksum}"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} SET {corrupted_checksum} = ?",
            ("0" * 64,),
        )

    with pytest.raises(GrindSourceGateError, match="stored row is corrupt"):
        assert_strict_vapor_result_store(
            db_path,
            lambda _path, _payload: (None, None),
            strict_vapor_gate=True,
        )


def _retain_pt1_table_columns(
    db_path: Path,
    columns: tuple[str, ...],
    *,
    store_schema_version: str | None = None,
) -> bytes:
    with sqlite3.connect(db_path) as conn:
        (key_bytes,) = conn.execute(
            f"SELECT key_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        projection = ", ".join(f'"{column}"' for column in columns)
        conn.execute(
            f"CREATE TABLE pt1_subset AS SELECT {projection} "
            f"FROM {PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(f"DROP TABLE {PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE pt1_subset RENAME TO {PT1_EQUILIBRIUM_TABLE}"
        )
        if store_schema_version is not None:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET store_schema_version = ?",
                (store_schema_version,),
            )
    return bytes(key_bytes)


@pytest.mark.parametrize(
    "optional_indexes",
    (
        pytest.param((), id="exact-columns-only"),
        pytest.param(
            (
                "physics_bucket_schema_version",
                "physics_bucket_sha256",
                "replay_scope_sha256",
                "physics_key_bytes",
                "physics_bucket_h40_sha256",
                # This physically absent rung distance must not be fabricated
                # as NULL by the exact-read projection.
                "physics_bucket_h30_sha256",
                "physics_bucket_h30_distance",
                "physics_bucket_h40c_sha256",
                "physics_bucket_h40c_distance",
                "physics_bucket_h30c_sha256",
                "physics_bucket_h30c_distance",
            ),
            id="bucket-columns-without-h40-distance",
        ),
    ),
)
def test_attached_pt1_exact_reader_hits_without_optional_indexes(
    tmp_path: Path,
    optional_indexes: tuple[str, ...],
) -> None:
    base_db = tmp_path / "attached-v3-without-indexes.sqlite"
    local_db = tmp_path / "attached-v3-reader.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    key_hash = str(capture.capture_sequence[-1]["hash"])
    with sqlite3.connect(base_db) as conn:
        (stored_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    expected_payload = json.loads(bytes(stored_payload_bytes))
    exact_columns = (
        "key_hash",
        "artifact",
        "store_schema_version",
        "request_schema_version",
        "key_sha256",
        "payload_sha256",
        "payload_codec_version",
        "key_bytes",
        "payload_bytes",
        "code_version",
        "corpus_version",
        "engine_version",
        "data_digests_json",
        "created_at",
        "git_dirty",
        "repair_notices_json",
        "law_disclosures_json",
    )
    key_bytes = _retain_pt1_table_columns(
        base_db,
        (*exact_columns, *optional_indexes),
    )

    replay = PT0DeterminismStore(
        "replay",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )

    assert (
        replay._lookup("freeze_gate_curve", json.loads(key_bytes))
        == expected_payload
    )
    assert replay.hits == 1


def test_attached_pt1_exact_reader_ignores_unused_invalid_utf8_text(
    tmp_path: Path,
) -> None:
    base_db = tmp_path / "attached-invalid-utf8-extra-column.sqlite"
    local_db = tmp_path / "attached-invalid-utf8-reader.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    key_hash = str(capture.capture_sequence[-1]["hash"])
    key = copy.deepcopy(capture.capture_sequence[-1]["key"])
    with sqlite3.connect(base_db) as conn:
        (stored_payload_bytes,) = conn.execute(
            f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        expected_payload = json.loads(bytes(stored_payload_bytes))
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN unused_invalid_text TEXT"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET unused_invalid_text = CAST(X'80' AS TEXT) "
            "WHERE key_hash = ?",
            (key_hash,),
        )
        invalid_text_row = conn.execute(
            f"SELECT typeof(unused_invalid_text), "
            f"CAST(unused_invalid_text AS BLOB) "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert invalid_text_row == ("text", b"\x80")

    replay = PT0DeterminismStore(
        "replay",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )
    assert replay._lookup("freeze_gate_curve", key) == expected_payload
    assert replay.hits == 1


def test_attached_pt1_recapture_rejects_corrupt_stored_ladder_index(
    tmp_path: Path,
) -> None:
    base_db = tmp_path / "attached-corrupt-ladder-source.sqlite"
    local_db = tmp_path / "attached-corrupt-ladder-local.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    key_hash = str(capture.capture_sequence[-1]["hash"])
    with sqlite3.connect(base_db) as conn:
        key_bytes, payload_bytes, payload_hash = conn.execute(
            f"SELECT key_bytes, payload_bytes, payload_sha256 "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET physics_bucket_h40_sha256 = ? WHERE key_hash = ?",
            ("0" * 64, key_hash),
        )
    key = json.loads(bytes(key_bytes))
    payload = json.loads(bytes(payload_bytes))
    store = PT1PersistentEquilibriumStore(
        local_db,
        read_only_base_db_path=base_db,
    )

    with pytest.raises(PT1PersistentStoreCorrupt, match="h40 hash"):
        store.put(
            artifact="freeze_gate_curve",
            key=key,
            key_bytes=bytes(key_bytes),
            key_hash=key_hash,
            payload=payload,
            payload_bytes=bytes(payload_bytes),
            payload_hash=str(payload_hash),
            law_disclosures=[],
        )

    assert _persistent_artifact_count(local_db, "freeze_gate_curve") == 0


def test_attached_pt1_recapture_write_gates_copied_source_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_db = tmp_path / "attached-copy-source.sqlite"
    local_db = tmp_path / "attached-copy-local.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    key_hash = str(capture.capture_sequence[-1]["hash"])
    with sqlite3.connect(base_db) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET law_disclosures_json = NULL WHERE key_hash = ?",
            (key_hash,),
        )
        key_bytes, payload_bytes, payload_hash = conn.execute(
            f"SELECT key_bytes, payload_bytes, payload_sha256 "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    key = json.loads(bytes(key_bytes))
    payload = json.loads(bytes(payload_bytes))
    gate_calls = 0
    original_gate = rrd._gate_row_for_write

    def record_gate(row):
        nonlocal gate_calls
        gate_calls += 1
        return original_gate(row)

    monkeypatch.setattr(rrd, "_gate_row_for_write", record_gate)
    PT1PersistentEquilibriumStore(
        local_db,
        read_only_base_db_path=base_db,
    ).put(
        artifact="freeze_gate_curve",
        key=key,
        key_bytes=bytes(key_bytes),
        key_hash=key_hash,
        payload=payload,
        payload_bytes=bytes(payload_bytes),
        payload_hash=str(payload_hash),
        law_disclosures=[],
    )

    assert gate_calls == 2
    assert _persistent_artifact_count(local_db, "freeze_gate_curve") == 1


def test_attached_full_legacy_pt1_stamp_remains_corrupt_for_exact_reader(
    tmp_path: Path,
) -> None:
    base_db = tmp_path / "attached-legacy-stamp.sqlite"
    local_db = tmp_path / "attached-legacy-reader.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    key_hash = str(capture.capture_sequence[-1]["hash"])
    exact_columns_without_codec = (
        "key_hash",
        "artifact",
        "store_schema_version",
        "request_schema_version",
        "key_sha256",
        "payload_sha256",
        "key_bytes",
        "payload_bytes",
        "code_version",
        "corpus_version",
        "engine_version",
        "data_digests_json",
        "created_at",
        "git_dirty",
        "repair_notices_json",
        "law_disclosures_json",
    )
    key_bytes = _retain_pt1_table_columns(
        base_db,
        exact_columns_without_codec,
        store_schema_version="pt1",
    )
    assert capture._entries[key_hash]["key_bytes"].encode("utf-8") == key_bytes

    replay = PT0DeterminismStore(
        "replay",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )

    with pytest.raises(PT1PersistentStoreCorrupt, match="store schema version drift"):
        replay._lookup("freeze_gate_curve", json.loads(key_bytes))


@pytest.mark.parametrize(
    "columns",
    (("key_hash", "payload_bytes"),),
    ids=("key-hash-payload",),
)
def test_attached_exact_reader_refuses_empty_artifactless_table(
    tmp_path: Path,
    columns: tuple[str, str],
) -> None:
    base_db = tmp_path / "attached-empty-unrecognized.sqlite"
    local_db = tmp_path / "attached-empty-unrecognized-reader.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    key = copy.deepcopy(capture.capture_sequence[-1]["key"])
    with sqlite3.connect(base_db) as conn:
        conn.execute(f"DROP TABLE {PT1_EQUILIBRIUM_TABLE}")
        definitions = {
            "key_hash": "key_hash TEXT PRIMARY KEY",
            "artifact": "artifact TEXT",
            "payload_bytes": "payload_bytes BLOB",
        }
        conn.execute(
            f"CREATE TABLE {PT1_EQUILIBRIUM_TABLE} ("
            + ", ".join(definitions[column] for column in columns)
            + ")"
        )

    replay = PT0DeterminismStore(
        "replay",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="unrecognized equilibrium table layout",
    ):
        replay._lookup("freeze_gate_curve", key)

    assert _persistent_artifact_count(local_db, "freeze_gate_curve") == 0


def test_attached_exact_reader_refuses_generated_codec_column(
    tmp_path: Path,
) -> None:
    base_db = tmp_path / "attached-generated-codec.sqlite"
    local_db = tmp_path / "attached-generated-codec-reader.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    key_hash = str(capture.capture_sequence[-1]["hash"])
    key = copy.deepcopy(capture.capture_sequence[-1]["key"])
    codec_version = rrd._payload_codec_version("freeze_gate_curve")
    assert codec_version is not None
    with sqlite3.connect(base_db) as conn:
        assert conn.execute(
            f"SELECT payload_codec_version FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone() == (codec_version,)
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_codec_version"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "ADD COLUMN payload_codec_version INTEGER "
            f"GENERATED ALWAYS AS ({codec_version}) VIRTUAL"
        )

    replay = PT0DeterminismStore(
        "replay",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="hidden or generated column",
    ):
        replay._lookup("freeze_gate_curve", key)


@pytest.mark.parametrize(
    "missing_index_set",
    ("all-ladder", "h40-distance-only"),
    ids=("all-ladder-indexes-optional", "single-optional-index"),
)
def test_pt1_shard_copy_validates_physical_partial_indexes_then_fills_target(
    tmp_path: Path,
    missing_index_set: str,
) -> None:
    source_path = tmp_path / "partial-index-source.sqlite"
    target_path = tmp_path / "partial-index-target.sqlite"
    _capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        source_path,
        solidus_T_C=1100.0,
    )
    physical_bucket_columns = (
        "physics_bucket_schema_version",
        "physics_bucket_sha256",
        "replay_scope_sha256",
        "physics_key_bytes",
    )
    with sqlite3.connect(source_path) as conn:
        (source_key_bytes,) = conn.execute(
            f"SELECT key_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        source_columns = tuple(
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"
            )
        )
        missing_ladder = (
            {
                column
                for rung_tag, _sig_figs in rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS
                for column in (
                    rrd._physics_ladder_hash_column(rung_tag),
                    rrd._physics_ladder_distance_column(rung_tag),
                )
            }
            if missing_index_set == "all-ladder"
            else {"physics_bucket_h40_distance"}
        )
        selected_columns = tuple(
            column for column in source_columns if column not in missing_ladder
        )
        projection = ", ".join(f'"{column}"' for column in selected_columns)
        conn.execute(
            f"CREATE TABLE pt1_partial AS SELECT {projection} "
            f"FROM {PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(f"DROP TABLE {PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE pt1_partial RENAME TO {PT1_EQUILIBRIUM_TABLE}"
        )
    assert set(physical_bucket_columns) <= set(selected_columns)
    assert "physics_bucket_h40_distance" not in selected_columns
    assert set(source_columns) - set(selected_columns) == missing_ladder
    source_key = json.loads(bytes(source_key_bytes))
    expected_h40_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        source_key,
        "h40",
    )
    expected_h40_hash = hashlib.sha256(
        canonical_json_bytes(expected_h40_key)
    ).hexdigest()
    expected_h40_distance = independent_ladder_distance(
        source_key,
        sig_figs=float(dict(rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS)["h40"]),
        include_controls=False,
    )

    result = rrd._copy_pt1_equilibrium_rows(
        (source_path,),
        target_path,
        require_capture_epoch_match=False,
    )

    assert result["sources"][0]["inserted_rows"] == 1
    with sqlite3.connect(target_path) as conn:
        row = conn.execute(
            f"SELECT physics_bucket_h40_sha256, physics_bucket_h40_distance "
            f"FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert tuple(row) == (
        expected_h40_hash,
        expected_h40_distance,
    )


def test_pt1_shard_copy_accepts_v2_without_repair_notices_or_optional_h40_distance(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "v2-without-notices-h40-source.sqlite"
    target_path = tmp_path / "v2-without-notices-h40-target.sqlite"
    _capture_pt0_gate_curve(source_path, solidus_T_C=1100.0)
    with sqlite3.connect(source_path) as conn:
        (source_key_bytes,) = conn.execute(
            f"SELECT key_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = ?",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"UPDATE {rrd.PT1_METADATA_TABLE} "
            "SET value = ? WHERE key = 'store_schema_version'",
            (rrd.PT1_LEGACY_STORE_SCHEMA_VERSION,),
        )
        conn.execute(
            f"DROP INDEX IF EXISTS idx_{PT1_EQUILIBRIUM_TABLE}_h40"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN physics_bucket_h40_distance"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN repair_notices_json"
        )

    source_key = json.loads(bytes(source_key_bytes))
    expected_distance = independent_ladder_distance(
        source_key,
        sig_figs=float(dict(rrd.PHYSICS_BUCKET_ALL_LADDER_RUNGS)["h40"]),
        include_controls=False,
    )
    result = rrd._copy_pt1_equilibrium_rows(
        (source_path,),
        target_path,
        require_capture_epoch_match=False,
    )

    assert result["sources"][0]["inserted_rows"] == 1
    with sqlite3.connect(target_path) as conn:
        stored_version, repair_notices, stored_distance = conn.execute(
            f"SELECT store_schema_version, repair_notices_json, "
            "physics_bucket_h40_distance "
            f"FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
    assert stored_version == rrd.PT1_STORE_SCHEMA_VERSION
    assert repair_notices is None
    assert stored_distance == expected_distance


def test_pt1_shard_copy_refuses_missing_required_admission_column_before_target_creation(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "missing-required-admission-source.sqlite"
    target_path = tmp_path / "missing-required-admission-target.sqlite"
    _capture_pt0_gate_curve(source_path, solidus_T_C=1100.0)
    with sqlite3.connect(source_path) as conn:
        conn.execute(
            f"DROP INDEX IF EXISTS idx_{PT1_EQUILIBRIUM_TABLE}_engine_version"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} DROP COLUMN engine_version"
        )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="missing full admission columns: fields=engine_version",
    ):
        rrd._copy_pt1_equilibrium_rows(
            (source_path,),
            target_path,
            require_capture_epoch_match=False,
        )

    assert not target_path.exists()


def test_pt1_shard_copy_refuses_legacy_key_only_h40_rekey_layout_before_target_creation(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "legacy-key-only-h40-source.sqlite"
    target_path = tmp_path / "legacy-key-only-h40-target.sqlite"
    _capture_pt0_gate_curve(source_path, solidus_T_C=1100.0)
    layout_columns = (
        "key_hash",
        "key_sha256",
        "key_bytes",
        "engine_version",
        "corpus_version",
        "store_schema_version",
        "artifact",
        "payload_bytes",
        "physics_bucket_h40_distance",
    )
    projection = ", ".join(f'"{column}"' for column in layout_columns)
    with sqlite3.connect(source_path) as conn:
        conn.execute(
            f"CREATE TABLE pt1_key_only AS SELECT {projection} "
            f"FROM {PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(f"DROP TABLE {PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE pt1_key_only RENAME TO {PT1_EQUILIBRIUM_TABLE}"
        )
        source_columns = tuple(
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"
            )
        )
    assert rrd._pt1_classify_table_layout(source_columns) == (
        "legacy_key_only_h40_rekey"
    )

    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="missing full admission columns: fields=",
    ):
        rrd._copy_pt1_equilibrium_rows(
            (source_path,),
            target_path,
            require_capture_epoch_match=False,
        )

    assert not target_path.exists()


def test_pt1_copy_merge_preserves_measured_empty_disclosures(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "empty-disclosure-merge-source.sqlite"
    target_path = tmp_path / "empty-disclosure-merge-target.sqlite"
    key = _c3a_ladder_key(
        "empty-disclosure-merge",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_c3a_payload(source_path, key, "empty-disclosure-merge")
    _put_c3a_payload(target_path, key, "empty-disclosure-merge")
    key_hash = _key_hash(key)
    for path in (source_path, target_path):
        with sqlite3.connect(path) as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET law_disclosures_json = '[]' WHERE key_hash = ?",
                (key_hash,),
            )

    result = rrd._copy_pt1_equilibrium_rows(
        (source_path,),
        target_path,
        require_capture_epoch_match=False,
    )

    assert result["sources"][0]["inserted_rows"] == 0
    with sqlite3.connect(target_path) as conn:
        (stored_disclosures,) = conn.execute(
            f"SELECT law_disclosures_json FROM {PT1_EQUILIBRIUM_TABLE} "
            "WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert stored_disclosures == "[]"


@pytest.mark.parametrize(
    ("malformed_side", "malformed_raw"),
    (
        pytest.param("source", "[", id="source-invalid-json"),
        pytest.param("target", "[", id="target-invalid-json"),
        pytest.param(
            "source",
            sqlite3.Binary(b"\xff"),
            id="source-invalid-utf8",
        ),
        pytest.param(
            "target",
            sqlite3.Binary(b"\xff"),
            id="target-invalid-utf8",
        ),
        pytest.param("source", "[{}]", id="source-wrong-shape"),
        pytest.param("target", "[{}]", id="target-wrong-shape"),
    ),
)
def test_pt1_copy_merge_keeps_malformed_disclosures_unknown(
    tmp_path: Path,
    malformed_side: str,
    malformed_raw: Any,
) -> None:
    source_path = tmp_path / "malformed-disclosure-merge-source.sqlite"
    target_path = tmp_path / "malformed-disclosure-merge-target.sqlite"
    key = _c3a_ladder_key(
        "malformed-disclosure-merge",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_c3a_payload(source_path, key, "malformed-disclosure-merge")
    _put_c3a_payload(target_path, key, "malformed-disclosure-merge")
    key_hash = _key_hash(key)
    for path in (source_path, target_path):
        with sqlite3.connect(path) as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET law_disclosures_json = '[]' WHERE key_hash = ?",
                (key_hash,),
            )
    malformed_path = source_path if malformed_side == "source" else target_path
    with sqlite3.connect(malformed_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET law_disclosures_json = ? WHERE key_hash = ?",
            (malformed_raw, key_hash),
        )

    result = rrd._copy_pt1_equilibrium_rows(
        (source_path,),
        target_path,
        require_capture_epoch_match=False,
    )

    assert result["sources"][0]["inserted_rows"] == 0
    with sqlite3.connect(target_path) as conn:
        (stored_disclosures,) = conn.execute(
            f"SELECT CAST(law_disclosures_json AS BLOB) "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert stored_disclosures is not None
    assert (
        rrd._law_disclosures_from_json(stored_disclosures)
        is rrd._UNKNOWN_LAW_DISCLOSURES
    )

    with sqlite3.connect(target_path) as conn:
        conn.row_factory = sqlite3.Row
        table_columns = rrd._pt1_table_columns(
            conn,
            PT1_EQUILIBRIUM_TABLE,
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = NULL WHERE key_hash = ?",
            (key_hash,),
        )
        row = conn.execute(
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert row is not None
    compact = rrd._admit_stored_row(
        row,
        store_kind="pt1",
        scope="key",
        key_only=True,
        table_columns=table_columns,
    )
    assert compact is not None
    assert compact.entry["law_disclosures"] is rrd._UNKNOWN_LAW_DISCLOSURES


@pytest.mark.parametrize(
    ("malformed_kind", "consumer"),
    (
        pytest.param("invalid-json", "exact-admission", id="invalid-json-exact"),
        pytest.param("invalid-json", "compact-admission", id="invalid-json-compact"),
        pytest.param("invalid-json", "merge-current-target", id="invalid-json-merge-current-target"),
        pytest.param("invalid-json", "merge-current-source", id="invalid-json-merge-current-source"),
        pytest.param("invalid-json", "merge-precodec-target", id="invalid-json-merge-precodec-target"),
        pytest.param("invalid-json", "merge-precodec-source", id="invalid-json-merge-precodec-source"),
        pytest.param("invalid-json", "populate", id="invalid-json-populate"),
        pytest.param("invalid-json", "same-payload-recapture", id="invalid-json-recapture"),
        pytest.param("invalid-json", "rekey-preview", id="invalid-json-rekey-preview"),
        pytest.param("invalid-json", "rekey-update", id="invalid-json-rekey-update"),
        pytest.param("invalid-json", "copied-entry", id="invalid-json-copy"),
        pytest.param("invalid-utf8", "exact-admission", id="invalid-utf8-exact"),
        pytest.param("invalid-utf8", "compact-admission", id="invalid-utf8-compact"),
        pytest.param("invalid-utf8", "merge-current-target", id="invalid-utf8-merge-current-target"),
        pytest.param("invalid-utf8", "merge-current-source", id="invalid-utf8-merge-current-source"),
        pytest.param("invalid-utf8", "merge-precodec-target", id="invalid-utf8-merge-precodec-target"),
        pytest.param("invalid-utf8", "merge-precodec-source", id="invalid-utf8-merge-precodec-source"),
        pytest.param("invalid-utf8", "populate", id="invalid-utf8-populate"),
        pytest.param("invalid-utf8", "same-payload-recapture", id="invalid-utf8-recapture"),
        pytest.param("invalid-utf8", "rekey-preview", id="invalid-utf8-rekey-preview"),
        pytest.param("invalid-utf8", "rekey-update", id="invalid-utf8-rekey-update"),
        pytest.param("invalid-utf8", "copied-entry", id="invalid-utf8-copy"),
        pytest.param("invalid-utf8-text", "exact-admission", id="invalid-utf8-text-exact"),
        pytest.param("invalid-utf8-text", "compact-admission", id="invalid-utf8-text-compact"),
        pytest.param("invalid-utf8-text", "merge-current-target", id="invalid-utf8-text-merge-current-target"),
        pytest.param("invalid-utf8-text", "merge-current-source", id="invalid-utf8-text-merge-current-source"),
        pytest.param("invalid-utf8-text", "merge-precodec-target", id="invalid-utf8-text-merge-precodec-target"),
        pytest.param("invalid-utf8-text", "merge-precodec-source", id="invalid-utf8-text-merge-precodec-source"),
        pytest.param("invalid-utf8-text", "populate", id="invalid-utf8-text-populate"),
        pytest.param("invalid-utf8-text", "same-payload-recapture", id="invalid-utf8-text-recapture"),
        pytest.param("invalid-utf8-text", "rekey-preview", id="invalid-utf8-text-rekey-preview"),
        pytest.param("invalid-utf8-text", "rekey-update", id="invalid-utf8-text-rekey-update"),
        pytest.param("invalid-utf8-text", "copied-entry", id="invalid-utf8-text-copy"),
        pytest.param("wrong-shape", "exact-admission", id="wrong-shape-exact"),
        pytest.param("wrong-shape", "compact-admission", id="wrong-shape-compact"),
        pytest.param("wrong-shape", "merge-current-target", id="wrong-shape-merge-current-target"),
        pytest.param("wrong-shape", "merge-current-source", id="wrong-shape-merge-current-source"),
        pytest.param("wrong-shape", "merge-precodec-target", id="wrong-shape-merge-precodec-target"),
        pytest.param("wrong-shape", "merge-precodec-source", id="wrong-shape-merge-precodec-source"),
        pytest.param("wrong-shape", "populate", id="wrong-shape-populate"),
        pytest.param("wrong-shape", "same-payload-recapture", id="wrong-shape-recapture"),
        pytest.param("wrong-shape", "rekey-preview", id="wrong-shape-rekey-preview"),
        pytest.param("wrong-shape", "rekey-update", id="wrong-shape-rekey-update"),
        pytest.param("wrong-shape", "copied-entry", id="wrong-shape-copy"),
        pytest.param("numeric-overflow", "exact-admission", id="numeric-overflow-exact"),
        pytest.param("numeric-overflow", "compact-admission", id="numeric-overflow-compact"),
        pytest.param("numeric-overflow", "merge-current-target", id="numeric-overflow-merge-current-target"),
        pytest.param("numeric-overflow", "merge-current-source", id="numeric-overflow-merge-current-source"),
        pytest.param("numeric-overflow", "merge-precodec-target", id="numeric-overflow-merge-precodec-target"),
        pytest.param("numeric-overflow", "merge-precodec-source", id="numeric-overflow-merge-precodec-source"),
        pytest.param("numeric-overflow", "populate", id="numeric-overflow-populate"),
        pytest.param("numeric-overflow", "same-payload-recapture", id="numeric-overflow-recapture"),
        pytest.param("numeric-overflow", "rekey-preview", id="numeric-overflow-rekey-preview"),
        pytest.param("numeric-overflow", "rekey-update", id="numeric-overflow-rekey-update"),
        pytest.param("numeric-overflow", "copied-entry", id="numeric-overflow-copy"),
    ),
)
def test_malformed_disclosures_remain_unknown_across_every_consumer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    malformed_kind: str,
    consumer: str,
) -> None:
    from simulator import corpus_version
    from scripts import (
        populate_reduced_real_cache,
        rekey_cache_engine_identity,
    )
    from tests.cache_rekey_fixtures import put_rekey_gate_row

    overflow_disclosure = {
        "law_id": "overflow:fixture",
        "provenance": "fixture",
        "authority": "fixture",
        "certified_band_K": [int("9" * 400), 1],
        "anchor_gaps_dex": {},
        "closer": "",
        "certification_route": [],
        "evaluation_count": 1,
    }
    malformed_raw = {
        "invalid-json": "[",
        "invalid-utf8": sqlite3.Binary(b"\xff"),
        "invalid-utf8-text": sqlite3.Binary(b"\xff"),
        "wrong-shape": "[{}]",
        "numeric-overflow": json.dumps([overflow_disclosure]),
    }[malformed_kind]

    def assert_unknown(value: Any) -> None:
        assert isinstance(value, type(rrd._UNKNOWN_LAW_DISCLOSURES))

    def raw_bytes(value: Any) -> bytes | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value.encode("utf-8")
        return bytes(value)

    def write_sidecar(
        conn: sqlite3.Connection,
        key_hash: str,
        value: Any,
        *,
        malformed: bool,
    ) -> None:
        expression = (
            "CAST(? AS TEXT)"
            if malformed and malformed_kind == "invalid-utf8-text"
            else "?"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            f"SET law_disclosures_json = {expression} WHERE key_hash = ?",
            (value, key_hash),
        )

    def assert_raw_sidecar(
        db_path: Path,
        key_hash: str,
        expected: Any,
    ) -> None:
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                f"SELECT typeof(law_disclosures_json), "
                f"CAST(law_disclosures_json AS BLOB) "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert row is not None
        expected_type = (
            "blob" if malformed_kind == "invalid-utf8" else "text"
        )
        assert row == (expected_type, raw_bytes(expected))

    def assert_unknown_in_store(db_path: Path, key_hash: str) -> None:
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                f"SELECT CAST(law_disclosures_json AS BLOB) "
                f"FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert row is not None
        value = rrd._law_disclosures_from_json(row[0])
        assert_unknown(value)
        assert not rrd._disclosures_known({"law_disclosures": value})

    def assert_cache_miss(
        replay: PT0DeterminismStore,
        artifact: str,
        key: Mapping[str, Any],
    ) -> None:
        with pytest.raises(PT0CacheMiss):
            replay._lookup(artifact, key)
        assert replay.hits == 0

    if consumer == "populate":
        source = tmp_path / "populate-source.sqlite"
        target = tmp_path / "populate-target.sqlite"
        _capture_pt0_gate_curve(
            source,
            solidus_T_C=1100.0,
            law_disclosures=[],
        )
        with (
            sqlite3.connect(source) as source_conn,
            sqlite3.connect(target) as target_conn,
        ):
            source_conn.backup(target_conn)
        with sqlite3.connect(target) as conn:
            key_hash, key_bytes = conn.execute(
                f"SELECT key_hash, key_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
            ).fetchone()
            write_sidecar(conn, str(key_hash), malformed_raw, malformed=True)

        result = populate_reduced_real_cache._merge_cache_shard(source, target)
        assert result["merged"] is True
        assert result["rows"] == 1
        assert result["inserted_rows"] == 0
        assert_raw_sidecar(target, key_hash, malformed_raw)
        assert_unknown_in_store(target, key_hash)
        assert_cache_miss(
            PT0DeterminismStore("replay", db_path=target),
            "freeze_gate_curve",
            json.loads(bytes(key_bytes)),
        )
        return

    if consumer.startswith("rekey-"):
        db_path = tmp_path / f"{consumer}.sqlite"
        key = {
            "backend": {"backend_name": "alphamelts"},
            "engine_version": "one",
        }
        key_hash, _payload_bytes = put_rekey_gate_row(
            db_path,
            key,
            engine_version="one",
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_codec_version = NULL "
                "WHERE key_hash = ?",
                (key_hash,),
            )
            write_sidecar(conn, key_hash, malformed_raw, malformed=True)
        admitted_disclosures: list[Any] = []
        original_admit = rekey_cache_engine_identity._admit_stored_row

        def record_rekey_admission(*args: Any, **kwargs: Any) -> Any:
            admitted = original_admit(*args, **kwargs)
            if admitted is not None:
                admitted_disclosures.append(
                    admitted.entry.get("law_disclosures")
                )
            return admitted

        monkeypatch.setattr(
            rekey_cache_engine_identity,
            "_admit_stored_row",
            record_rekey_admission,
        )
        monkeypatch.setattr(
            corpus_version,
            "interoperable_corpus_versions",
            lambda: ("target",),
        )
        preview = consumer == "rekey-preview"
        result = rekey_cache_engine_identity.rekey_cache(
            db_path,
            target_corpus_version="target",
            dry_run=preview,
        )
        assert result.rows_before == 1
        assert result.rows_updated == (0 if preview else 1)
        assert len(admitted_disclosures) == (1 if preview else 2)
        for disclosures in admitted_disclosures:
            assert_unknown(disclosures)
        with sqlite3.connect(db_path) as conn:
            (new_key_hash,) = conn.execute(
                f"SELECT key_hash FROM {PT1_EQUILIBRIUM_TABLE}"
            ).fetchone()
        assert_raw_sidecar(db_path, str(new_key_hash), malformed_raw)
        assert_unknown_in_store(db_path, str(new_key_hash))
        return

    label = f"{malformed_kind}-{consumer}"
    key = _c3a_ladder_key(
        label,
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key_bytes = canonical_json_bytes(key)
    key_hash = rrd._sha256(key_bytes)

    if consumer in {
        "merge-current-target",
        "merge-current-source",
        "merge-precodec-target",
        "merge-precodec-source",
    }:
        source = tmp_path / "merge-source.sqlite"
        target = tmp_path / "merge-target.sqlite"
        _put_c3a_payload(source, key, label)
        _put_c3a_payload(target, key, label)
        malformed_side = "source" if consumer.endswith("source") else "target"
        precodec = consumer.startswith("merge-precodec")
        for path, side in ((source, "source"), (target, "target")):
            sidecar = malformed_raw if side == malformed_side else "[]"
            with sqlite3.connect(path) as conn:
                if precodec:
                    conn.execute(
                        f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                        "SET payload_codec_version = NULL WHERE key_hash = ?",
                        (key_hash,),
                    )
                write_sidecar(
                    conn,
                    key_hash,
                    sidecar,
                    malformed=(side == malformed_side),
                )

        rrd._copy_pt1_equilibrium_rows(
            (source,),
            target,
            require_capture_epoch_match=False,
        )
        assert_raw_sidecar(target, key_hash, malformed_raw)
        assert_unknown_in_store(target, key_hash)
        assert_cache_miss(
            PT0DeterminismStore("replay", db_path=target),
            "equilibrium_post_record",
            key,
        )
        return

    db_path = tmp_path / f"{consumer}.sqlite"
    _put_c3a_payload(db_path, key, label)
    with sqlite3.connect(db_path) as conn:
        write_sidecar(conn, key_hash, malformed_raw, malformed=True)

    if consumer == "same-payload-recapture":
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                f"SELECT artifact, key_bytes, payload_bytes, payload_sha256, "
                f"engine_version FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert row is not None
        artifact, stored_key_bytes, stored_payload_bytes, payload_hash, engine_version = row
        stored_key_bytes = bytes(stored_key_bytes)
        stored_payload_bytes = bytes(stored_payload_bytes)
        PT1PersistentEquilibriumStore(db_path).put(
            artifact=str(artifact),
            key=json.loads(stored_key_bytes),
            key_bytes=stored_key_bytes,
            key_hash=key_hash,
            payload=json.loads(stored_payload_bytes),
            payload_bytes=stored_payload_bytes,
            payload_hash=str(payload_hash),
            engine_version_provenance=engine_version,
            law_disclosures=[],
        )
        assert_raw_sidecar(db_path, key_hash, malformed_raw)
        assert_unknown_in_store(db_path, key_hash)
        assert_cache_miss(
            PT0DeterminismStore("replay", db_path=db_path),
            "equilibrium_post_record",
            key,
        )
        return

    replay = PT0DeterminismStore("replay", db_path=db_path)
    if consumer == "compact-admission":
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_codec_version = NULL WHERE key_hash = ?",
                (key_hash,),
            )
            table_columns = rrd._pt1_table_columns(
                conn,
                PT1_EQUILIBRIUM_TABLE,
            )
            row = conn.execute(
                f"SELECT {rrd._pt1_sql_projection(table_columns)} "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert row is not None
        compact = rrd._admit_stored_row(
            row,
            store_kind="pt1",
            scope="key",
            key_only=True,
            table_columns=table_columns,
        )
        assert compact is not None
        assert compact.decoded_payload is None
        assert_unknown(compact.entry["law_disclosures"])
        assert not rrd._disclosures_known(compact.entry)
    elif consumer == "copied-entry":
        entry, decoded = replay._entry_for_key(
            "equilibrium_post_record",
            key,
            key_bytes,
            key_hash,
            return_decoded=True,
        )
        assert entry is not None and decoded is not None
        assert_unknown(replay._entries[key_hash]["law_disclosures"])
        assert not rrd._disclosures_known(replay._entries[key_hash])
        assert_cache_miss(replay, "equilibrium_post_record", key)
    else:
        assert consumer == "exact-admission"
        assert_cache_miss(replay, "equilibrium_post_record", key)
        assert_unknown(replay._entries[key_hash]["law_disclosures"])
        assert not rrd._disclosures_known(replay._entries[key_hash])
    assert_raw_sidecar(db_path, key_hash, malformed_raw)


def _r104_sidecar_write_cases() -> tuple[Any, ...]:
    states = (
        "absent",
        "measured-empty",
        "measured-nonempty",
        "malformed-text",
        "malformed-bytes",
        "malformed-text-utf8",
    )
    merge_winners = (
        ("none", "source", "source", "source", "source", "source"),
        ("target", "target", "target", "source", "source", "source"),
        ("target", "target", "target", "source", "source", "source"),
        ("target", "target", "target", "target", "target", "target"),
        ("target", "target", "target", "target", "target", "target"),
        ("target", "target", "target", "target", "target", "target"),
    )
    cases: list[Any] = []
    for target_codec, source_codec in (
        ("current", "current"),
        ("current", "null"),
        ("null", "current"),
        ("null", "null"),
    ):
        for target_index, target_state in enumerate(states):
            for source_index, source_state in enumerate(states):
                cases.append(
                    pytest.param(
                        "merge",
                        target_state,
                        source_state,
                        target_codec,
                        source_codec,
                        "merge",
                        merge_winners[target_index][source_index],
                        id=(
                            f"merge-target-{target_codec}-source-{source_codec}-"
                            f"{target_state}-{source_state}"
                        ),
                    )
                )
    cases.append(
        pytest.param(
            "populate",
            "measured-empty",
            "malformed-text",
            "current",
            "current",
            "populate",
            "source",
            id="populate-malformed-source",
        )
    )
    cases.append(
        pytest.param(
            "populate",
            "measured-empty",
            "malformed-text-utf8",
            "current",
            "current",
            "populate",
            "source",
            id="populate-malformed-text-utf8-source",
        )
    )
    recapture_winners = {
        "current": (
            ("absent", "fresh"),
            ("measured-empty", "target"),
            ("measured-nonempty", "target"),
            ("malformed-text", "target"),
            ("malformed-bytes", "target"),
            ("malformed-text-utf8", "target"),
        ),
        "stale": (
            ("absent", "fresh"),
            ("measured-empty", "fresh"),
            ("measured-nonempty", "fresh"),
            # R104-A: the sidecar follows the replaced payload, even if the
            # previous sidecar was malformed.
            ("malformed-text", "fresh"),
            ("malformed-bytes", "fresh"),
            ("malformed-text-utf8", "fresh"),
        ),
        "null": (
            ("absent", "fresh"),
            ("measured-empty", "fresh"),
            ("measured-nonempty", "fresh"),
            # R104-A: the sidecar follows the replaced payload, even if the
            # previous sidecar was malformed.
            ("malformed-text", "fresh"),
            ("malformed-bytes", "fresh"),
            ("malformed-text-utf8", "fresh"),
        ),
    }
    for target_codec, winners in recapture_winners.items():
        for path_kind in ("local", "attached"):
            for stored_state, winner in winners:
                cases.append(
                    pytest.param(
                        "recapture",
                        stored_state,
                        "measured-nonempty",
                        target_codec,
                        "unused",
                        path_kind,
                        winner,
                        id=(
                            f"recapture-{path_kind}-{target_codec}-{stored_state}"
                        ),
                    )
                )
    return tuple(cases)


@pytest.mark.parametrize(
    (
        "operation",
        "target_state",
        "source_state",
        "target_codec",
        "source_codec",
        "path_kind",
        "expected_winner",
    ),
    _r104_sidecar_write_cases(),
)
def test_pt1_sidecar_write_decision_table(
    tmp_path: Path,
    operation: str,
    target_state: str,
    source_state: str,
    target_codec: str,
    source_codec: str,
    path_kind: str,
    expected_winner: str,
) -> None:
    from scripts import populate_reduced_real_cache
    from simulator.vapour_rail.run_disclosure import disclosure_scope

    nonempty_disclosure = {
        "law_id": "FeO_association_gas:diagnostic",
        "provenance": "fixture",
        "authority": "diagnostic/extrapolated",
        "certified_band_K": None,
        "anchor_gaps_dex": {},
        "closer": "fixture",
        "certification_route": [],
        "evaluation_count": 1,
    }
    nonempty_raw = (
        '[{"anchor_gaps_dex":{},"authority":"diagnostic/extrapolated",'
        '"certification_route":[],"certified_band_K":null,'
        '"closer":"fixture","evaluation_count":1,'
        '"law_id":"FeO_association_gas:diagnostic",'
        '"provenance":"fixture"}]'
    )
    sidecar_specs: dict[str, tuple[Any, str, str]] = {
        "absent": (None, "null", "absent"),
        "measured-empty": ("[]", "text", "measured"),
        "measured-nonempty": (nonempty_raw, "text", "measured"),
        "malformed-text": ("[", "text", "malformed"),
        "malformed-bytes": (sqlite3.Binary(b"\xff"), "blob", "malformed"),
        "malformed-text-utf8": (
            sqlite3.Binary(b"\xff"),
            "text",
            "malformed",
        ),
    }

    def bytes_value(value: Any) -> bytes | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value.encode("utf-8")
        return bytes(value)

    def set_sidecar(
        db_path: Path,
        key_hash: str,
        state: str,
        *,
        codec_value: str | None = None,
    ) -> None:
        raw, _sqlite_type, _classification = sidecar_specs[state]
        expression = (
            "CAST(? AS TEXT)" if state == "malformed-text-utf8" else "?"
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                f"SET law_disclosures_json = {expression} WHERE key_hash = ?",
                (raw, key_hash),
            )
            if codec_value == "null":
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET payload_codec_version = NULL WHERE key_hash = ?",
                    (key_hash,),
                )
            elif codec_value == "stale":
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET payload_codec_version = 1 WHERE key_hash = ?",
                    (key_hash,),
                )

    label = (
        f"r103-{operation}-{target_state}-{source_state}-"
        f"{target_codec}-{source_codec}-{path_kind}"
    )
    key = _c3a_ladder_key(
        label,
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key_hash = _key_hash(key)

    if operation in {"merge", "populate"}:
        source = tmp_path / "r102-source.sqlite"
        target = tmp_path / "r102-target.sqlite"
        _put_c3a_payload(
            source,
            key,
            label,
            include_live_vapor_provenance=(operation == "populate"),
        )
        _put_c3a_payload(
            target,
            key,
            label,
            include_live_vapor_provenance=(operation == "populate"),
        )
        if operation == "populate":
            with (
                sqlite3.connect(source) as source_conn,
                sqlite3.connect(target) as target_conn,
            ):
                source_payload = source_conn.execute(
                    f"SELECT payload_bytes, payload_sha256 "
                    f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                    (key_hash,),
                ).fetchone()
                target_payload = target_conn.execute(
                    f"SELECT payload_bytes, payload_sha256 "
                    f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                    (key_hash,),
                ).fetchone()
            assert source_payload == target_payload
        set_sidecar(target, key_hash, target_state, codec_value=target_codec)
        set_sidecar(source, key_hash, source_state, codec_value=source_codec)
        if operation == "populate":
            result = populate_reduced_real_cache._merge_cache_shard(
                source,
                target,
            )
            assert result["merged"] is True
            assert result["rows"] == 1
            assert result["inserted_rows"] == 0
        else:
            result = rrd._copy_pt1_equilibrium_rows(
                (source,),
                target,
                require_capture_epoch_match=False,
            )
            assert result["sources"][0]["inserted_rows"] == 0
        output_db = target
        if operation == "populate":
            expected_state = source_state
        elif expected_winner == "none":
            expected_state = "absent"
        else:
            expected_state = (
                target_state if expected_winner == "target" else source_state
            )
    else:
        stored_db = tmp_path / "r102-recapture-stored.sqlite"
        output_db = stored_db
        _put_c3a_payload(stored_db, key, label)
        set_sidecar(
            stored_db,
            key_hash,
            target_state,
            codec_value=target_codec,
        )
        if path_kind == "attached":
            with sqlite3.connect(stored_db) as conn:
                conn.execute(
                    f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                    "SET repair_notices_json = NULL WHERE key_hash = ?",
                    (key_hash,),
                )
            output_db = tmp_path / "r102-recapture-local.sqlite"
            store = PT1PersistentEquilibriumStore(
                output_db,
                read_only_base_db_path=stored_db,
            )
        else:
            store = PT1PersistentEquilibriumStore(stored_db)

        with sqlite3.connect(stored_db) as conn:
            row = conn.execute(
                f"SELECT artifact, key_bytes, payload_bytes, payload_sha256, "
                f"engine_version FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert row is not None
        artifact, key_bytes, payload_bytes, payload_hash, engine_version = row
        key_bytes = bytes(key_bytes)
        payload_bytes = bytes(payload_bytes)
        store.put(
            artifact=str(artifact),
            key=json.loads(key_bytes),
            key_bytes=key_bytes,
            key_hash=key_hash,
            payload=json.loads(payload_bytes),
            payload_bytes=payload_bytes,
            payload_hash=str(payload_hash),
            engine_version_provenance=engine_version,
            law_disclosures=(nonempty_disclosure,),
        )
        expected_state = (
            "measured-nonempty"
            if expected_winner == "fresh"
            else target_state
        )

    expected_raw, expected_type, expected_class = sidecar_specs[expected_state]
    with sqlite3.connect(output_db) as conn:
        row = conn.execute(
            f"SELECT CAST(law_disclosures_json AS BLOB), "
            f"typeof(law_disclosures_json), payload_codec_version "
            f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert row is not None
    assert row[1] == expected_type
    if expected_type == "null":
        assert row[0] is None
    else:
        assert bytes_value(row[0]) == bytes_value(expected_raw)

    replay = PT0DeterminismStore("replay", db_path=output_db)
    both_null_codec_merge = (
        operation == "merge"
        and target_codec == "null"
        and source_codec == "null"
    )
    if both_null_codec_merge:
        assert row[2] is None
        with pytest.raises(PT0CacheMiss):
            replay._lookup("equilibrium_post_record", key)
        assert replay.hits == 0

        with sqlite3.connect(output_db) as conn:
            conn.row_factory = sqlite3.Row
            table_columns = rrd._pt1_table_columns(
                conn,
                PT1_EQUILIBRIUM_TABLE,
            )
            projected_row = conn.execute(
                f"SELECT {rrd._pt1_sql_projection(table_columns)} "
                f"FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert projected_row is not None
        admitted = rrd._admit_stored_row(
            projected_row,
            store_kind="pt1",
            key=key,
            key_bytes=canonical_json_bytes(key),
            key_hash=key_hash,
            key_only=True,
            table_columns=table_columns,
            scope="key",
        )
        assert admitted is not None
        admitted_disclosures = admitted.entry.get("law_disclosures")
        if expected_class == "malformed":
            assert isinstance(
                admitted_disclosures,
                type(rrd._UNKNOWN_LAW_DISCLOSURES),
            )
        elif expected_class == "measured":
            expected_disclosures = (
                ()
                if expected_state == "measured-empty"
                else (nonempty_disclosure,)
            )
            assert admitted_disclosures == expected_disclosures
        else:
            assert admitted_disclosures is None
        return

    assert row[2] is not None
    if expected_class == "measured":
        with disclosure_scope(inherit=False) as reported:
            assert replay._lookup("equilibrium_post_record", key) is not None
        assert replay.hits == 1
        expected_report = (
            (nonempty_disclosure,)
            if expected_state == "measured-nonempty"
            else ()
        )
        assert reported.snapshot() == expected_report
    else:
        with pytest.raises(PT0CacheMiss):
            replay._lookup("equilibrium_post_record", key)
        assert replay.hits == 0
        cached = replay._entries[key_hash]
        if expected_class == "malformed":
            assert isinstance(
                cached["law_disclosures"],
                type(rrd._UNKNOWN_LAW_DISCLOSURES),
            )
        else:
            assert cached.get("law_disclosures") is None


def test_pt1_interpolation_skips_corrupt_shadowed_attached_duplicate(
    tmp_path: Path,
) -> None:
    local_path = tmp_path / "interpolation-duplicate-local.sqlite"
    attached_path = tmp_path / "interpolation-duplicate-attached.sqlite"
    key = _c3a_ladder_key(
        "interpolation-duplicate-admission",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_c3a_payload(local_path, key, "interpolation-duplicate-admission")
    _put_c3a_payload(attached_path, key, "interpolation-duplicate-admission")
    key_hash = _key_hash(key)
    with sqlite3.connect(attached_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET repair_notices_json = '[' WHERE key_hash = ?",
            (key_hash,),
        )

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    store = PT1PersistentEquilibriumStore(
        local_path,
        read_only_base_db_path=attached_path,
    )
    candidates = store._list_interpolation_candidates(
        artifact="equilibrium_post_record",
        replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
    )

    assert len(candidates) == 1
    assert candidates[0]["key_hash"] == key_hash
    assert candidates[0]["payload"]["label"] == (
        "interpolation-duplicate-admission"
    )
    assert candidates[0]["repair_notices_json"] == "[]"


@pytest.mark.parametrize(
    ("corruption", "error_match"),
    (
        ("payload-bytes", "invalid payload JSON bytes"),
        ("payload-codec", "payload codec stamp is unknown"),
        ("repair-notices", "repair_notices_json is invalid JSON"),
    ),
)
def test_pt1_interpolation_fully_admits_used_candidate(
    tmp_path: Path,
    corruption: str,
    error_match: str,
) -> None:
    local_path = tmp_path / f"interpolation-used-{corruption}.sqlite"
    key = _c3a_ladder_key(
        f"interpolation-used-{corruption}",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    _put_c3a_payload(local_path, key, "interpolation-used")
    key_hash = _key_hash(key)
    with sqlite3.connect(local_path) as conn:
        if corruption == "payload-bytes":
            payload_bytes = sqlite3.Binary(b"{")
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_bytes = ?, payload_sha256 = ? "
                "WHERE key_hash = ?",
                (
                    payload_bytes,
                    hashlib.sha256(bytes(payload_bytes)).hexdigest(),
                    key_hash,
                ),
            )
        elif corruption == "repair-notices":
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET repair_notices_json = '[' WHERE key_hash = ?",
                (key_hash,),
            )
        else:
            conn.execute(
                f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
                "SET payload_codec_version = -1 WHERE key_hash = ?",
                (key_hash,),
            )

    store = PT1PersistentEquilibriumStore(local_path)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    with pytest.raises(PT1PersistentStoreCorrupt, match=error_match):
        store._list_interpolation_candidates(
            artifact="equilibrium_post_record",
            replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
        )


def _drop_pt1_table_columns(db_path: Path, columns_to_drop: set[str]) -> None:
    with sqlite3.connect(db_path) as conn:
        columns = tuple(
            str(info[1])
            for info in conn.execute(
                f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"
            )
        )
        assert columns_to_drop <= set(columns)
        projection = ", ".join(
            f'"{column}"'
            for column in columns
            if column not in columns_to_drop
        )
        conn.execute(
            f"CREATE TABLE pt1_partial_rebuilt AS "
            f"SELECT {projection} FROM {PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(f"DROP TABLE {PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE pt1_partial_rebuilt "
            f"RENAME TO {PT1_EQUILIBRIUM_TABLE}"
        )


def test_pt1_bucket_reader_scans_attached_rows_without_optional_indexes(
    tmp_path: Path,
) -> None:
    attached_path = tmp_path / "bucket-partial-attached.sqlite"
    local_path = tmp_path / "bucket-partial-local.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        attached_path,
        solidus_T_C=1100.0,
    )
    key = capture.capture_sequence[-1]["key"]
    _drop_pt1_table_columns(
        attached_path,
        {
            "physics_bucket_schema_version",
            "physics_bucket_sha256",
            "replay_scope_sha256",
            "physics_key_bytes",
        },
    )

    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    entry = PT1PersistentEquilibriumStore(
        local_path,
        read_only_base_db_path=attached_path,
    )._get_by_physics_bucket(
        artifact="freeze_gate_curve",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=rrd._sha256(bucket_bytes),
        query_key=key,
    )

    assert entry is not None
    assert canonical_json_bytes(entry["key"]) == canonical_json_bytes(key)


def test_pt1_bucket_fallback_keeps_available_bucket_predicates(
    tmp_path: Path,
) -> None:
    attached_path = tmp_path / "bucket-predicate-attached.sqlite"
    local_path = tmp_path / "bucket-predicate-local.sqlite"
    key_a = _c3a_ladder_key(
        "bucket-predicate-a",
        feo_fraction=0.20,
        temperature_K=1500.0,
    )
    key_b = _c3a_ladder_key(
        "bucket-predicate-b",
        feo_fraction=0.30,
        temperature_K=1700.0,
    )
    _put_c3a_payload(attached_path, key_a, "bucket-predicate-a")
    _put_c3a_payload(attached_path, key_b, "bucket-predicate-b")
    bucket_a = canonical_physics_bucket_key_from_replay_key(key_a)
    bucket_b = canonical_physics_bucket_key_from_replay_key(key_b)
    bucket_hash_a = rrd._sha256(canonical_json_bytes(bucket_a))
    bucket_hash_b = rrd._sha256(canonical_json_bytes(bucket_b))
    assert bucket_hash_a != bucket_hash_b

    rows_by_hash = {
        _key_hash(key_a): (key_a, bucket_a),
        _key_hash(key_b): (key_b, bucket_b),
    }
    corrupt_hash, healthy_hash = sorted(rows_by_hash)
    healthy_key, healthy_bucket = rows_by_hash[healthy_hash]
    with sqlite3.connect(attached_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET repair_notices_json = '[' WHERE key_hash = ?",
            (corrupt_hash,),
        )
    _drop_pt1_table_columns(attached_path, {"physics_key_bytes"})

    healthy_bucket_bytes = canonical_json_bytes(healthy_bucket)
    entry = PT1PersistentEquilibriumStore(
        local_path,
        read_only_base_db_path=attached_path,
    )._get_by_physics_bucket(
        artifact="equilibrium_post_record",
        physics_bucket_key=healthy_bucket,
        physics_bucket_bytes=healthy_bucket_bytes,
        physics_bucket_hash=rrd._sha256(healthy_bucket_bytes),
        query_key=healthy_key,
    )

    assert entry is not None
    assert entry["key_hash"] == healthy_hash


def test_pt1_attached_partial_layout_rejects_legacy_stamp_as_corrupt(
    tmp_path: Path,
) -> None:
    base_db = tmp_path / "attached-partial-stamp.sqlite"
    local_db = tmp_path / "local-partial-stamp.sqlite"
    _capture, _capture_sim, _capture_fO2, _curve = _capture_pt0_gate_curve(
        base_db,
        solidus_T_C=1100.0,
    )
    with sqlite3.connect(base_db) as conn:
        (key_bytes,) = conn.execute(
            f"SELECT key_bytes FROM {PT1_EQUILIBRIUM_TABLE}"
        ).fetchone()
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN payload_codec_version"
        )
        conn.execute(
            f"ALTER TABLE {PT1_EQUILIBRIUM_TABLE} "
            "DROP COLUMN law_disclosures_json"
        )
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET store_schema_version = 'pt1'"
        )

    replay = PT0DeterminismStore(
        "replay",
        db_path=local_db,
        read_only_base_db_path=base_db,
    )
    with pytest.raises(
        PT1PersistentStoreCorrupt,
        match="store schema version drift",
    ):
        replay._lookup("freeze_gate_curve", json.loads(bytes(key_bytes)))


def _mutate_pt1_checksum_column(
    db_path: Path,
    checksum_column: str,
    *,
    mutation: str,
) -> None:
    with sqlite3.connect(db_path) as conn:
        columns = tuple(
            str(row[1])
            for row in conn.execute(
                f"PRAGMA table_info({PT1_EQUILIBRIUM_TABLE})"
            )
        )
        assert checksum_column in columns
        projection = []
        for column in columns:
            if column == checksum_column:
                if mutation == "missing":
                    continue
                assert mutation == "null"
                projection.append(f'NULL AS "{column}"')
            else:
                projection.append(f'"{column}"')
        conn.execute(
            "CREATE TABLE pt1_checksum_mutation AS SELECT "
            f"{', '.join(projection)} FROM {PT1_EQUILIBRIUM_TABLE}"
        )
        conn.execute(f"DROP TABLE {PT1_EQUILIBRIUM_TABLE}")
        conn.execute(
            f"ALTER TABLE pt1_checksum_mutation "
            f"RENAME TO {PT1_EQUILIBRIUM_TABLE}"
        )


@pytest.mark.parametrize("source", ("local", "attached"))
@pytest.mark.parametrize("checksum_column", ("key_sha256", "payload_sha256"))
@pytest.mark.parametrize("mutation", ("missing", "null"))
def test_pt1_readers_require_both_checksums_on_local_and_attached_rows(
    tmp_path: Path,
    source: str,
    checksum_column: str,
    mutation: str,
) -> None:
    source_db = tmp_path / f"checksum-{source}-{checksum_column}-{mutation}.sqlite"
    capture, _sim, _fO2, _curve = _capture_pt0_gate_curve(
        source_db,
        solidus_T_C=1100.0,
    )
    _mutate_pt1_checksum_column(
        source_db,
        checksum_column,
        mutation=mutation,
    )
    if source == "attached":
        store = PT1PersistentEquilibriumStore(
            tmp_path / "attached-reader.sqlite",
            read_only_base_db_path=source_db,
        )
    else:
        store = PT1PersistentEquilibriumStore(source_db)

    key = capture.capture_sequence[-1]["key"]
    key_hash = str(capture.capture_sequence[-1]["hash"])
    key_bytes = canonical_json_bytes(key)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    readers = (
        lambda: store.get(
            artifact="freeze_gate_curve",
            key=key,
            key_bytes=key_bytes,
            key_hash=key_hash,
        ),
        lambda: store.get_by_physics_bucket(
            artifact="freeze_gate_curve",
            physics_bucket_key=bucket_key,
            physics_bucket_bytes=bucket_bytes,
            physics_bucket_hash=rrd._sha256(bucket_bytes),
            query_key=key,
        ),
        lambda: store.get_by_physics_ladder_bucket(
            artifact="freeze_gate_curve",
            rung_tag=rung_tag,
            rung_key=rung_key,
            rung_hash=rrd._sha256(canonical_json_bytes(rung_key)),
            query_key=key,
        ),
        lambda: store._list_interpolation_candidates(
            artifact="freeze_gate_curve",
            replay_scope_sha256=rrd._replay_scope_hash(bucket_key),
            query_key=key,
        ),
    )
    for reader in readers:
        with pytest.raises(PT1PersistentStoreCorrupt):
            reader()


@pytest.mark.parametrize("temperature_state", ("missing", "null"))
@pytest.mark.parametrize("include_query_key", (False, True))
def test_pt1_ladder_lookup_hits_rungs_without_temperature_coordinate(
    tmp_path: Path,
    temperature_state: str,
    include_query_key: bool,
) -> None:
    key = _c3a_ladder_key(
        "ladder-without-temperature",
        feo_fraction=0.2,
        temperature_K=1500.0,
    )
    if temperature_state == "missing":
        key["controls"].pop("T_K")
    else:
        key["controls"]["T_K"] = None
    db_path = tmp_path / f"ladder-without-temperature-{temperature_state}.sqlite"
    _put_c3a_payload(db_path, key, "ladder-without-temperature")

    rung_tag = rrd.PHYSICS_BUCKET_LADDER_RUNGS[0][0]
    rung_key = rrd.canonical_physics_ladder_bucket_key_from_replay_key(
        key,
        rung_tag,
    )
    rung_hash = rrd._sha256(canonical_json_bytes(rung_key))
    assert PT1PersistentEquilibriumStore(db_path).get_by_physics_ladder_bucket(
        artifact="equilibrium_post_record",
        rung_tag=rung_tag,
        rung_key=rung_key,
        rung_hash=rung_hash,
        query_key=key if include_query_key else None,
    ) is not None


@pytest.mark.parametrize("strict_source_validation", (False, True))
def test_pt1_copy_handles_current_codec_non_mapping_payload_by_policy(
    tmp_path: Path,
    strict_source_validation: bool,
) -> None:
    source_db = tmp_path / f"non-mapping-copy-source-{strict_source_validation}.sqlite"
    target_db = tmp_path / f"non-mapping-copy-target-{strict_source_validation}.sqlite"
    key = _c3a_ladder_key(
        "non-mapping-copy",
        feo_fraction=0.2,
        temperature_K=1500.0,
    )
    _put_c3a_payload(source_db, key, "non-mapping-copy")
    key_hash = _key_hash(key)
    payload_bytes = b"null"
    with sqlite3.connect(source_db) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_bytes = ?, payload_sha256 = ? WHERE key_hash = ?",
            (
                sqlite3.Binary(payload_bytes),
                rrd._sha256(payload_bytes),
                key_hash,
            ),
        )

    if strict_source_validation:
        with pytest.raises(GrindSourceGateError):
            rrd._copy_pt1_equilibrium_rows(
                (source_db,),
                target_db,
                require_capture_epoch_match=False,
                strict_source_validation=True,
            )
        assert _persistent_artifact_count(
            target_db,
            "equilibrium_post_record",
        ) == 0
    else:
        result = rrd._copy_pt1_equilibrium_rows(
            (source_db,),
            target_db,
            require_capture_epoch_match=False,
        )
        assert result["sources"][0]["inserted_rows"] == 1
        with sqlite3.connect(target_db) as conn:
            (copied_payload_bytes,) = conn.execute(
                f"SELECT payload_bytes FROM {PT1_EQUILIBRIUM_TABLE} "
                "WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        assert bytes(copied_payload_bytes) == payload_bytes
        assert PT1PersistentEquilibriumStore(target_db).get(
            artifact="equilibrium_post_record",
            key=key,
            key_bytes=canonical_json_bytes(key),
            key_hash=key_hash,
        ) is None


def test_pt1_local_recapture_write_gates_and_rebuilds_missing_indexes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "local-recapture-missing-index.sqlite"
    key = _c3a_ladder_key(
        "local-recapture-missing-index",
        feo_fraction=0.2,
        temperature_K=1500.0,
    )
    _put_c3a_payload(db_path, key, "local-recapture-missing-index")
    key_hash = _key_hash(key)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"UPDATE {PT1_EQUILIBRIUM_TABLE} "
            "SET payload_codec_version = NULL, "
            "physics_bucket_schema_version = NULL WHERE key_hash = ?",
            (key_hash,),
        )
        payload_bytes, payload_hash = conn.execute(
            f"SELECT payload_bytes, payload_sha256 FROM "
            f"{PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    payload_bytes = bytes(payload_bytes)
    payload = json.loads(payload_bytes)
    gate_inputs: list[dict[str, Any]] = []
    original_gate = rrd._gate_row_for_write

    def record_gate(row: Mapping[str, Any]) -> dict[str, Any]:
        gate_inputs.append(dict(row))
        return original_gate(row)

    monkeypatch.setattr(rrd, "_gate_row_for_write", record_gate)
    PT1PersistentEquilibriumStore(db_path).put(
        artifact="equilibrium_post_record",
        key=key,
        key_bytes=canonical_json_bytes(key),
        key_hash=key_hash,
        payload=payload,
        payload_bytes=payload_bytes,
        payload_hash=str(payload_hash),
    )

    assert len(gate_inputs) == 2
    assert gate_inputs[-1]["physics_bucket_schema_version"] is None
    assert gate_inputs[-1]["_write_rebuild_indexes"] is True
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            f"SELECT * FROM {PT1_EQUILIBRIUM_TABLE} WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    assert row is not None
    assert all(
        row[column] is not None
        for column in rrd._pt1_physics_index_column_names()
    )

    store = PT1PersistentEquilibriumStore(db_path)
    bucket_key = canonical_physics_bucket_key_from_replay_key(key)
    bucket_bytes = canonical_json_bytes(bucket_key)
    assert store.get_by_physics_bucket(
        artifact="equilibrium_post_record",
        physics_bucket_key=bucket_key,
        physics_bucket_bytes=bucket_bytes,
        physics_bucket_hash=rrd._sha256(bucket_bytes),
        query_key=key,
    ) is not None
