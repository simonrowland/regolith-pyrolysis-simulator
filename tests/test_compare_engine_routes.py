"""Change production calls before capture, never edit the resulting traces."""
from contextlib import contextmanager
from functools import wraps
import json
import logging
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
from unittest.mock import patch

import pytest

from scripts import compare_engine_routes as routes
from simulator import engine_cache, reduced_real_determinism
from simulator.chemistry.kernel.planner import ChemistryKernel
from simulator.core import PyrolysisSimulator
from simulator.evaporation import EvaporationFluxRefusal
from simulator.melt_backend import magemin
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET


def solves(trace):
    return [e for e in trace["events"]
            if e.get("call") == "native" and "--version" not in e["argv"]]


def returned(trace, name):
    return [event[name] for event in trace["events"] if name in event]


def test_repeat_recording_and_baseline_cache(tmp_path):
    command = [sys.executable, routes.__file__]
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    seed = tmp_path / "seed.sqlite"
    with pytest.raises(FileNotFoundError):
        routes.record(after, read_warm_cache=seed)
    subprocess.run([*command, "record", before, "--write-warm-cache", seed], check=True,
                   env=dict(os.environ, PYTHONHASHSEED="0"))
    subprocess.run([*command, "record", after, "--read-warm-cache", seed], check=True,
                   env=dict(os.environ, PYTHONHASHSEED="1"))
    subprocess.run([*command, "compare", before, after], check=True)
    assert before.read_bytes() == after.read_bytes()
    data = json.loads(before.read_text())
    cold, warm = data["battery.cold"], data["battery.warm"]
    assert cold["counters"]["misses"] == cold["counters"]["stores"] == 1
    assert warm["counters"]["hits"] == 1 and not solves(warm)
    assert cold["stored"] == warm["stored"]
    assert returned(warm, "engine_cache_key") == [cold["stored"][0]["key"]]
    assert returned(warm, "lookup_key") == returned(warm, "engine_cache_key")
    assert returned(warm, "sqlite_lookup")[0].lower() == "x'" + cold["stored"][0]["key"]["bytes"] + "'"
    assert data["battery.refusal"]["counters"]["stores"] == 1
    assert len(data["battery.refusal"]["stored"]) == 1
    deficit, = returned(data["battery.refusal"], "equilibrate")
    assert dict(deficit["diagnostics"]["map"])["backend_status_reason"] == (
        engine_cache.REFUSAL_MAGEMIN_MODE_VECTOR_MASS_DEFICIT
    )
    assert not data["battery.crash"]["stored"]
    crash, = returned(data["battery.crash"], "equilibrate")
    assert "constructed native diagnostic" in json.dumps(crash)
    denied = data["battery.permission"]
    assert solves(denied)[0]["error"] == "PermissionError"
    failure, = returned(denied, "equilibrate")
    diagnostic = dict(failure["diagnostics"]["map"])
    assert diagnostic["backend_failure_exception"] == "PermissionError"
    assert diagnostic["backend_failure_disposition"] == "environment"
    assert not denied["stored"]
    assert returned(denied, "slot_free_on_failure") == [True]
    for trace in data.values():
        assert trace["slot_free"] and trace["cwd_gone"] and trace["worker_ended"]
        assert all(returned(trace, "slot_free_on_failure"))
        assert all(start["slot_held"] for start in solves(trace))
        # The simulator, not the engine process, owns the slot around both launches.
        assert {event["owner"] for event in trace["events"] if "slot" in event} <= {"caller"}
    assert not returned(data["battery.bypass"], "engine_cache_key")
    empty = data["battery.empty"]
    assert empty["counters"]["misses"] == 1 and not empty["stored"]
    for name in ("cold", "bypass", "empty", *routes.OTHER_CAPTURES):
        case = "battery." + name
        capture = routes.capture(case)
        starts = solves(data[case])
        assert len(starts) == len(capture["starts"]) == 2
        for start, expected in zip(starts, capture["starts"], strict=True):
            assert [Path(start["argv"][0]).name, *start["argv"][1:]] == expected["argv"]
            assert start["files"] == routes.exact({})
            assert start["env"]["LANG"] == "C"
            assert start["env"]["PATH"] == "/usr/bin:/bin"
            assert start["env"]["MPLBACKEND"] == "Agg"
            assert "DISPLAY" not in start["env"]
        result, = returned(data[case], "equilibrate")
        assert result["status"] == "ok"
        assert result["liquid_fraction"] == routes.exact(capture["end"]["liquid_fraction"])
        assert result["warnings"] == capture["end"]["warnings"]

    invalid = data["gate.invalid"]
    assert not solves(invalid)
    refusal = dict(invalid["result"]["map"])
    assert refusal["error"] == "EvaporationFluxRefusal" and refusal["terminal_refusal"]
    dispatch, = returned(invalid, "dispatch")
    assert dispatch["status"] == "refused"
    assert dict(dispatch["diagnostic"]["map"])["reason"] == "invalid_input"
    success = data["gate.success"]
    curve = dict(success["result"]["map"])
    assert curve["source"].startswith("gate_liquid_fraction")
    bounds = [struct.unpack(">d", bytes.fromhex(curve[key]["f64"]))[0]
              for key in ("solidus_T_C", "liquidus_T_C")]
    assert -CELSIUS_TO_KELVIN_OFFSET < bounds[0] < bounds[1] < math.inf
    marker = success["events"].index({"memo_read": True})
    first, second = returned(success, "_melt_redox_liquidus_gate_record")
    assert dict(first["map"])["disposition"] == "live"
    assert dict(second["map"])["disposition"] == "memo-hit"
    assert not any(e.get("call") in ("native", "dispatch") for e in success["events"][marker:])
    for name in ("refusal", "crash"):
        trace = data["gate." + name]
        assert len(returned(trace, "dispatch")) == len(solves(trace)) == 1
        assert returned(trace, "equilibrate")[0]["status"] != "ok"
    assert solves(data["gate.crash"])[0]["exit"] < 0
    for name in ("timeout_success", "timeout_twice"):
        trace = data["gate." + name]
        assert len(returned(trace, "dispatch")) == 2
        assert solves(trace)[0]["error"] == "TimeoutExpired"
        retry = dict(trace["result"]["map"])["environment_retries"]
        assert dict(retry["map"])["reason"]
    assert returned(data["gate.timeout_success"], "dispatch")[-1]["status"] == "ok"
    assert [e["error"] for e in solves(data["gate.timeout_twice"])] == ["TimeoutExpired"] * 2


def extra_start(backend, request, _errlog):
    """Run inside the real worker, duplicating only the corrective launch."""
    run = magemin.subprocess.run
    starts = 0

    @wraps(run)
    def twice(*args, **kwargs):
        nonlocal starts
        starts += 1
        if starts == 2:
            run(*args, **kwargs)
        return run(*args, **kwargs)

    with patch.object(magemin.subprocess, "run", twice):
        return magemin._handle_magemin_subprocess_request(backend, request, _errlog)


def changed_stdin(backend, request, _errlog):
    run = magemin.subprocess.run

    @wraps(run)
    def redirect(*args, **kwargs):
        return run(*args, stdin=subprocess.DEVNULL, **kwargs)

    with patch.object(magemin.subprocess, "run", redirect):
        return magemin._handle_magemin_subprocess_request(backend, request, _errlog)


def extra_slot(backend, request, _errlog):
    with magemin._magemin_subprocess_slot(request["call_timeout_s"]):
        return magemin._handle_magemin_subprocess_request(backend, request, _errlog)


@contextmanager
def no_slot(timeout_s):
    """Run the caller without the host-wide lock, as a runner-only queue would."""
    yield


@pytest.mark.parametrize("change, location", [
    ("lock", "slot_held"),
    ("mapping", "equilibrate.phase_masses_kg.keys"),
    ("memo", "_melt_redox_liquidus_gate_record.disposition"),
    ("tuple", "equilibrate.phases_present"),
    ("dispatch", "temperature_C.f64"),
    ("logging", "logger"),
    ("stdin", "options.stdin"),
    ("slot", "slot"),
    ("terminal", "result.terminal_refusal"),
    ("lookup", "lookup_key.bytes"),
    ("notice", "equilibrate.diagnostics.qfm_reference_notice"),
    ("retry", "gate_curve_provider_timeout_reason"),
    ("key", "engine_cache_key.bytes"),
    ("float", "equilibrate.liquid_fraction.f64"),
    ("start", "native_starts"),
])
def test_detects_production_change(change, location, tmp_path, monkeypatch, capsys):
    case = {"retry": "gate.timeout_twice", "terminal": "gate.invalid",
            "dispatch": "gate.invalid", "memo": "gate.success"}.get(change, "battery.cold")

    def record(name):
        path = tmp_path / (name + ".json")
        routes.dump(path, {case: routes.record_case(case, tmp_path / (name + ".sqlite"))})
        return path

    if change == "logging":
        # Exercise the real warning even on a host with the pinned binary.
        monkeypatch.setitem(engine_cache.ENGINE_CHEMISTRY_VERSION_IDENTITY_AT["magemin"],
                            "identity", "different-build")
    before = record("before")
    if change == "lock":
        monkeypatch.setattr(magemin, "_magemin_subprocess_slot", no_slot)
    elif change in ("start", "stdin", "slot"):
        handler = {"start": extra_start, "stdin": changed_stdin, "slot": extra_slot}[change]
        monkeypatch.setattr(magemin, "_handle_magemin_subprocess_request", handler)
    elif change == "memo":
        read = PyrolysisSimulator._melt_redox_liquidus_gate_record

        def changed_disposition(self, *, redox_state=None):
            result = read(self, redox_state=redox_state)
            return {**result, "disposition": "live"}

        monkeypatch.setattr(PyrolysisSimulator, "_melt_redox_liquidus_gate_record", changed_disposition)
    elif change == "dispatch":
        dispatch = ChemistryKernel._dispatch_through_provider

        @wraps(dispatch)
        def changed_temperature(*args, **kwargs):
            kwargs["temperature_C"] += 1
            return dispatch(*args, **kwargs)

        monkeypatch.setattr(ChemistryKernel, "_dispatch_through_provider", changed_temperature)
    elif change == "logging":
        warning = logging.Logger.warning

        @wraps(warning)
        def drop_warning(self, msg, *args, **kwargs):
            if self.name != engine_cache.__name__:
                return warning(self, msg, *args, **kwargs)

        monkeypatch.setattr(logging.Logger, "warning", drop_warning)
    elif change == "terminal":
        monkeypatch.setattr(EvaporationFluxRefusal, "terminal_refusal", False)
    elif change == "lookup":
        absent = engine_cache._definitely_absent

        def changed_lookup(connection, key):
            return absent(connection, key[:-1] + bytes([key[-1] ^ 1]))

        monkeypatch.setattr(engine_cache, "_definitely_absent", changed_lookup)
    elif change == "key":
        key = engine_cache.engine_cache_key

        def changed_key(engine_id, chem_version, request):
            value = key(engine_id, chem_version, request)
            return value[:-1] + bytes([value[-1] ^ 1])

        monkeypatch.setattr(engine_cache, "engine_cache_key", changed_key)
    elif change == "retry":
        cause = reduced_real_determinism.gate_curve_provider_timeout_reason

        def changed_reason(diagnostic):
            return "different_timeout" if cause(diagnostic) else None

        monkeypatch.setattr(reduced_real_determinism, "gate_curve_provider_timeout_reason",
                            changed_reason)
    else:
        normalize = magemin._normalize_magemin_equilibrium_result

        def changed_result(result):
            result = normalize(result)
            if change == "notice":
                del result.diagnostics["qfm_reference_notice"]
            elif change == "mapping":
                result.phase_masses_kg = dict(reversed(result.phase_masses_kg.items()))
            elif change == "tuple":
                result.phases_present = tuple(result.phases_present)
            else:
                bits, = struct.unpack(">Q", struct.pack(">d", result.liquid_fraction))
                result.liquid_fraction, = struct.unpack(">d", struct.pack(">Q", bits ^ 1))
            return result

        monkeypatch.setattr(magemin, "_normalize_magemin_equilibrium_result", changed_result)
    after = record("after")
    assert routes.compare(before, after) == 1
    output = capsys.readouterr().out
    assert case in output and location in output and " != " in output
    if change == "start":
        starts = json.loads(before.read_text())[case]["native_starts"]
        assert f"{starts} != {starts + 1}" in output
