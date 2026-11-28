from __future__ import annotations

import gc
import hashlib
import json
import os
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulator import engine_binding_admission as admission
from simulator.backends import CachedRealBackend
from simulator.engine_binding_admission import (
    BindingAssessmentCandidate,
    BindingIdentity,
    EngineBindingAdmissionError,
    assess_bindings,
    assessment_candidates,
    authorize_binding,
    binding_admission_run_notice,
    install_provenance,
    live_cache_eligibility,
    version_getter_provenance,
)
from simulator.reduced_real_determinism import PT0DeterminismStore


FIXTURES = Path(__file__).parent / "fixtures"
SYNTHETIC_PINS = FIXTURES / "binding_admission_synthetic"
SYNTHETIC_IDENTITY = BindingIdentity(
    engine_id="synthetic-fake",
    model_id="fixture-model-v1",
    binding_revision="synthetic-r1",
    transport="subprocess",
)
SYNTHETIC_CURVE = {
    "source": "gate_liquid_fraction:authoritative:synthetic-fake",
    "solidus_T_C": 1000.0,
    "liquidus_T_C": 1300.0,
    "path": ((1000.0, 0.0), (1300.0, 1.0)),
}


def _configured_alphamelts_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: bytes | None,
) -> tuple[BindingIdentity, Path]:
    import simulator.engine_local_config as engine_config

    binary = tmp_path / "alphamelts"
    if content is not None:
        binary.write_bytes(content)
    (tmp_path / "engines.local.toml").write_text(
        "[paths]\n" f"alphamelts_binary_path = {json.dumps(str(binary))}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        engine_config,
        "config_path",
        lambda: tmp_path / "engines.local.toml",
    )
    return BindingIdentity(
        "alphamelts", "MELTSv1.0.2", "fixture-r1", "subprocess"
    ), binary


def test_artifact_digest_matches_independent_file_and_directory_composition(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.bin"
    second = tmp_path / "second.bin"
    first_bytes = b"first fixture contents\x00"
    second_bytes = b"second fixture contents\x01"
    first.write_bytes(first_bytes)
    second.write_bytes(second_bytes)

    expected_file = hashlib.sha256(first_bytes).hexdigest()
    entries = [
        ("first.bin", hashlib.sha256(first_bytes).hexdigest()),
        ("second.bin", hashlib.sha256(second_bytes).hexdigest()),
    ]
    encoded_entries = json.dumps(
        entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    expected_directory = hashlib.sha256(encoded_entries).hexdigest()

    assert admission._artifact_digest(first) == expected_file
    assert admission._artifact_digest(tmp_path) == expected_directory


def test_install_provenance_repeats_equal_mapping_and_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity, _binary = _configured_alphamelts_identity(
        tmp_path, monkeypatch, b"stable engine bytes"
    )

    first = install_provenance(identity)
    second = install_provenance(identity)

    assert first == second
    assert admission.admission_fingerprint(
        identity, first
    ) == admission.admission_fingerprint(identity, second)


@pytest.mark.parametrize(
    ("change", "initial", "replacement"),
    [
        ("different_size", b"old", b"replacement"),
        ("same_size_mtime", b"old bytes", b"new bytes"),
        ("replace_same_size_mtime", b"old bytes", b"new bytes"),
        ("appears", None, b"newly present"),
        ("deleted", b"present", None),
    ],
)
def test_install_provenance_detects_engine_file_changes(
    change: str,
    initial: bytes | None,
    replacement: bytes | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity, binary = _configured_alphamelts_identity(
        tmp_path, monkeypatch, initial
    )
    before = install_provenance(identity)["runtime_artifacts"][
        "alphamelts_binary_path"
    ]
    old_mtime_ns = binary.stat().st_mtime_ns if binary.exists() else None

    if change == "appears":
        binary.write_bytes(replacement or b"")
    elif change == "deleted":
        binary.unlink()
    elif change == "replace_same_size_mtime":
        candidate = tmp_path / "replacement.bin"
        candidate.write_bytes(replacement or b"")
        os.utime(candidate, ns=(candidate.stat().st_atime_ns, old_mtime_ns))
        os.replace(candidate, binary)
    else:
        binary.write_bytes(replacement or b"")
        if change == "same_size_mtime":
            os.utime(binary, ns=(binary.stat().st_atime_ns, old_mtime_ns))

    after = install_provenance(identity)["runtime_artifacts"][
        "alphamelts_binary_path"
    ]
    assert after != before


@pytest.mark.parametrize(
    ("identity", "backend_attribute", "artifact_name"),
    [
        (
            BindingIdentity("alphamelts", "MELTSv1.0.2", "alphamelts-r1", "subprocess"),
            "_binary_path",
            "alphamelts_selected_binary",
        ),
        (
            BindingIdentity("alphamelts", "MELTSv1.0.2", "alphamelts-r1", "python_api"),
            "_pet_module",
            "alphamelts_python_api_module",
        ),
        (
            BindingIdentity("thermoengine", "MELTSv1.0.2", "thermoengine-r1", "native"),
            "_thermoengine",
            "thermoengine_module",
        ),
        (
            BindingIdentity("magemin", "ig", "magemin-ig-r1", "subprocess"),
            "_binary_path",
            "magemin_selected_binary",
        ),
    ],
)
def test_install_provenance_records_selected_producer_artifact(
    identity: BindingIdentity,
    backend_attribute: str,
    artifact_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as engine_config

    config_path = tmp_path / "engines.local.toml"
    config_path.write_text("[paths]\n", encoding="utf-8")
    monkeypatch.setattr(
        engine_config,
        "config_path",
        lambda: config_path,
    )
    artifact_path = tmp_path / artifact_name
    artifact_bytes = b"selected producer artifact"
    artifact_path.write_bytes(artifact_bytes)
    selected = (
        SimpleNamespace(__file__=str(artifact_path))
        if backend_attribute in {"_pet_module", "_thermoengine"}
        else artifact_path
    )
    backend = SimpleNamespace(**{backend_attribute: selected})

    provenance = install_provenance(identity, runtime_backend=backend)

    assert provenance["runtime_artifacts"][artifact_name]["sha256"] == (
        hashlib.sha256(artifact_bytes).hexdigest()
    )
    assert admission._selected_producer_digest(identity, provenance) == (
        hashlib.sha256(artifact_bytes).hexdigest()
    )


def test_install_provenance_distinguishes_selected_digest_from_optional_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as engine_config

    config_path = tmp_path / "engines.local.toml"
    config_path.write_text("[paths]\n", encoding="utf-8")
    monkeypatch.setattr(
        engine_config,
        "config_path",
        lambda: config_path,
    )
    identity = BindingIdentity(
        "alphamelts", "MELTSv1.0.2", "alphamelts-r1", "python_api"
    )
    selected_path = tmp_path / "petthermotools.py"
    selected_bytes = b"selected Python API module"
    selected_path.write_bytes(selected_bytes)
    backend = SimpleNamespace(
        _pet_module=SimpleNamespace(__file__=str(selected_path))
    )
    species_catalog = (
        Path(admission.__file__).resolve().parent.parent
        / "data"
        / "species_catalog.yaml"
    ).resolve()
    original_is_file = Path.is_file

    def missing_optional_catalog(path: Path) -> bool:
        if path.resolve() == species_catalog:
            return False
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", missing_optional_catalog)
    provenance = install_provenance(identity, runtime_backend=backend)

    assert provenance["runtime_artifacts"]["alphamelts_python_api_module"][
        "sha256"
    ] == hashlib.sha256(selected_bytes).hexdigest()
    assert provenance["selected_source_digests"]["species_catalog"][
        "sha256"
    ] is None
    assert provenance["binding_provenance_verifiable"] is False
    assert admission._selected_producer_digest(identity, provenance) == (
        hashlib.sha256(selected_bytes).hexdigest()
    )

    backend._pet_module = SimpleNamespace(
        __file__=str(tmp_path / "missing-petthermotools.py")
    )
    unavailable = install_provenance(identity, runtime_backend=backend)
    assert unavailable["runtime_artifacts"]["alphamelts_python_api_module"][
        "sha256"
    ] is None
    assert admission._selected_producer_digest(identity, unavailable) is None


def test_gate_memo_origin_fingerprint_covers_transport_identity() -> None:
    provenance = {
        "binding_provenance_verifiable": True,
        "runtime_artifacts": {
            "alphamelts_selected_binary": {"sha256": "a" * 64},
        },
    }
    subprocess_identity = BindingIdentity(
        "alphamelts", "MELTSv1.0.2", "fixture-r1", "subprocess"
    )
    python_identity = BindingIdentity(
        "alphamelts", "MELTSv1.0.2", "fixture-r1", "python_api"
    )

    assert admission.admission_fingerprint(
        subprocess_identity,
        provenance,
    ) != admission.admission_fingerprint(python_identity, provenance)


def test_openimcc_admission_records_production_default_pack() -> None:
    from simulator.melt_backend import openimcc_bridge as bridge

    backend = bridge.OpenImccMeltBackend()
    assert backend.initialize({})
    provenance = install_provenance(
        admission._SELECTED_PRODUCER_IDENTITIES["openimcc"]
    )
    pack_record = provenance["selected_source_digests"]["openimcc_pack"]

    assert pack_record["sha256"] is not None
    assert pack_record["sha256"] == bridge._pack_digest(backend._pack)
    assert pack_record["model_id"] == backend._pack.model_id


def test_openimcc_admission_digest_tracks_bridge_default_pack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend import openimcc_bridge as bridge

    monkeypatch.setattr(bridge, "DEFAULT_BACKEND_PACK_NAME", "published-core")
    backend = bridge.OpenImccMeltBackend()
    assert backend.initialize({})
    provenance = install_provenance(
        admission._SELECTED_PRODUCER_IDENTITIES["openimcc"]
    )

    pack_record = provenance["selected_source_digests"]["openimcc_pack"]
    assert pack_record["sha256"] == bridge._pack_digest(backend._pack)
    assert pack_record["model_id"] == backend._pack.model_id


def test_openimcc_admission_fails_closed_when_pack_cannot_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend import openimcc_bridge as bridge

    def unavailable(_pack_name: str):
        raise ValueError("pack unavailable")

    monkeypatch.setattr(bridge, "_load_pack", unavailable)
    provenance = install_provenance(
        admission._SELECTED_PRODUCER_IDENTITIES["openimcc"]
    )

    pack_record = provenance["selected_source_digests"]["openimcc_pack"]
    assert pack_record["sha256"] is None
    assert pack_record["error"] == "ValueError"


def _candidate(
    identity: BindingIdentity = SYNTHETIC_IDENTITY,
    *,
    curve: dict | None = None,
    provenance: dict | None = None,
) -> BindingAssessmentCandidate:
    return BindingAssessmentCandidate(
        identity=identity,
        artifact="freeze_gate_curve",
        simulator=None,
        result=curve or SYNTHETIC_CURVE,
        provenance=provenance
        or {
            "binding_provenance_verifiable": True,
            "runtime_artifact": "test-only",
        },
    )


def _assess(tmp_path: Path, candidate: BindingAssessmentCandidate):
    receipt_path = tmp_path / "engines.local.binding-admission.json"
    assess_bindings(
        [candidate],
        pin_directory=SYNTHETIC_PINS,
        receipt_path=receipt_path,
    )
    return receipt_path


def test_synthetic_reviewed_pin_admits_matching_projection(tmp_path: Path) -> None:
    candidate = _candidate()
    receipt_path = _assess(tmp_path, candidate)
    results = assess_bindings(
        [candidate], pin_directory=SYNTHETIC_PINS, receipt_path=receipt_path
    )

    assert results[0].status == "admitted"
    admitted = authorize_binding(
        SYNTHETIC_IDENTITY,
        candidate.provenance,
        receipt_path=receipt_path,
    )
    assert BindingIdentity.from_mapping(admitted["identity"]) == SYNTHETIC_IDENTITY
    receipt = json.loads(receipt_path.read_text())
    assert receipt["entries"][0]["comparison"]["status"] == "matched"


def test_projection_mismatch_is_recorded_but_not_admitted(tmp_path: Path) -> None:
    candidate = _candidate(curve={**SYNTHETIC_CURVE, "liquidus_T_C": 1301.0})
    receipt_path = _assess(tmp_path, candidate)
    results = assess_bindings(
        [candidate], pin_directory=SYNTHETIC_PINS, receipt_path=receipt_path
    )

    assert results[0].status == "failed"
    with pytest.raises(EngineBindingAdmissionError, match="differs"):
        authorize_binding(
            SYNTHETIC_IDENTITY,
            candidate.provenance,
            receipt_path=receipt_path,
        )


def test_matching_projection_with_unverifiable_install_is_not_admitted(
    tmp_path: Path,
) -> None:
    candidate = _candidate(
        provenance={
            "binding_provenance_verifiable": False,
            "runtime_artifact": "test-only",
        }
    )
    receipt_path = _assess(tmp_path, candidate)

    results = assess_bindings(
        [candidate], pin_directory=SYNTHETIC_PINS, receipt_path=receipt_path
    )

    assert results[0].status == "failed"
    assert results[0].reason == "install provenance unverifiable"
    with pytest.raises(EngineBindingAdmissionError, match="unverifiable"):
        authorize_binding(
            SYNTHETIC_IDENTITY,
            candidate.provenance,
            receipt_path=receipt_path,
        )


def test_missing_receipt_is_a_typed_refusal(tmp_path: Path) -> None:
    with pytest.raises(EngineBindingAdmissionError, match="receipt missing"):
        authorize_binding(
            SYNTHETIC_IDENTITY,
            {"runtime_artifact": "test-only"},
            receipt_path=tmp_path / "missing.json",
        )


@pytest.mark.parametrize("failure", ["failed", "stale", "transport-mismatched"])
def test_failed_stale_and_transport_mismatched_receipts_refuse(
    tmp_path: Path,
    failure: str,
) -> None:
    candidate = _candidate()
    receipt_path = _assess(tmp_path, candidate)
    results = assess_bindings(
        [candidate], pin_directory=SYNTHETIC_PINS, receipt_path=receipt_path
    )
    receipt = json.loads(receipt_path.read_text())
    entry = receipt["entries"][0]
    if failure == "failed":
        entry["status"] = "failed"
        entry["reason"] = "reviewed projection did not match"
    elif failure == "stale":
        entry["provenance"]["runtime_artifact"] = "different-install"
    else:
        entry["identity"]["transport"] = "python_api"
    receipt_path.write_text(json.dumps(receipt))

    with pytest.raises(EngineBindingAdmissionError):
        authorize_binding(
            SYNTHETIC_IDENTITY,
            candidate.provenance,
            receipt_path=receipt_path,
        )


def test_alpha_subprocess_receipt_does_not_admit_python_api(tmp_path: Path) -> None:
    candidate = _candidate()
    receipt_path = _assess(tmp_path, candidate)
    results = assess_bindings(
        [candidate], pin_directory=SYNTHETIC_PINS, receipt_path=receipt_path
    )

    assert results[0].status == "admitted"
    with pytest.raises(EngineBindingAdmissionError, match="transport mismatch"):
        authorize_binding(
            BindingIdentity(
                engine_id="synthetic-fake",
                model_id="fixture-model-v1",
                binding_revision="synthetic-r1",
                transport="python_api",
            ),
            candidate.provenance,
            receipt_path=receipt_path,
        )


def test_missing_real_pin_reports_no_reviewed_pins_and_admits_nothing(
    tmp_path: Path,
) -> None:
    candidate = _candidate(
        BindingIdentity(
            engine_id="thermoengine",
            model_id="MELTSv1.0.2",
            binding_revision="thermoengine-r1",
            transport="native",
        )
    )
    receipt_path = tmp_path / "receipt.json"
    results = assess_bindings(
        [candidate],
        pin_directory=tmp_path / "no-pins",
        receipt_path=receipt_path,
    )

    assert results[0].status == "failed"
    assert results[0].reason == "no reviewed pins for thermoengine/native"
    with pytest.raises(EngineBindingAdmissionError, match="no reviewed pins"):
        authorize_binding(
            candidate.identity,
            candidate.provenance,
            receipt_path=receipt_path,
        )


def test_failed_version_getter_records_typed_unknown_not_unavailable() -> None:
    state = version_getter_provenance(
        lambda: (_ for _ in ()).throw(RuntimeError("getter failed"))
    )

    assert state == {
        "tag": "unknown",
        "value": None,
        "reason": "version getter failed: RuntimeError",
    }
    assert state["value"] != "unavailable"


def test_magemin_slot_failure_propagates_through_version_identity_probes():
    from simulator.backends import _live_backend_identity
    from simulator.melt_backend.magemin import (
        _MAGEMinSubprocessSlotUnavailable,
    )
    from simulator.reduced_real_determinism import _provider_engine_version

    slot_error = _MAGEMinSubprocessSlotUnavailable(
        "injected MAGEMin slot acquisition failure"
    )

    def fail_version():
        raise slot_error

    with pytest.raises(_MAGEMinSubprocessSlotUnavailable):
        version_getter_provenance(fail_version)

    backend = SimpleNamespace(
        name="magemin",
        get_engine_version=fail_version,
    )
    with pytest.raises(_MAGEMinSubprocessSlotUnavailable):
        _live_backend_identity(backend)
    with pytest.raises(_MAGEMinSubprocessSlotUnavailable):
        _provider_engine_version(SimpleNamespace(_backend=backend))


@pytest.mark.parametrize('cached_real', [False, True], ids=['backend', 'cached-real'])
@pytest.mark.parametrize('failure_stage', ['identity', 'provenance'])
def test_magemin_slot_failure_is_terminal_through_live_cache_admission(
    monkeypatch: pytest.MonkeyPatch,
    cached_real: bool,
    failure_stage: str,
) -> None:
    from simulator.melt_backend.magemin import (
        _MAGEMinSubprocessSlotUnavailable,
    )

    slot_error = _MAGEMinSubprocessSlotUnavailable(
        'injected MAGEMin slot acquisition failure'
    )

    def fail(*_args: object, **_kwargs: object) -> None:
        raise slot_error

    if cached_real:
        monkeypatch.setattr(
            admission,
            'binding_identity_for_cached_real',
            fail if failure_stage == 'identity' else lambda _config: SYNTHETIC_IDENTITY,
        )
        monkeypatch.setattr(admission, 'current_cached_real_provenance', fail)
        backend = SimpleNamespace(config={}, _admitted_bindings={})
    else:
        monkeypatch.setattr(
            admission,
            'binding_identity_for_backend',
            fail if failure_stage == 'identity' else lambda _backend: SYNTHETIC_IDENTITY,
        )
        monkeypatch.setattr(admission, 'current_backend_provenance', fail)
        backend = SimpleNamespace(config=None, name='magemin')
    sim = SimpleNamespace(backend=backend)
    check_eligibility = (
        admission.cached_real_live_cache_eligibility
        if cached_real
        else admission.live_binding_cache_eligibility
    )

    with pytest.raises(_MAGEMinSubprocessSlotUnavailable):
        check_eligibility(
            sim,
            provider_role=None,
            artifact='equilibrium_post_record',
        )


@pytest.mark.parametrize('cached_real', [False, True], ids=['backend', 'cached-real'])
def test_magemin_slot_failure_is_terminal_through_replay_admission(
    monkeypatch: pytest.MonkeyPatch,
    cached_real: bool,
) -> None:
    from simulator.melt_backend.magemin import (
        _MAGEMinSubprocessSlotUnavailable,
    )

    slot_error = _MAGEMinSubprocessSlotUnavailable(
        'injected MAGEMin slot acquisition failure'
    )

    def fail(*_args: object, **_kwargs: object) -> None:
        raise slot_error

    if cached_real:
        monkeypatch.setattr(
            admission,
            'binding_identity_for_cached_real',
            lambda _config: SYNTHETIC_IDENTITY,
        )
        monkeypatch.setattr(admission, 'current_cached_real_provenance', fail)
        sim = SimpleNamespace(
            backend=SimpleNamespace(config={}, _admitted_bindings={})
        )
        authorize = admission.authorize_cached_real_replay
    else:
        monkeypatch.setattr(
            admission,
            'binding_identity_for_backend',
            lambda _backend: SYNTHETIC_IDENTITY,
        )
        monkeypatch.setattr(admission, 'current_backend_provenance', fail)
        sim = SimpleNamespace(backend=SimpleNamespace(config=None, name='magemin'))
        authorize = admission.authorize_sim_binding_replay

    with pytest.raises(_MAGEMinSubprocessSlotUnavailable):
        authorize(sim)


def test_version_state_has_one_owner_and_receipt_bytes_are_unchanged(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import StateTag as BatteryStateTag
    from simulator.battery.records import State as BatteryState

    assert BatteryState.__module__ == "simulator.state_types"
    assert BatteryStateTag.__module__ == "simulator.state_types"
    assert type(admission._version_getter_state(lambda: "fixture-runtime")) is BatteryState

    def fail() -> None:
        raise RuntimeError("fixture getter failure")

    receipt = {
        "schema_version": 1,
        "assessed_at": "2026-10-09T00:00:00+00:00",
        "entries": [{
            "identity": SYNTHETIC_IDENTITY.as_dict(),
            "status": "admitted",
            "reason": None,
            "artifact": "freeze_gate_curve",
            "comparison": {
                "status": "matched",
                "pin": "synthetic.json",
                "projection_sha256": "0123456789abcdef",
            },
            "provenance": {
                "binding_provenance_verifiable": True,
                "runtime_version": version_getter_provenance(
                    lambda: "fixture-runtime"
                ),
                "calibration_version": version_getter_provenance(fail),
            },
        }],
    }
    receipt_path = tmp_path / "receipt.json"
    admission._write_receipt(receipt_path, receipt)

    assert receipt_path.read_bytes() == (
        b'{\n'
        b'  "assessed_at": "2026-10-09T00:00:00+00:00",\n'
        b'  "entries": [\n'
        b'    {\n'
        b'      "artifact": "freeze_gate_curve",\n'
        b'      "comparison": {\n'
        b'        "pin": "synthetic.json",\n'
        b'        "projection_sha256": "0123456789abcdef",\n'
        b'        "status": "matched"\n'
        b'      },\n'
        b'      "identity": {\n'
        b'        "binding_revision": "synthetic-r1",\n'
        b'        "engine_id": "synthetic-fake",\n'
        b'        "model_id": "fixture-model-v1",\n'
        b'        "transport": "subprocess"\n'
        b'      },\n'
        b'      "provenance": {\n'
        b'        "binding_provenance_verifiable": true,\n'
        b'        "calibration_version": {\n'
        b'          "reason": "version getter failed: RuntimeError",\n'
        b'          "tag": "unknown",\n'
        b'          "value": null\n'
        b'        },\n'
        b'        "runtime_version": {\n'
        b'          "reason": null,\n'
        b'          "tag": "value",\n'
        b'          "value": "fixture-runtime"\n'
        b'        }\n'
        b'      },\n'
        b'      "reason": null,\n'
        b'      "status": "admitted"\n'
        b'    }\n'
        b'  ],\n'
        b'  "schema_version": 1\n'
        b'}\n'
    )


def test_install_provenance_binds_alpha_subprocess_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.engine_local_config as engine_config

    monkeypatch.setattr(
        engine_config,
        "config_path",
        lambda: tmp_path / "engines.local.toml",
    )
    monkeypatch.delenv("ALPHAMELTS_CALC_MODE", raising=False)
    identity = BindingIdentity(
        "alphamelts",
        "MELTSv1.0.2",
        "alphamelts-r1",
        "subprocess",
    )
    initial = install_provenance(identity)["runtime_environment"]
    monkeypatch.setenv("ALPHAMELTS_CALC_MODE", "conflicting-mode")
    changed = install_provenance(identity)["runtime_environment"]

    assert initial["sha256"] != changed["sha256"]


def test_cached_real_admission_lifecycle_clears_and_publishes_after_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provenance = {"binding_provenance_verifiable": True, "runtime": "test"}
    authorized = True

    class LiveBackend:
        initialized = True
        available = True

        def initialize(self, _config=None):
            return self.initialized

        def is_available(self):
            return self.available

        def get_engine_version(self):
            return "synthetic-fake test"

    def authorize(identity, _provenance):
        if not authorized:
            raise EngineBindingAdmissionError(identity, "receipt stale")
        return {"status": "admitted"}

    monkeypatch.setattr(
        admission,
        "binding_identity_for_cached_real",
        lambda _config: SYNTHETIC_IDENTITY,
    )
    monkeypatch.setattr(
        admission,
        "binding_identity_for_backend",
        lambda _backend: SYNTHETIC_IDENTITY,
    )
    monkeypatch.setattr(
        admission,
        "cached_real_provenance",
        lambda _config, _backend: provenance,
    )
    monkeypatch.setattr(admission, "authorize_binding", authorize)
    live = LiveBackend()
    facade = CachedRealBackend(
        config=SimpleNamespace(
            miss_policy="live-fill",
            authorized_backend_family=SimpleNamespace(name="ALPHAMELTS"),
        ),
        live_backend=live,
    )

    assert facade._admitted_bindings == {}
    live.initialized = False
    assert not facade.initialize()
    assert facade._admitted_bindings == {}

    live.initialized = True
    assert facade.initialize()
    assert facade._admitted_bindings == {
        SYNTHETIC_IDENTITY.producer_transport: admission.admission_fingerprint(
            SYNTHETIC_IDENTITY,
            provenance,
        )
    }

    live.initialized = False
    assert not facade.initialize()
    assert facade._admitted_bindings == {}

    live.initialized = True
    authorized = False
    assert facade.initialize()
    assert facade._admitted_bindings == {}
    assert facade._binding_admission_errors[
        SYNTHETIC_IDENTITY.producer_transport
    ].reason == "receipt stale"


def test_direct_live_constructor_does_not_admit_mismatched_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mismatch = BindingIdentity(
        engine_id="synthetic-fake",
        model_id="fixture-model-v1",
        binding_revision="synthetic-r1",
        transport="python_api",
    )
    provenance = {"binding_provenance_verifiable": True}

    class LiveBackend:
        def initialize(self, _config=None):
            return True

        def is_available(self):
            return True

        def get_engine_version(self):
            return "synthetic-fake test"

    monkeypatch.setattr(
        admission,
        "binding_identity_for_cached_real",
        lambda _config: SYNTHETIC_IDENTITY,
    )
    monkeypatch.setattr(
        admission,
        "binding_identity_for_backend",
        lambda _backend: mismatch,
    )
    monkeypatch.setattr(
        admission,
        "cached_real_provenance",
        lambda _config, _backend: provenance,
    )
    monkeypatch.setattr(
        admission,
        "authorize_binding",
        lambda identity, _provenance: {
            "status": "admitted",
            "identity": identity.as_dict(),
        },
    )

    facade = CachedRealBackend(
        config=SimpleNamespace(
            miss_policy="live-fill",
            authorized_backend_family=SimpleNamespace(name="ALPHAMELTS"),
        ),
        live_backend=LiveBackend(),
    )

    assert facade.initialize()
    assert facade._admitted_bindings == {}
    error = facade._binding_admission_errors[SYNTHETIC_IDENTITY.producer_transport]
    assert isinstance(error, EngineBindingAdmissionError)
    assert "live backend identity mismatch" in error.reason
    assert error.__traceback__ is None
    assert error.__cause__ is None
    assert error.__context__ is None


def _run_fake_alpha_python_api_probe(
    monkeypatch: pytest.MonkeyPatch,
    identity: BindingIdentity,
    *,
    actual_mode: str,
) -> dict[str, object]:
    from simulator import backends, config

    requested: dict[str, object] = {}
    actual_model = identity.model_id
    if actual_mode != identity.transport:
        from simulator.config import resolve_alphamelts_subprocess_model

        actual_model, _ = resolve_alphamelts_subprocess_model(None)

    actual_backend = SimpleNamespace(
        name="AlphaMELTS",
        real_backend_family=SimpleNamespace(name="ALPHAMELTS"),
        _model=actual_model,
        _mode=actual_mode,
    )

    def resolve_backend(name, _policy, *, backend_config):
        requested["name"] = name
        requested["backend_config"] = backend_config
        return actual_backend

    class FakeSimulator:
        melt = SimpleNamespace(temperature_C=1000.0, p_total_mbar=1000.0)

        def load_batch(self, *_args, **_kwargs):
            return None

        def start_campaign(self, *_args, **_kwargs):
            return None

        def _get_equilibrium(self):
            return object()

    monkeypatch.setattr(backends, "resolve_backend", resolve_backend)
    monkeypatch.setattr(backends, "build_simulator", lambda _config: FakeSimulator())
    monkeypatch.setattr(
        config,
        "load_config_bundle",
        lambda: SimpleNamespace(
            setpoints={},
            feedstocks={},
            vapor_pressures={},
        ),
    )
    monkeypatch.setattr(
        admission,
        "selected_binding_provenance",
        lambda *_args: {"binding_provenance_verifiable": True},
    )
    admission._run_binding_probe(
        identity,
        "equilibrium_post_record",
        {"active_backend": "internal-analytical"},
    )
    return requested


def test_alpha_python_api_probe_forces_candidate_mode_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = next(
        identity
        for identity, artifact in admission.known_binding_assessment_targets()
        if identity.engine_id == "alphamelts"
        and identity.transport == "python_api"
        and artifact == "equilibrium_post_record"
    )

    requested = _run_fake_alpha_python_api_probe(
        monkeypatch,
        identity,
        actual_mode="python_api",
    )

    assert requested == {
        "name": "alphamelts",
        "backend_config": {"mode": "python_api", "model": identity.model_id},
    }


def test_alpha_python_api_probe_refuses_resolved_transport_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = next(
        identity
        for identity, artifact in admission.known_binding_assessment_targets()
        if identity.engine_id == "alphamelts"
        and identity.transport == "python_api"
        and artifact == "equilibrium_post_record"
    )

    with pytest.raises(ValueError, match="resolved backend identity mismatch"):
        _run_fake_alpha_python_api_probe(
            monkeypatch,
            identity,
            actual_mode="subprocess",
        )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_magemin_binding_probe_forwards_redox_state_to_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator import backends, config
    from simulator.accounting.ledger import AtomLedger
    from simulator.chemistry.kernel import (
        CapabilityProfile,
        ChemistryIntent,
        IntentResult,
    )
    from simulator.fe_redox import RedoxState

    identity = next(
        identity
        for identity, artifact in admission.known_binding_assessment_targets()
        if identity.engine_id == 'magemin' and artifact == 'freeze_gate_curve'
    )
    state = RedoxState.absolute(-9.0)
    captured = []

    class RecordingProvider:
        def capability_profile(self):
            return CapabilityProfile(
                provider_id='probe-magemin',
                intents=frozenset({ChemistryIntent.GATE_LIQUID_FRACTION}),
                is_authoritative_for=frozenset({
                    ChemistryIntent.GATE_LIQUID_FRACTION
                }),
                declared_accounts=frozenset({'process.cleaned_melt'}),
            )

        def dispatch(self, request):
            captured.append(request)
            return IntentResult(
                intent=request.intent,
                status='ok',
                transition=None,
            )

    class FakeSimulator:
        melt = SimpleNamespace(temperature_C=1000.0, p_total_mbar=1000.0)
        atom_ledger = AtomLedger()
        species_formula_registry = {}

        def load_batch(self, *_args, **_kwargs):
            return None

        def start_campaign(self, *_args, **_kwargs):
            return None

        def _dispatch_only(self, *_args, **_kwargs):
            return None

        def _freeze_gate_curve(self):
            return self._dispatch_only(
                ChemistryIntent.GATE_LIQUID_FRACTION,
                control_inputs={},
                fO2_log=-9.0,
                redox_state=state,
            )

    class FakeMAGEMinProvider(RecordingProvider):
        def __init__(self):
            self._backend = object()

    monkeypatch.setattr(backends, 'resolve_backend', lambda *_a, **_k: object())
    monkeypatch.setattr(backends, 'build_simulator', lambda _cfg: FakeSimulator())
    monkeypatch.setattr(
        config,
        'load_config_bundle',
        lambda: SimpleNamespace(
            setpoints={}, feedstocks={}, vapor_pressures={}
        ),
    )
    monkeypatch.setattr(
        admission,
        'selected_binding_provenance',
        lambda *_args: {'binding_provenance_verifiable': True},
    )
    monkeypatch.setattr(
        'engines.magemin.provider.MAGEMinShadowProvider',
        FakeMAGEMinProvider,
    )

    admission._run_binding_probe(
        identity,
        'freeze_gate_curve',
        {'active_backend': 'magemin'},
    )

    assert captured[0].redox_state is state


def test_direct_replay_only_constructor_uses_receipt_authorizer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def authorize(identity, provenance):
        calls.append((identity, provenance))
        return {"status": "admitted"}

    monkeypatch.setattr(
        admission,
        "binding_identity_for_cached_real",
        lambda _config: SYNTHETIC_IDENTITY,
    )
    monkeypatch.setattr(
        admission,
        "cached_real_provenance",
        lambda _config, _backend: {"binding_provenance_verifiable": True},
    )
    monkeypatch.setattr(admission, "authorize_binding", authorize)

    facade = CachedRealBackend(
        config=SimpleNamespace(
            miss_policy="fail-loud",
            authorized_backend_family=SimpleNamespace(name="ALPHAMELTS"),
        ),
        live_backend=None,
    )

    assert calls == [(SYNTHETIC_IDENTITY, {"binding_provenance_verifiable": True})]
    assert SYNTHETIC_IDENTITY.producer_transport in facade._admitted_bindings


def test_cached_replay_error_is_raised_from_a_fresh_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        admission,
        "binding_identity_for_cached_real",
        lambda _config: SYNTHETIC_IDENTITY,
    )
    monkeypatch.setattr(
        admission,
        "cached_real_provenance",
        lambda _config, _backend: {"binding_provenance_verifiable": True},
    )

    def refuse(identity, _provenance):
        raise EngineBindingAdmissionError(identity, "receipt missing")

    monkeypatch.setattr(admission, "authorize_binding", refuse)
    facade = CachedRealBackend(
        config=SimpleNamespace(
            miss_policy="fail-loud",
            authorized_backend_family=SimpleNamespace(name="ALPHAMELTS"),
        ),
        live_backend=None,
    )

    with pytest.raises(
        EngineBindingAdmissionError,
        match="receipt missing",
    ) as excinfo:
        facade.initialize()

    stored = facade._binding_admission_errors[
        SYNTHETIC_IDENTITY.producer_transport
    ]
    assert stored is not excinfo.value
    assert stored.__traceback__ is None
    assert stored.__cause__ is None
    assert stored.__context__ is None


def test_gate_replay_skips_unadmitted_optional_fallback_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.reduced_real_determinism as replay

    monkeypatch.setattr(
        replay,
        "_gate_provider_roles_for_replay",
        lambda _sim: ("authoritative", "fallback"),
    )
    monkeypatch.setattr(
        replay,
        "canonical_replay_key",
        lambda _sim, **kwargs: {"provider_role": kwargs["provider_role"]},
    )
    store = PT0DeterminismStore("replay", db_path=tmp_path / "unused.db")
    authorized_roles = []
    authorized_artifacts = []
    lookup_keys = []

    def authorize(_sim, *, provider_role=None, artifact=None):
        authorized_roles.append(provider_role)
        authorized_artifacts.append(artifact)
        if provider_role == "fallback":
            raise EngineBindingAdmissionError(
                SYNTHETIC_IDENTITY,
                "receipt missing",
            )

    def lookup(_artifact, keys, *, sim):
        lookup_keys.extend(keys)
        return {
            "curve": {
                "source": "gate_liquid_fraction",
                "solidus_T_C": 1000.0,
                "liquidus_T_C": 1300.0,
                "path": [],
            }
        }

    monkeypatch.setattr(store, "_authorize_cached_real_replay", authorize)
    monkeypatch.setattr(store, "_lookup_first_available", lookup)
    sim = SimpleNamespace()

    result = store.replay_gate_curve(sim, fO2_log=-10.0)

    assert result["liquidus_T_C"] == 1300.0
    assert authorized_roles == ["authoritative", "fallback"]
    assert authorized_artifacts == ["freeze_gate_curve", "freeze_gate_curve"]
    assert lookup_keys == [{"provider_role": "authoritative"}]


def test_live_cache_gate_fails_open_and_deduplicates_typed_notice(
    tmp_path: Path,
) -> None:
    sim = SimpleNamespace()
    missing_receipt = tmp_path / "missing.json"

    assert not live_cache_eligibility(
        sim,
        SYNTHETIC_IDENTITY,
        {"runtime_artifact": "test-only"},
        receipt_path=missing_receipt,
    )
    assert not live_cache_eligibility(
        sim,
        SYNTHETIC_IDENTITY,
        {"runtime_artifact": "test-only"},
        receipt_path=missing_receipt,
    )

    notice = binding_admission_run_notice(sim)
    assert notice is not None
    assert len(notice["notices"]) == 1
    assert notice["notices"][0]["type"] == "typed_notice"
    assert notice["notices"][0]["message"] == (
        "Engine binding not admitted on this host (receipt missing); this "
        "only disables cross-process cache replay and capture. Live "
        "computation and its value are unaffected. To admit, run "
        "scripts/assess_engine_bindings.py"
    )
    assert notice["notices"][0]["governs"] == (
        "cross-process cache replay and capture only"
    )

    other_transport = BindingIdentity(
        engine_id=SYNTHETIC_IDENTITY.engine_id,
        model_id=SYNTHETIC_IDENTITY.model_id,
        binding_revision=SYNTHETIC_IDENTITY.binding_revision,
        transport="python_api",
    )
    assert not live_cache_eligibility(
        sim,
        other_transport,
        {"runtime_artifact": "test-only"},
        receipt_path=missing_receipt,
    )
    notice = binding_admission_run_notice(sim)
    assert notice is not None
    assert len(notice["notices"]) == 2


def test_unadmitted_binding_notice_is_cache_only_and_live_value_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.backends import CachedRealConfig

    candidate = _candidate()
    missing_receipt = tmp_path / "missing-binding-admission.json"
    monkeypatch.setattr(
        admission,
        "binding_receipt_path",
        lambda *_args, **_kwargs: missing_receipt,
    )
    monkeypatch.setattr(
        admission,
        "binding_identity_for_cached_real",
        lambda _config: SYNTHETIC_IDENTITY,
    )
    monkeypatch.setattr(
        admission,
        "cached_real_provenance",
        lambda _config, _backend: candidate.provenance,
    )

    class SyntheticLiveEngine:
        def __init__(self) -> None:
            self.inputs: list[tuple[float, float]] = []

        def equilibrate(self, *, temperature_C: float, pressure_bar: float) -> float:
            self.inputs.append((temperature_C, pressure_bar))
            return temperature_C + pressure_bar * 300.0

    engine = SyntheticLiveEngine()
    backend = CachedRealBackend(
        config=CachedRealConfig(
            db_path=tmp_path / "cached-real.db",
            authorized_backend_name=SYNTHETIC_IDENTITY.engine_id,
        ),
        live_backend=engine,
    )
    assert backend._binding_admission_errors
    sim = SimpleNamespace(backend=backend)

    assert not live_cache_eligibility(
        sim,
        SYNTHETIC_IDENTITY,
        candidate.provenance,
        receipt_path=missing_receipt,
    )
    notice = binding_admission_run_notice(sim)
    assert notice is not None
    record = notice["notices"][0]
    assert record["kind"] == "engine_binding_not_admitted"
    assert record["governs"] == "cross-process cache replay and capture only"
    message = record["message"].lower()
    assert "only disables cross-process cache replay and capture" in message
    assert "live computation and its value are unaffected" in message
    assert "run scripts/assess_engine_bindings.py" in message

    unadmitted_value = backend.equilibrate(
        temperature_C=1200.0,
        pressure_bar=2.5,
    )

    receipt_path = _assess(tmp_path, candidate)
    monkeypatch.setattr(
        admission,
        "binding_receipt_path",
        lambda *_args, **_kwargs: receipt_path,
    )
    backend._validate_live_admission()
    assert not backend._binding_admission_errors
    assert live_cache_eligibility(
        sim,
        SYNTHETIC_IDENTITY,
        candidate.provenance,
        receipt_path=receipt_path,
    )
    admitted_value = backend.equilibrate(
        temperature_C=1200.0,
        pressure_bar=2.5,
    )

    assert unadmitted_value == admitted_value
    assert engine.inputs == [(1200.0, 2.5), (1200.0, 2.5)]


def test_selected_binding_refusal_notice_preserves_primary_memo_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_identity = BindingIdentity(
        "builtin-vapor-pressure",
        "builtin-antoine-ellingham",
        "builtin-vapor-pressure-r1",
        "native",
    )
    provenance = {"binding_provenance_verifiable": True}
    monkeypatch.setattr(
        admission,
        "binding_receipt_path",
        lambda *_args, **_kwargs: tmp_path / "missing-binding-admission.json",
    )
    monkeypatch.setattr(
        admission,
        "selected_binding_identities",
        lambda *_args, **_kwargs: (selected_identity,),
    )
    monkeypatch.setattr(
        admission,
        "selected_binding_provenance",
        lambda *_args, **_kwargs: provenance,
    )
    primary_fingerprint = "a" * 64
    sim = SimpleNamespace(
        backend=SimpleNamespace(
            _engine_binding_admission_fingerprint=primary_fingerprint
        )
    )

    assert not admission._live_selected_binding_eligibility(
        sim,
        artifact="freeze_gate_curve",
        provider_role=None,
        primary_producer_evidence=primary_fingerprint,
    )

    notice = binding_admission_run_notice(sim)
    assert notice is not None
    record = notice["notices"][0]
    assert record["governs"] == (
        "cross-process cache replay and capture for the selected binding only"
    )
    message = record["message"].lower()
    assert "selected binding only" in message
    assert "in-process gate-curve memo reuse remains available" in message
    assert "live computation and its value are unaffected" in message
    assert (
        sim.backend._engine_binding_admission_fingerprint
        == primary_fingerprint
    )


def test_gate_curve_memo_is_receipt_free_and_still_records_notice_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_receipt = tmp_path / "missing-binding-admission.json"
    provenance = {
        "binding_provenance_verifiable": True,
        "runtime_artifact": "test-only",
    }
    monkeypatch.setattr(
        admission,
        "binding_receipt_path",
        lambda *_args, **_kwargs: missing_receipt,
    )
    monkeypatch.setattr(
        admission,
        "selected_binding_identities",
        lambda _sim, *, artifact, provider_role=None: (
            (SYNTHETIC_IDENTITY,)
            if artifact == "freeze_gate_curve"
            else ()
        ),
    )
    monkeypatch.setattr(
        admission,
        "selected_binding_provenance",
        lambda _identity, _sim: provenance,
    )
    sim = SimpleNamespace()

    assert admission.gate_curve_memo_eligibility(sim, SYNTHETIC_CURVE)
    assert admission.gate_curve_memo_eligibility(sim, SYNTHETIC_CURVE)

    notice = binding_admission_run_notice(sim)
    assert notice is not None
    assert len(notice["notices"]) == 1
    assert notice["notices"][0]["identity"] == SYNTHETIC_IDENTITY.as_dict()
    assert notice["notices"][0]["reason"] == "receipt missing"


def test_gate_curve_memo_malformed_configuration_raises_typed_error() -> None:
    class MalformedCurve(dict):
        def get(self, *_args, **_kwargs):
            raise ValueError("malformed gate-curve source")

    origin = {"producer_pid": os.getpid()}

    with pytest.raises(ValueError, match="malformed gate-curve configuration") as exc:
        admission.gate_curve_memo_origin_matches(
            SimpleNamespace(),
            MalformedCurve(source="gate_liquid_fraction:authoritative:test"),
            origin,
            fresh_evidence=False,
        )

    assert type(exc.value).__name__ == "_GateCurveConfigurationError"
    assert exc.value != False


@pytest.mark.parametrize("failure", ["failed", "stale", "transport-mismatched"])
def test_live_cache_gate_refuses_failed_stale_and_wrong_transport_receipts(
    tmp_path: Path,
    failure: str,
) -> None:
    candidate = _candidate()
    receipt_path = _assess(tmp_path, candidate)
    receipt = json.loads(receipt_path.read_text())
    entry = receipt["entries"][0]
    if failure == "failed":
        entry["status"] = "failed"
        entry["reason"] = "reviewed projection did not match"
    elif failure == "stale":
        entry["provenance"]["runtime_artifact"] = "different-install"
    else:
        entry["identity"]["transport"] = "python_api"
    receipt_path.write_text(json.dumps(receipt))

    sim = SimpleNamespace()
    assert not live_cache_eligibility(
        sim,
        SYNTHETIC_IDENTITY,
        candidate.provenance,
        receipt_path=receipt_path,
    )
    notice = binding_admission_run_notice(sim)
    assert notice is not None
    assert len(notice["notices"]) == 1
    assert notice["notices"][0]["kind"] == "engine_binding_not_admitted"
    expected_reason = {
        "failed": "reviewed projection did not match",
        "stale": "receipt stale",
        "transport-mismatched": "transport mismatch",
    }[failure]
    assert notice["notices"][0]["reason"] == expected_reason
    assert expected_reason in notice["notices"][0]["message"]


@pytest.mark.parametrize(
    "malformed_identity",
    [None, [], "identity", {**SYNTHETIC_IDENTITY.as_dict(), "engine_id": []}],
)
def test_live_cache_gate_refuses_malformed_receipt_identity(
    tmp_path: Path,
    malformed_identity: object,
) -> None:
    candidate = _candidate()
    receipt_path = _assess(tmp_path, candidate)
    receipt = json.loads(receipt_path.read_text())
    receipt["entries"][0]["identity"] = malformed_identity
    receipt_path.write_text(json.dumps(receipt))

    sim = SimpleNamespace()
    assert not live_cache_eligibility(
        sim,
        SYNTHETIC_IDENTITY,
        candidate.provenance,
        receipt_path=receipt_path,
    )
    notice = binding_admission_run_notice(sim)
    assert notice is not None
    assert len(notice["notices"]) == 1
    assert notice["notices"][0]["reason"] == "receipt invalid"


def test_live_cache_gate_refuses_non_mapping_receipt_entry(
    tmp_path: Path,
) -> None:
    candidate = _candidate()
    receipt_path = _assess(tmp_path, candidate)
    receipt = json.loads(receipt_path.read_text())
    receipt["entries"][0] = None
    receipt_path.write_text(json.dumps(receipt))

    sim = SimpleNamespace()
    assert not live_cache_eligibility(
        sim,
        SYNTHETIC_IDENTITY,
        candidate.provenance,
        receipt_path=receipt_path,
    )
    notice = binding_admission_run_notice(sim)
    assert notice is not None
    assert notice["notices"][0]["reason"] == "receipt invalid"


def test_replay_authorizer_refuses_malformed_receipt_identity(
    tmp_path: Path,
) -> None:
    candidate = _candidate()
    receipt_path = _assess(tmp_path, candidate)
    receipt = json.loads(receipt_path.read_text())
    receipt["entries"][0]["identity"] = None
    receipt_path.write_text(json.dumps(receipt))

    with pytest.raises(EngineBindingAdmissionError, match="receipt invalid"):
        authorize_binding(
            SYNTHETIC_IDENTITY,
            candidate.provenance,
            receipt_path=receipt_path,
        )


def test_real_assessment_targets_fail_closed_without_reviewed_pins(
    tmp_path: Path,
) -> None:
    candidates = assessment_candidates(tmp_path / "empty-real-pins")
    receipt_path = tmp_path / "receipt.json"

    results = assess_bindings(
        candidates,
        pin_directory=tmp_path / "empty-real-pins",
        receipt_path=receipt_path,
    )
    receipt = json.loads(receipt_path.read_text())

    assert len(results) == 9
    assert all(result.status == "failed" for result in results)
    assert all(
        result.reason.startswith("no reviewed pins for ")
        for result in results
    )
    assert len(receipt["entries"]) == 7
    assert all(entry["status"] == "failed" for entry in receipt["entries"])


def test_equilibrium_binding_producers_follow_input_selected_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.reduced_real_determinism as replay

    monkeypatch.setattr(
        replay,
        "record_dependency_vector",
        lambda *_args, **_kwargs: {
            "vapor_pressure_provider_selection": "builtin-vapor-pressure",
            "sulfur_side": {"S_input_ppm": 12.0},
        },
    )
    sim = SimpleNamespace(
        setpoints={"high_t_melt_activity": " OpenIMCC "},
        melt=SimpleNamespace(temperature_C=2000.0),
        _sulfsat_gate=object(),
    )

    from simulator.reduced_real_determinism import record_binding_producer_ids

    assert record_binding_producer_ids(
        sim,
        artifact="equilibrium_post_record",
    ) == ("builtin-vapor-pressure", "openimcc", "sulfsat")
    assert record_binding_producer_ids(
        SimpleNamespace(
            setpoints={"high_t_melt_activity": "openimcc"},
            melt=SimpleNamespace(temperature_C=1000.0),
            _sulfsat_gate=object(),
        ),
        artifact="equilibrium_post_record",
    ) == ("builtin-vapor-pressure", "sulfsat")
    assert record_binding_producer_ids(
        sim,
        artifact="freeze_gate_curve",
    ) == ()


@pytest.mark.parametrize(
    ("configured_mode", "runtime_mode", "expected_producers"),
    [
        ("openimcc", "constant_gamma", ("builtin-vapor-pressure",)),
        ("constant_gamma", "openimcc", ("builtin-vapor-pressure", "openimcc")),
    ],
)
def test_equilibrium_binding_producers_follow_runtime_activity_mode(
    monkeypatch: pytest.MonkeyPatch,
    configured_mode: str,
    runtime_mode: str,
    expected_producers: tuple[str, ...],
) -> None:
    import simulator.reduced_real_determinism as replay

    monkeypatch.setattr(
        replay,
        "record_dependency_vector",
        lambda *_args, **_kwargs: {
            "vapor_pressure_provider_selection": "builtin-vapor-pressure",
        },
    )
    sim = SimpleNamespace(
        setpoints={"high_t_melt_activity": configured_mode},
        _high_t_melt_activity=runtime_mode,
        melt=SimpleNamespace(temperature_C=1800.0 - 273.15),
    )

    assert replay.record_binding_producer_ids(
        sim,
        artifact="equilibrium_post_record",
    ) == expected_producers
    assert sim.setpoints["high_t_melt_activity"] == configured_mode


def test_equilibrium_guard_does_not_borrow_gate_supplier_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from engines.alphamelts import AlphaMELTSProvider
    from simulator.chemistry.kernel import ChemistryIntent, ProviderRegistry
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
    )
    equilibrium_backend = AlphaMELTSBackend()
    gate_backend = AlphaMELTSBackend()
    admission.publish_live_backend_admission(gate_backend)
    assert getattr(
        equilibrium_backend, "_engine_binding_admission_fingerprint", None
    ) is None
    assert gate_backend._engine_binding_admission_fingerprint is not None
    registry = ProviderRegistry()
    registry.register(
        AlphaMELTSProvider(gate_backend),
        [ChemistryIntent.GATE_LIQUID_FRACTION],
    )
    sim = SimpleNamespace(backend=equilibrium_backend, _chem_registry=registry)

    assert not admission.live_binding_cache_eligibility(
        sim,
        artifact="equilibrium_post_record",
    )


def test_equilibrium_guard_keeps_own_admission_when_gate_supplier_unadmitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from engines.alphamelts import AlphaMELTSProvider
    from simulator.chemistry.kernel import ChemistryIntent, ProviderRegistry
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
    )
    equilibrium_backend = AlphaMELTSBackend()
    gate_backend = AlphaMELTSBackend()
    admission.publish_live_backend_admission(equilibrium_backend)
    registry = ProviderRegistry()
    registry.register(
        AlphaMELTSProvider(gate_backend),
        [ChemistryIntent.GATE_LIQUID_FRACTION],
    )
    sim = SimpleNamespace(backend=equilibrium_backend, _chem_registry=registry)

    assert admission.live_binding_cache_eligibility(
        sim,
        artifact="equilibrium_post_record",
    )


def test_equilibrium_guard_does_not_use_gate_receipt_when_own_receipt_is_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from engines.alphamelts import AlphaMELTSProvider
    from simulator.chemistry.kernel import ChemistryIntent, ProviderRegistry
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
    )
    equilibrium_backend = AlphaMELTSBackend()
    gate_backend = AlphaMELTSBackend()
    identity = admission.binding_identity_for_backend(equilibrium_backend)
    receipt_path = admission.binding_receipt_path()
    receipt = json.loads(receipt_path.read_text())
    base = receipt["entries"][0]["provenance"]
    equilibrium_provenance = {
        **base,
        "runtime_artifacts": {
            "alphamelts_selected_binary": {"sha256": "a" * 64}
        },
    }
    gate_provenance = {
        **base,
        "runtime_artifacts": {
            "alphamelts_selected_binary": {"sha256": "b" * 64}
        },
    }
    monkeypatch.setattr(
        admission,
        "current_backend_provenance",
        lambda _identity, backend: (
            equilibrium_provenance
            if backend is equilibrium_backend
            else gate_provenance
        ),
    )
    receipt["entries"][0]["provenance"] = equilibrium_provenance
    receipt_path.write_text(json.dumps(receipt))
    admission.publish_live_backend_admission(equilibrium_backend)
    assert equilibrium_backend._engine_binding_admission_fingerprint == (
        admission.admission_fingerprint(identity, equilibrium_provenance)
    )
    receipt["entries"][0]["provenance"] = gate_provenance
    receipt_path.write_text(json.dumps(receipt))
    admission.publish_live_backend_admission(gate_backend)
    assert gate_backend._engine_binding_admission_fingerprint == (
        admission.admission_fingerprint(identity, gate_provenance)
    )
    registry = ProviderRegistry()
    registry.register(
        AlphaMELTSProvider(gate_backend),
        [ChemistryIntent.GATE_LIQUID_FRACTION],
    )
    sim = SimpleNamespace(backend=equilibrium_backend, _chem_registry=registry)

    assert not admission.live_binding_cache_eligibility(
        sim,
        artifact="equilibrium_post_record",
    )


def test_missing_selected_contributor_disables_live_cache_and_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.reduced_real_determinism as replay
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
    )
    monkeypatch.setattr(
        replay,
        "record_binding_producer_ids",
        lambda _sim, *, artifact, **_kwargs: (
            ("builtin-vapor-pressure", "openimcc", "sulfsat")
            if artifact == "equilibrium_post_record"
            else ()
        ),
    )
    backend = SimpleNamespace(
        name="synthetic-fake",
        get_engine_version=lambda: "fixture-runtime",
    )
    sim = SimpleNamespace(backend=backend)
    admission.publish_live_backend_admission(backend)

    assert not admission.live_binding_cache_eligibility(
        sim,
        artifact="equilibrium_post_record",
    )
    notice = binding_admission_run_notice(sim)
    assert notice is not None
    assert [
        item["identity"]["engine_id"] for item in notice["notices"]
    ] == ["builtin-vapor-pressure", "openimcc", "sulfsat"]
    assert not admission.live_binding_cache_eligibility(
        sim,
        artifact="equilibrium_post_record",
    )
    assert len(binding_admission_run_notice(sim)["notices"]) == 3

    with pytest.raises(
        EngineBindingAdmissionError,
        match="builtin-vapor-pressure/native",
    ):
        admission.authorize_sim_binding_replay(
            sim,
            artifact="equilibrium_post_record",
        )


def test_live_admission_error_does_not_keep_provider_finalizer_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[bool] = []

    class FakeMAGEMinBackend:
        name = "magemin"

        def get_engine_version(self) -> str:
            return "fixture"

        def close(self) -> None:
            closed.append(True)

    class FakeProvider:
        def __init__(self) -> None:
            self.backend = FakeMAGEMinBackend()
            weakref.finalize(self, self.backend.close)

    def publish_unadmitted_backend() -> weakref.ReferenceType[FakeProvider]:
        provider = FakeProvider()
        authorizer_calls: list[bool] = []

        def reject(identity, _provenance):
            authorizer_calls.append(True)
            provider_from_frame = provider
            assert provider_from_frame is provider
            raise EngineBindingAdmissionError(identity, "receipt missing")

        provider_ref = weakref.ref(provider)
        with monkeypatch.context() as patch:
            patch.setattr(
                admission,
                "current_backend_provenance",
                lambda _identity, _backend: {"runtime_version": "fixture"},
            )
            patch.setattr(admission, "authorize_binding", reject)
            admission.publish_live_backend_admission(provider.backend)
        assert authorizer_calls == [True]
        return provider_ref

    provider_ref = publish_unadmitted_backend()
    gc.collect()

    assert provider_ref() is None
    assert closed == [True]


def test_thermoengine_failed_initialization_does_not_keep_provider_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend import thermoengine as thermoengine_module
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    closed: list[bool] = []

    class FakeBackend:
        def close(self) -> None:
            closed.append(True)

    class FakeProvider:
        def __init__(self) -> None:
            self.backend = FakeBackend()
            weakref.finalize(self, self.backend.close)

    def fail_initialization_with_provider() -> tuple[
        ThermoEngineBackend, weakref.ReferenceType[FakeProvider]
    ]:
        provider = FakeProvider()
        provider_ref = weakref.ref(provider)
        provider_holder = [provider]
        provider = None

        class FailingTransport:
            def __init__(self, **_kwargs) -> None:
                self.provider = provider_holder.pop()

            def initialize(self) -> None:
                provider_from_frame = self.provider
                self.provider = None
                assert provider_from_frame is not None
                raise ImportError("synthetic ThermoEngine init failure")

            def close(self) -> None:
                pass

        with monkeypatch.context() as patch:
            patch.setattr(
                thermoengine_module, "ThermoEngineTransport", FailingTransport
            )
            patch.setattr(
                ThermoEngineBackend,
                "_initialize_vaporock_delegate",
                lambda _self: None,
            )
            backend = ThermoEngineBackend()
            try:
                backend.initialize({})
            except ImportError as error:
                assert str(error) == (
                    "ThermoEngine transport unavailable: ImportError: "
                    "synthetic ThermoEngine init failure"
                )
        return backend, provider_ref

    backend, provider_ref = fail_initialization_with_provider()

    assert backend._thermoengine_import_error == (
        "ImportError",
        "synthetic ThermoEngine init failure",
    )
    assert backend.transport is None
    gc.collect()
    assert provider_ref() is None
    assert closed == [True]


def test_alphamelts_failed_initialization_does_not_keep_provider_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    closed: list[bool] = []

    class FakeBackend(AlphaMELTSBackend):
        def close(self) -> None:
            closed.append(True)
            super().close()

    class FakeProvider:
        def __init__(self) -> None:
            self.backend = FakeBackend()
            weakref.finalize(self, self.backend.close)

    def fail_initialization_with_provider() -> tuple[
        AlphaMELTSBackend, weakref.ReferenceType[FakeProvider]
    ]:
        provider = FakeProvider()
        backend = provider.backend
        provider_ref = weakref.ref(provider)
        provider_holder = [provider]
        provider = None

        def fail_import() -> None:
            provider_from_frame = provider_holder.pop()
            assert provider_from_frame is not None
            raise ImportError("synthetic AlphaMELTS import failure")

        with monkeypatch.context() as patch:
            patch.setattr(backend, "_import_petthermotools", fail_import)
            try:
                backend._initialize_petthermotools(
                    require_petthermotools=True
                )
            except ImportError as error:
                assert type(error) is ImportError
                assert str(error) == (
                    "PetThermoTools Python path unavailable: "
                    "petthermotools and meltsdynamic must both import"
                )
        return backend, provider_ref

    backend, provider_ref = fail_initialization_with_provider()

    assert backend._pet_import_error == (
        "ImportError",
        "PetThermoTools Python path unavailable: "
        "petthermotools and meltsdynamic must both import",
    )
    gc.collect()
    assert provider_ref() is None
    assert closed == [True]
