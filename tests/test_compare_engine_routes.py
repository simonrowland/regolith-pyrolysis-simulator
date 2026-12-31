"""Change production calls before capture, never edit the resulting traces."""
from contextlib import contextmanager
from functools import partial, wraps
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

from scripts import compare_engine_routes as routes, compare_magemin as mg, compare_vaporock as vr
from simulator import engine_cache, reduced_real_determinism
from simulator.chemistry.kernel.planner import ChemistryKernel
from simulator.core import PyrolysisSimulator
from simulator.evaporation import EvaporationFluxRefusal
from simulator.melt_backend import magemin, vaporock
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET


def solves(trace):
    return [e for e in trace["events"]
            if e.get("call") == "native" and "--version" not in e["argv"]]


def returned(trace, name):
    return [event[name] for event in trace["events"] if name in event]


@pytest.mark.parametrize("engine", ["magemin", "vaporock"])
def test_repeat_recording_and_baseline_cache(tmp_path, engine):
    command = [sys.executable, routes.__file__, "--engine", engine]
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    seed = tmp_path / "seed.sqlite"
    with pytest.raises(FileNotFoundError):
        routes.record(after, read_warm_cache=seed, engine=engine)
    subprocess.run([*command, "record", before, "--write-warm-cache", seed], check=True,
                   env=dict(os.environ, PYTHONHASHSEED="0"))
    subprocess.run([*command, "record", after, "--read-warm-cache", seed], check=True,
                   env=dict(os.environ, PYTHONHASHSEED="1"))
    subprocess.run([*command, "compare", before, after], check=True)
    assert before.read_bytes() == after.read_bytes()
    data = json.loads(before.read_text())
    cold, warm = data["battery.cold"], data["battery.warm"]
    assert cold["counters"]["misses"] == cold["counters"]["stores"] == 1
    assert warm["counters"]["hits"] == 1
    assert cold["stored"] == warm["stored"]
    assert returned(warm, "engine_cache_key") == [cold["stored"][0]["key"]]
    assert returned(warm, "lookup_key") == returned(warm, "engine_cache_key")
    assert returned(warm, "sqlite_lookup")[0].lower() == "x'" + cold["stored"][0]["key"]["bytes"] + "'"
    assert not returned(data["battery.bypass"], "engine_cache_key")
    empty = data["battery.empty"]
    assert empty["counters"]["misses"] == 1 and not empty["stored"]
    if engine == "vaporock":
        assert_vaporock(data)
        return
    assert not solves(warm)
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
    for name in ("cold", "bypass", "empty", *mg.OTHER_CAPTURES):
        case = "battery." + name
        capture = mg.capture(case)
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


def assert_vaporock(data):
    for trace in data.values():
        assert trace["worker_ended"]
        for event in trace["events"]:
            if event.get("call") == "eval_gas_abundances":
                assert len(event["args"]["tuple"]) == 2
                assert "P" not in dict(event["kwargs"]["map"])
    assert data["battery.warm"]["native_starts"] == 0
    for name in ("cold", "empty", "bypass"):
        assert data["battery." + name]["native_starts"] == 1
    direct = data["direct.success"]
    assert not returned(direct, "bootstrap")
    assert direct["native_starts"] == direct["system_constructions"] == 1
    assert dict(direct["result"]["diagnostic"]["map"])["vaporock_full_speciation_Pa"]["map"]
    for case in ("direct.unproven", "pool.unproven"):
        unproven, = returned(data[case], "equilibrate")
        assert "K" not in dict(unproven["vaporock_full_speciation_Pa"]["map"])
    mixed = data["pool.mixed"]
    rows = dict(returned(mixed, "rows")[0])
    assert rows["Na(g)"] == routes.exact({"nonfinite": "nan"}) and "Mg(g)" not in rows
    result, = returned(mixed, "equilibrate")
    assert result["status"] == "non_authoritative"
    pressures = dict(result["vaporock_full_speciation_Pa"]["map"])
    assert "Na" not in pressures and "Mg" not in pressures and "Ca" in pressures
    full = data["direct.full"]
    assert data["pool.full"]["result"] == full["result"]
    fixture = vr.vaporock_fixture("mare", 1750, -6)
    shape = fixture["shape"]
    kwargs = shape.pop("kwargs")
    assert returned(full, "shape") == [shape]
    evaluation, = [e for e in full["events"] if e.get("call") == "eval_gas_abundances"]
    assert list(dict(evaluation["kwargs"]["map"])) == kwargs
    composition, = [e for e in full["events"] if e.get("call") == "set_melt_comp"]
    assert composition["args"] == routes.exact((fixture["composition"],))
    for field in ("rows", "axis", "lnK", "activity"):
        assert returned(full, field) == [routes.exact(fixture[field])]
    assert dict(full["result"]["vaporock_full_speciation_Pa"]["map"])["K"] == routes.exact(0.0)
    diagnostics = dict(full["result"]["diagnostics"]["map"])
    assert "K2O" not in dict(diagnostics["oxide_activity"]["map"])
    assert diagnostics["oxide_activity_standard_state"]

    fresh = data["pool.success"]
    for result, raw, point in zip(
        returned(fresh, "equilibrate"), returned(fresh, "rows"),
        vr.VAPOROCK_POINTS, strict=True,
    ):
        assert result["status"] == "non_authoritative"
        assert raw == routes.exact(vr.vaporock_fixture(*point)["rows"])
    assert {r["fO2_log"]["f64"] for r in returned(fresh, "equilibrate")} == {
        routes.exact(v)["f64"] for v in (-8.0, -6.0)
    }
    for case, modes, starts in (
        ("success", ["fresh"] * 6, 6),
        ("reuse", ["fresh_seed"] + ["reused_probed"] * 5, 11),
        ("mismatch", ["fresh_seed"] + ["fresh_latched"] * 5, 7),
    ):
        trace = data["pool." + case]
        assert trace["system_constructions"] == 6
        assert trace["native_starts"] == starts
        replies = [dict(r["map"]) for r in returned(trace, "worker_reply")]
        assert [r["reuse_mode"] for r in replies] == modes
        assert [r["system_construct_count"] for r in replies] == [1, 2, 3, 4, 5, 6]
        assert trace["result"] == fresh["result"]
        assert returned(trace, "equilibrate") == returned(fresh, "equilibrate")
    assert all(r["reuse_latched_fresh"] and r["reuse_mismatch"] for r in replies[1:])
    stale = returned(data["pool.mismatch"], "rows")
    assert stale[0] == stale[1] != stale[2]
    assert [k for k, v in stale[1] if "f64" in v] == [k for k, v in stale[2] if "f64" in v]
    reverse = data["pool.reverse"]
    assert returned(reverse, "equilibrate") == returned(fresh, "equilibrate")[::-1]
    crash = data["pool.crash"]
    failure, recovered = returned(crash, "equilibrate")
    assert recovered == returned(fresh, "equilibrate")[0]
    assert len(returned(crash, "bootstrap")) == 2
    assert returned(crash, "caller_stderr") == [
        routes.exact(b"VapoRock fatal error during native solve\n"
                     b"[engine-pool native output] count=1: b'VapoRock fatal error during native solve\\n'\n")
    ]
    diag = dict(failure["diagnostics"]["map"])
    assert diag["backend_failure_disposition"] == "worker_died"
    assert diag["engine_exception"] == diag["engine_exception_message"] == "<worker died>"
    assert "<worker died>" in failure["warnings"]
    assert "<worker died>" in dict(crash["result"][0]["map"])["warnings"]
    assert "EngineWorkerDied" in returned(crash, "error")
    absent = data["pool.absent"]
    assert returned(absent, "rows") == [None]
    missing, = returned(absent, "equilibrate")
    assert missing["status"] == "not_converged"
    assert dict(missing["diagnostics"]["map"])["empty_speciation_cause"] == (
        vaporock.EmptySpeciationCause.PAYLOAD_ABSENT.value
    )
    hollow = data["pool.nonfinite"]
    assert hollow["native_starts"] == 1
    assert {dict(v["map"])["nonfinite"] for _, v in returned(hollow, "rows")[0]} == {
        "nan", "inf", "-inf",
    }
    refusal, = returned(hollow, "equilibrate")
    assert refusal["status"] == "not_converged"
    assert dict(refusal["diagnostics"]["map"])["empty_speciation_cause"] == (
        vaporock.EmptySpeciationCause.NO_FINITE_VALUES.value
    )
    for name in ("constructor", "exception", "timeout_success", "timeout_twice"):
        trace = data["pool." + name]
        assert trace["native_starts"] == (1 if name == "constructor" else 2)
        first, last = returned(trace, "equilibrate")
        assert first["status"] == "not_converged"
        cause = dict(first["diagnostics"]["map"])
        if name == "constructor":
            assert cause["engine_exception"] == "RuntimeError"
            assert cause["engine_exception_message"] == "native construction failed"
            assert trace["system_constructions"] == 2
            evaluations = [e["system"] for e in trace["events"] if e.get("call") == "eval_gas_abundances"]
            assert evaluations == [2]
        elif name == "exception":
            assert cause["engine_exception"] == "ValueError"
        else:
            assert cause["engine_exception"] == "EngineWorkerTimeout"
            assert cause["backend_failure_disposition"] == "timeout"
            assert len(returned(trace, "bootstrap")) == 2
            assert returned(trace, "worker_gone_on_timeout") == (
                [True, True] if name == "timeout_twice" else [True]
            )
        if name == "timeout_twice":
            assert first == last
        else:
            assert last == returned(fresh, "equilibrate")[0]


def ignore_latch(resource, request, _errlog):
    if resource["system_construct_count"] == len(vr.VAPOROCK_POINTS) - 1:
        resource["reuse_latched_fresh"] = False
    return vaporock._handle_vaporock_request(resource, request, _errlog)


def flip_last_bit(value):
    bits, = struct.unpack(">Q", struct.pack(">d", value))
    return struct.unpack(">d", struct.pack(">Q", bits ^ 1))[0]


def change_vaporock(change, monkeypatch):
    if change == "vr_latch":
        monkeypatch.setattr(vaporock, "_handle_vaporock_request", ignore_latch)
    elif change == "vr_system":
        construct = vaporock._construct_system

        def extra_system(system_cls, *, resource=None):
            construct(system_cls, resource=resource)
            return construct(system_cls, resource=resource)

        monkeypatch.setattr(vaporock, "_construct_system", extra_system)
    elif change == "vr_P":
        evaluate = vaporock._call_system_eval_gas_abundances

        @wraps(evaluate)
        def explicit_pressure(system, **kwargs):
            system.eval_gas_abundances = partial(system.eval_gas_abundances, P=1e-10)
            return evaluate(system, **kwargs)

        monkeypatch.setattr(vaporock, "_call_system_eval_gas_abundances", explicit_pressure)
    elif change in ("vr_row", "vr_zero"):
        flatten = vaporock._flatten_log10_bar

        def changed_rows(raw):
            rows = flatten(raw)
            if change == "vr_row":
                return rows[1:]
            index = rows.index(("Ni(g)", float("-inf")))
            rows[index] = ("Ni(g)", 0.0)
            return rows

        monkeypatch.setattr(vaporock, "_flatten_log10_bar", changed_rows)
    elif change == "vr_pressure":
        convert = vaporock.VapoRockBackend._log10_bar_pressures_to_pa

        @wraps(convert)
        def changed_pressure(*args, **kwargs):
            result = convert(*args, **kwargs)
            result["Na"] = flip_last_bit(result["Na"])
            return result

        monkeypatch.setattr(vaporock.VapoRockBackend, "_log10_bar_pressures_to_pa", changed_pressure)
    elif change == "vr_notice" or change.startswith("vr_crash_"):
        equilibrate = vaporock.VapoRockBackend.equilibrate

        @wraps(equilibrate)
        def changed_result(*args, **kwargs):
            result = equilibrate(*args, **kwargs)
            if change.startswith("vr_crash_") and result.status != "not_converged":
                return result
            if change == "vr_crash_status":
                result.status = "unavailable"
            elif change == "vr_crash_disposition":
                result.diagnostics["backend_failure_disposition"] = "timeout"
            else:
                del result.diagnostics["commissioning_notice"]
            return result

        monkeypatch.setattr(vaporock.VapoRockBackend, "equilibrate", changed_result)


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
    ("vr_row", "_call_vaporock.O"),
    ("vr_pressure", "_call_vaporock.Na.f64"),
    ("vr_zero", "_call_vaporock.Ni.f64"),
    ("vr_system", "system_constructions"),
    ("vr_P", "kwargs.P"),
    ("vr_latch", "worker_reply.reuse_mode"),
    ("vr_notice", "equilibrate.diagnostics.commissioning_notice"),
    ("vr_key", "engine_cache_key.bytes"),
    ("vr_crash_status", "equilibrate.status"),
    ("vr_crash_disposition", "equilibrate.diagnostics"),
    ("vr_crash_notice", "equilibrate.diagnostics.commissioning_notice"),
    ("lock", "slot_held"),
    ("mapping", "equilibrate.phase_masses_kg.keys"),
    ("memo", "_melt_redox_liquidus_gate_record.disposition"),
    ("evidence", "_melt_redox_liquidus_gate_record.origin.producer_evidence"),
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
            "dispatch": "gate.invalid", "memo": "gate.success",
            "evidence": "gate.success"}.get(change, "battery.cold")

    engine = "vaporock" if change.startswith("vr_") else "magemin"
    if change.startswith("vr_crash_"):
        case = "pool.crash"
    elif engine == "vaporock" and change != "vr_key":
        case = "pool.mismatch" if change == "vr_latch" else "direct.success"

    def record(name):
        path = tmp_path / (name + ".json")
        routes.dump(path, {case: routes.record_case(case, tmp_path / (name + ".sqlite"), engine)})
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
    elif change in ("memo", "evidence"):
        read = PyrolysisSimulator._melt_redox_liquidus_gate_record

        def changed_record(self, *, redox_state=None):
            result = read(self, redox_state=redox_state)
            if change == "evidence":
                return {**result, "origin": {**result["origin"], "producer_evidence": "evidence-unavailable"}}
            return {**result, "disposition": "live"}

        monkeypatch.setattr(PyrolysisSimulator, "_melt_redox_liquidus_gate_record", changed_record)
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
    elif change in ("key", "vr_key"):
        key = engine_cache.engine_cache_key

        def changed_key(engine_id, chem_version, request):
            value = key(engine_id, chem_version, request)
            return value[:-1] + bytes([value[-1] ^ 1])

        monkeypatch.setattr(engine_cache, "engine_cache_key", changed_key)
    elif engine == "vaporock":
        change_vaporock(change, monkeypatch)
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
                result.liquid_fraction = flip_last_bit(result.liquid_fraction)
            return result

        monkeypatch.setattr(magemin, "_normalize_magemin_equilibrium_result", changed_result)
    after = record("after")
    assert routes.compare(before, after) == 1
    output = capsys.readouterr().out
    assert case in output and location in output and " != " in output
    if change == "evidence":
        assert "<fingerprint>" in output and "evidence-unavailable" in output
    if change == "start":
        starts = json.loads(before.read_text())[case]["native_starts"]
        assert f"{starts} != {starts + 1}" in output
