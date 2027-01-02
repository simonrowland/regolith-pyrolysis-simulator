"""Change production calls before capture, never edit the resulting traces."""
from contextlib import contextmanager
from dataclasses import replace
from functools import partial, wraps
import json
import logging
import math
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
from unittest.mock import patch

import pytest

from scripts import compare_engine_routes as routes, compare_magemin as mg, compare_vaporock as vr
from scripts import compare_alphamelts as alpha, compare_thermoengine as thermo
from engines.alphamelts import thermoengine as te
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


@pytest.mark.parametrize("engine", ["magemin", "vaporock", "thermoengine", "alphamelts"])
def test_repeat_recording_and_baseline_cache(tmp_path, engine):
    command = [sys.executable, routes.__file__, "--engine", engine]
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    seed = tmp_path / "seed.sqlite"
    with pytest.raises(FileNotFoundError):
        routes.record(after, read_warm_cache=seed, engine=engine)
    first, second = tmp_path / "a", tmp_path / "longer-temporary-directory"
    first.mkdir()
    second.mkdir()
    subprocess.run([*command, "record", before, "--write-warm-cache", seed], check=True,
                   env=dict(os.environ, PYTHONHASHSEED="0", TMPDIR=str(first)))
    subprocess.run([*command, "record", after, "--read-warm-cache", seed], check=True,
                   env=dict(os.environ, PYTHONHASHSEED="1", TMPDIR=str(second)))
    subprocess.run([*command, "compare", before, after], check=True)
    assert before.read_bytes() == after.read_bytes()
    data = json.loads(before.read_text())
    cold, warm = data["battery.cold"], data["battery.warm"]
    assert cold["counters"]["misses"] == cold["counters"]["stores"] == 1
    assert warm["counters"]["hits"] == 1
    seeded = data["battery.refusal"] if engine in ("thermoengine", "alphamelts") else cold
    assert seeded["stored"] == warm["stored"]
    assert returned(warm, "engine_cache_key") == [cold["stored"][0]["key"]]
    assert returned(warm, "lookup_key") == returned(warm, "engine_cache_key")
    assert returned(warm, "sqlite_lookup")[0].lower() == "x'" + cold["stored"][0]["key"]["bytes"] + "'"
    assert not returned(data["battery.bypass"], "engine_cache_key")
    empty = data["battery.empty"]
    assert empty["counters"]["misses"] == 1 and not empty["stored"]
    if engine == "alphamelts":
        assert_alphamelts(data)
        return
    if engine == "thermoengine":
        assert_thermoengine(data)
        return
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


def test_child_sampling_waits_for_case_children(monkeypatch):
    samples = iter(({b"existing", b"closing"}, {b"existing"}))
    monkeypatch.setattr(routes, "child_pids", lambda: next(samples))
    assert routes.children_ended({b"existing"})


def assert_alphamelts(data):
    assert all(trace["worker_ended"] for trace in data.values())
    refusal, hit = data["battery.refusal"], data["battery.refusal_warm"]
    assert refusal["counters"]["stores"] == hit["counters"]["hits"] == 1
    assert hit["result"] == refusal["result"]
    assert hit["result"]["status"] == "refusal"
    assert returned(hit, "lookup_key") == returned(refusal, "engine_cache_key")
    for case in ("battery.refusal", "battery.refusal_warm", "battery.warm"):
        assert data[case]["native_starts"] == 0
    for case in ("battery.cold", "battery.empty", "battery.bypass", "provider.success",
                 "volatility.success", "backend.base", "backend.buffer", "backend.mare", "backend.hot"):
        trace = data[case]
        launch, = solves(trace)
        row = alpha.fixture(case)
        assert launch["files"]["input.melts"] == row["melts"]
        assert {e["table"]: e["text"] for e in trace["events"] if "table" in e} == row["tables"]
        assert [v for v in returned(trace, "input") if v] == ["1\ninput.melts\n4\n1\n1\nx\n"]
        assert returned(trace, "equilibrate")[0]["status"] == "ok"
    for outcome in ("success", "exit"):
        trace = data["qualification." + outcome]
        cell, = returned(trace, "cell_reply")
        assert dict(cell["map"])["status"] == trace["result"]["status"]
        assert trace["native_starts"] == 1
    assert data["backend.solid"]["result"][0]["liquid_fraction"] == routes.exact(0.)
    assert data["backend.nonconverged"]["result"][0]["status"] == "out_of_domain"
    cooling = data["provider.incomplete"]
    path, = returned(cooling, "gate_cooling_path")
    assert path["status"] == "not_converged"
    diagnostics = dict(path["diagnostics"]["map"])
    assert diagnostics["reason"] == "incomplete_cooling_path"
    assert diagnostics["completed_rows"] == 1
    assert path["warnings"]["tuple"][-1] == "cooling path non-finite H"
    assert returned(cooling, "menu") == ["", "1\ninput.melts\n", "4\n1\n1\n", "4\n0\n2\n"]
    assert returned(cooling, "table") == ["System_main_tbl.txt", "Phase_main_tbl.txt"] * 2
    assert "1\ninput.melts\n4\n2\n1\nx\n" in returned(data["backend.liquidus"], "input")
    assert not data["backend.absent"]["native_starts"]
    assert returned(data["backend.absent"], "raised") == ["initialize"]
    for case, starts in (("battery.segv", 1), ("battery.kill", 2)):
        trace = data[case]
        assert trace["native_starts"] == starts
        keys = returned(trace, "engine_cache_key")
        assert len(keys) == 2 and keys[0] == keys[1]
    assert data["battery.segv"]["counters"]["hits"] == 1
    assert not data["battery.kill"]["stored"]
    for name, reason in (("missing_table", alpha.am.ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING),
                         ("number", alpha.am.ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING),
                         ("exit", alpha.am.ALPHAMELTS_REASON_NONZERO_EXIT),
                         ("missing_binary", alpha.am.ALPHAMELTS_REASON_MISSING_BINARY)):
        assert dict(data["backend." + name]["result"]["map"])["reason"] == reason
    for name in ("abort", "segv"):
        trace = data["backend." + name]
        assert returned(trace, "equilibrate")[0]["retained"] == routes.exact(
            solves(trace)[0]["files"]["input.melts"].encode())
    for name in ("success", "timeout"):
        trace = data["backend.after_timeout_" + name]
        assert trace["native_starts"] == 2
        first, second = trace["result"]
        detail = dict(dict(first["diagnostics"]["map"])["subprocess_failure"]["map"])
        assert detail["launcher_reaped"] and detail["process_group_killed"]
        assert len(returned(trace, "wait")) == (4 if name == "timeout" else 2)
        assert returned(trace, "stderr")[0] == "stalled\n"
        assert [k for e in trace["events"] for k in e if k.endswith("_signal")][:6] == [
            "group_signal", "launcher_signal"] * 3
        assert (second == first) if name == "timeout" else second["status"] == "ok"
    for name in ("base", "buffer", "mare", "hot", "solid", "exception", "timeout"):
        trace = data["pet." + name]
        count = 2 if name == "base" else 1
        assert returned(trace, "child") == ["equilibrate_MELTS"] * count
        assert trace["native_starts"] == count
    assert data["pet.base"]["result"][0]["status"] == "ok"
    for case in ("pet.clamp", "backend.clamp"):
        assert dict(data[case]["result"][0]["diagnostics"]["map"])["fO2_clamped"]
    for name in ("base", "provider", "exception", "liquidus", "fallback_liquidus", "decompression"):
        trace = data["pet." + name]
        assert returned(trace, "sent") == returned(trace, "native_reply") != []
    assert returned(data["pet.provider"], "imported") == ["petthermotools", "PetThermoTools"] * 2
    assert returned(data["pet.provider"], "dispatch")
    for case, owner in (("pet.base", "meltsdynamic"), ("pet.provider", "package")):
        assert returned(data[case], "preload") == [owner]
        assert "petthermotools " + alpha.PET_VERSION in returned(data[case], "get_engine_version")
        assert not returned(data[case], "metadata_lookup")
        assert returned(data[case], "owner") == [owner] * data[case]["native_starts"]
    shutdown = data["pet.shutdown"]
    assert returned(shutdown, "sent") == returned(shutdown, "native_reply") != []
    assert returned(shutdown, "lifecycle") == ["close"]
    assert returned(shutdown, "child_exit") == [-signal.SIGKILL]
    assert shutdown["result"] == data["pet.base"]["result"][:1]
    assert returned(data["pet.liquidus"], "child") == ["findLiq_MELTS"]
    assert returned(data["pet.fallback_liquidus"], "child") == ["findLiq"]
    assert returned(data["pet.decompression"], "child") == ["isothermal_decompression"]
    for case in ("pet.fallback_liquidus", "pet.decompression"):
        assert returned(data[case], "imported") == ["petthermotools", "meltsdynamic"] * 2
    assert returned(data["pet.missing"], "imported") == ["petthermotools", "meltsdynamic"]
    assert returned(data["pet.missing"], "in_child") == [True, True]
    assert returned(data["pet.missing"], "chained") == ["StartupError"]
    refusal = dict(data["pet.decompression"]["result"]["map"])
    assert refusal["error"] == "_PetThermoToolsExternalCallFailure"
    assert refusal["external"] == "Warning"
    assert refusal["detail"] == alpha.DECOMPRESSION_WARNING
    assert refusal["available"] is False
    assert returned(data["pet.timeout"], "lifecycle") == ["close"]
    assert returned(data["pet.timeout"], "child_exit") == [-signal.SIGKILL]
    assert returned(shutdown, "reaped") == returned(data["pet.timeout"], "reaped") == [True]
    assert returned(data["pet.timeout"], "ready") == [False]
    assert dict(data["pet.exception"]["result"]["map"])["external"] == "TypeError"
    assert dict(data["pet.missing"]["result"]["map"])["error"] == "ImportError"


def change_alphamelts(change, monkeypatch):
    am = alpha.am
    backend = am.AlphaMELTSBackend
    if change == "am_activity":
        read = backend._extract_subprocess_activity_mapping

        def changed(self, output):
            # The dry native run prints the single digit twice. Change the
            # last report only, keeping the raw capture fixed.
            prefix, match, tail = output.rpartition("Activity of H2O = 0")
            assert match
            return read(self, prefix + match[:-1] + "1" + tail)

        monkeypatch.setattr(backend, "_extract_subprocess_activity_mapping", changed)
    elif change == "am_column":
        read = backend._parse_system_main_output

        def dropped(self, output):
            lines = output.splitlines()
            i = next(i for i, line in enumerate(lines) if "Temperature" in line.split())
            column = lines[i].split().index("H")
            for j in (i, i + 1):
                values = lines[j].split()
                del values[column]
                lines[j] = " ".join(values)
            return read(self, "\n".join(lines))

        monkeypatch.setattr(backend, "_parse_system_main_output", dropped)
    elif change == "am_sign":
        offset = alpha.native._format_melts_file_fO2_offset

        def opposite(fO2_offset):
            return offset(-fO2_offset)

        monkeypatch.setattr(alpha.native, "_format_melts_file_fO2_offset", opposite)
    elif change == "am_temperature":
        def unrounded(temperature_C):
            return temperature_C

        monkeypatch.setattr(am, "serialize_melts_file_temperature_C", unrounded)
        monkeypatch.setattr(alpha.native, "serialize_melts_file_temperature_C", unrounded)
    elif change == "am_extra":
        run = am._run_alphamelts_subprocess

        @wraps(run)
        def twice(*args, **kwargs):
            if kwargs.get("cwd"):
                run(*args, **kwargs)
            return run(*args, **kwargs)

        monkeypatch.setattr(am, "_run_alphamelts_subprocess", twice)
    elif change == "am_reason":
        failure = backend._subprocess_operational_failure_result

        @wraps(failure)
        def different(*args, **kwargs):
            if kwargs["reason_code"] == am.ALPHAMELTS_REASON_TIMEOUT:
                kwargs["reason_code"] = am.ALPHAMELTS_REASON_EXIT_SIGNAL
            return failure(*args, **kwargs)

        monkeypatch.setattr(backend, "_subprocess_operational_failure_result", different)
    elif change == "am_notice":
        parse = backend._parse_single_point_stdout

        @wraps(parse)
        def omitted(*args, **kwargs):
            result = parse(*args, **kwargs)
            warning = next(w for w in result.warnings if "stable assemblage banner absent" in w)
            result.warnings.remove(warning)
            return result

        monkeypatch.setattr(backend, "_parse_single_point_stdout", omitted)


def assert_thermoengine(data):
    assert all(trace["worker_ended"] for trace in data.values())
    assert not data["battery.warm"]["native_starts"]
    refusal, hit = data["battery.refusal"], data["battery.refusal_warm"]
    assert refusal["counters"]["stores"] == refusal["counters"]["misses"] == 1
    assert refusal["native_starts"] == 3
    assert hit["counters"]["hits"] == 1 and hit["native_starts"] == 0
    assert hit["result"] == refusal["result"]
    assert hit["result"]["engine_status"] == "ThermoEngineOutOfDomainError"
    assert hit["result"]["refusal_reason"] == engine_cache.REFUSAL_FO2_NONMONOTONIC_BUFFERED
    key, = returned(refusal, "engine_cache_key")
    assert returned(hit, "lookup_key") == [key]
    assert returned(hit, "sqlite_lookup")[0].lower() == "x'" + key["bytes"] + "'"
    for outcome in ("success", "refusal"):
        trace = data["qualification." + outcome]
        raw = dict(returned(trace, "worker_reply")[-1]["map"])
        received, = returned(trace, "cell_reply")
        cell = dict(received["map"])
        assert raw["refusal_reason"] == cell["refusal_reason"]
        published = trace["result"]
        assert raw["arm"] == published["arm"] == routes.battery.ARM_QUALIFICATION
        assert dict(published["notices"][0]["map"])["kind"] == "melts_domain_gate"
        assert raw["engine_status"] == cell["engine_status"] == published["engine_status"]
        if outcome == "success":
            assert raw["status"] == published["status"] == "ok"
            assert raw["liquid_fraction"] == published["liquid_fraction"]
            assert raw["refusal_reason"] is published["refusal_reason"] is None
        else:
            assert raw["status"] == published["status"] == "refusal"
            assert raw["engine_status"] == "ThermoEngineOutOfDomainError"
            assert raw["refusal_reason"] == engine_cache.REFUSAL_FO2_NONMONOTONIC_BUFFERED
            assert published["refusal_reason"] == routes.battery.REFUSAL_GATE_REFUSED_IN_ADAPTER
            assert published["engine_reason"] == raw["engine_reason"]
    smoke = thermo.fixture("smoke")
    expected = [v for k, v in smoke["calls"] if k == "equilibrate_tp"]
    assert sum(e.get("call") == "equilibrate_tp" and e["smoke"]
               for e in data["battery.warm"]["events"]) == len(expected)
    for case in ("battery.cold", "battery.empty", "battery.bypass", "provider.target"):
        trace = data[case]
        payload, = returned(trace, "worker_reply")
        target = thermo.fixture("target")
        assert trace["native_starts"] == payload["fO2_solve_count"] == sum(
            name == "equilibrate_tp" for name, _ in target["calls"])
        raw = dict(target["calls"])["get_dictionary_of_affinities"]
        assert returned(trace, "get_dictionary_of_affinities")[-1] == routes.exact(raw)
        sentinel = next(k for k, (v, _) in raw.items() if v == 999999.0)
        phase = dict(dict(payload["phase_affinities"]["map"])[sentinel]["map"])
        assert phase["state"] == "zero_affinity_sentinel"
        assert phase["affinity_J"] == routes.exact(0.0)
        assert payload["activity_coefficients"]["map"]
        assert returned(trace, "equilibrate")[0]["status"] == "ok"
        assert returned(trace, "loaded")
    crash = data["backend.crash"]
    assert returned(crash, "exit") == returned(crash, "reaped") == [17]
    assert "EngineWorkerDied" in returned(crash, "error")
    assert not dict(crash["result"][0]["map"])["available"]
    missing = data["backend.missing"]
    assert returned(missing, "missing") and not returned(missing, "bootstrap")
    assert dict(missing["result"]["map"])["error"] == "ImportError"
    absent = data["backend.missing_artifact"]
    assert returned(absent, "missing_artifact") and not returned(absent, "loaded")
    assert "ThermoEngine dylibs missing" in dict(absent["result"]["map"])["message"]
    for trace in (missing, absent):
        (_, frame), = trace["runner_frames"]
        failure = dict(dict(frame["map"])["startup_failure"]["map"])
        assert failure["type"] == "ImportError"
        assert returned(trace, "category") == ["unavailable"]
    reuse = data["backend.reuse"]
    assert len(returned(reuse, "health_check")) == 2
    assert len(returned(reuse, "probe")) == len(returned(reuse, "_equilibrate_in_process")) == 1
    assert returned(reuse, "start")[0]
    conversions = [e for e in reuse["events"] if e.get("call") == "wt_to_mol_oxide"]
    array = dict(conversions[0]["args"]["tuple"][0]["map"])
    assert array["type"] == "ndarray" and array["dtype"] == "float64"
    assert array["shape"]["tuple"] == [len(smoke["order"])]
    reads = returned(reuse, "read")
    assert reads and all(read["retained"] for read in reads)
    assert len(set(returned(reuse, "operation"))) == len(thermo.POINTS)
    assert all(e["operation"] for e in reuse["events"] if e.get("call") == "decrementInstanceCountOfPhase")
    assert len(returned(reuse, "bootstrap")) == 1
    assert len(reuse["result"]) == len(thermo.POINTS)
    assert data["backend.reverse"]["result"] == reuse["result"][::-1]
    pure = data["compilation.pure"]
    assert not pure["native_starts"]
    assert pure["result"]["formula"] == thermo.fixture("forsterite")["formula"]
    series = data["backend.solid"]
    for name, result in zip(thermo.points("backend.solid"), series["result"], strict=True):
        expected = thermo.fixture(name)
        if "raised" in expected:
            assert dict(result["map"])["error"] == expected["raised"][0]
        else:
            assert result["status"] == "ok"
    assert routes.exact({"nonfinite": "nan"}) in returned(series, "get_property_of_phase")
    solids = [row for row in returned(series, "worker_reply")
              if row["solver_converged"] and "Liquid" not in row["phases_present"]["tuple"]]
    assert len(solids) == 4
    for solid in solids:
        assert solid["phases_present"]["tuple"]
        assert not solid["activity_coefficients"]["map"]
        assert solid["liquid_fraction"] == routes.exact(0.0)
    first, second, third = data["backend.nonconverged"]["result"]
    assert first == second and dict(first["map"])["error"] == "ThermoEngineFO2OmittedError"
    assert third == reuse["result"][0]
    for case, error in (("exception", "ThermoEngineNotConvergedError"),
                        ("after_timeout_success", "ThermoEngineTimeoutError"),
                        ("after_timeout_timeout", "ThermoEngineTimeoutError")):
        trace = data["backend." + case]
        first, second = trace["result"]
        assert dict(first["map"]) == {"error": error, "available": True}
        twice = case == "after_timeout_timeout"
        assert second == (first if twice else reuse["result"][0])
        if case.startswith("after_timeout"):
            count = 2 if twice else 1
            assert len(returned(trace, "stalled")) == count
            assert returned(trace, "worker_gone_on_timeout") == [True] * count
            assert len(returned(trace, "bootstrap")) == len(returned(trace, "start")) == 2
            assert [e["typed_cause"] for e in trace["events"] if e.get("raised") == "equilibrate"] == [
                te.ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT.value] * count


def assert_vaporock(data):
    for trace in data.values():
        assert trace["worker_ended"]
        assert not returned(trace, "wire_difference")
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
    (_, frame), = full["runner_frames"]
    received = dict(dict(frame["map"])["reply"]["map"])
    for name in ("rows", "axis", "activity", "lnK"):
        assert received[name] == routes.exact(fixture[name])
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


def mutate_child(change):
    from functools import partial
    from openvapour.runner import process

    serve = process.serve

    def modified(bootstrap, **options):
        def start():
            ready, session = bootstrap()
            construct = session.construct

            def changed_system():
                if change == "vr_system":
                    construct()
                system = construct()
                if change == "vr_P":
                    system.eval_gas_abundances = partial(system.eval_gas_abundances, P=1e-10)
                return system

            session.construct = changed_system

            def call(request):
                if change == "vr_latch" and session.count == 5:
                    session.mismatch = None
                return session(request)

            return ready, call
        serve(start, **options)

    process.serve = modified


def flip_last_bit(value):
    bits, = struct.unpack(">Q", struct.pack(">d", value))
    return struct.unpack(">d", struct.pack(">Q", bits ^ 1))[0]


def changed_worker(transport, change):
    from functools import wraps
    from scripts import compare_thermoengine as thermo
    if change == "te_target":
        solve = transport._solve_imposed_fO2
        # Pin to the first captured echo so the same trial stream is consumed.
        fixed, = next(value for name, value in thermo.fixture("target")["calls"] if name == "redox_state")

        @wraps(solve)
        def ignore_target(**kwargs):
            kwargs["target_fO2_log"] = fixed
            return solve(**kwargs)

        transport._solve_imposed_fO2 = ignore_target
        return

    duplicate = change == "te_extra"
    if duplicate:
        fixture = thermo.fixture

        def extra_reply(point):
            data = fixture(point)
            calls = data["calls"]
            i = next(i for i, (name, _) in enumerate(calls) if name == "equilibrate_tp")
            calls.insert(i, calls[i])
            return data

        thermo.fixture = extra_reply

    construct = transport._new_melts_model

    def changed_model():
        model = construct()
        if change == "te_extra":
            trial = model.equilibrate_tp

            @wraps(trial)
            def twice(*args, **kwargs):
                nonlocal duplicate
                if duplicate:
                    duplicate = False
                    trial(*args, **kwargs)
                return trial(*args, **kwargs)

            model.equilibrate_tp = twice
            return model
        read = model.get_dictionary_of_affinities

        def affinities(root, sort=True):
            rows = read(root, sort=sort)
            return {name: (0.0 if value == 999999.0 else value, formula)
                    for name, (value, formula) in rows.items()}

        model.get_dictionary_of_affinities = affinities
        return model

    transport._new_melts_model = changed_model


def change_thermoengine(change, monkeypatch):
    if change in ("te_sentinel", "te_extra", "te_target"):
        import inspect

        launch = thermo.launch
        source = inspect.getsource(changed_worker) + f"""
from openvapour.runner import process
serve = process.serve
def modified(bootstrap, **options):
    cls = bootstrap.__globals__['ThermoEngineSession']
    initialize = cls._initialize_native
    def changed(self):
        initialize(self)
        changed_worker(self, {change!r})
    cls._initialize_native = changed
    serve(bootstrap, **options)
process.serve = modified
"""

        def mutated(runner, argv, options, case, log):
            if argv[-2] == "0":
                code = argv.index("-c") + 1
                argv[code] = argv[code].replace("runpy.run_module", f"exec({source!r}); runpy.run_module")
            return launch(runner, argv, options, case, log)

        monkeypatch.setattr(thermo, "launch", mutated)
        if change == "te_target":
            fixed, = next(value for name, value in thermo.fixture("target")["calls"] if name == "redox_state")
            prepare = te._prepare

            def changed_seed(request, masses, oxides):
                if request.get("fO2_log") == thermo.fixture("target")["oxygen"]:
                    request = dict(request, fO2_log=fixed)
                return prepare(request, masses, oxides)

            monkeypatch.setattr(te, "_prepare", changed_seed)
        return
    equilibrate = te.ThermoEngineTransport.equilibrate

    @wraps(equilibrate)
    def changed(*args, **kwargs):
        payload = equilibrate(*args, **kwargs)
        if change == "te_mu":
            components = next(iter(payload.chem_potentials.values()))["components"]
            key = next(iter(components))
            components[key] = flip_last_bit(components[key])
        elif change == "te_phase":
            assert payload.phases_present
            return replace(payload, phases_present=payload.phases_present[1:])
        elif change == "te_notice":
            notices = list(payload.warnings)
            notices.remove(next(w for w in notices if w.startswith("SR15:")))
            return replace(payload, warnings=tuple(notices))
        return payload

    monkeypatch.setattr(te.ThermoEngineTransport, "equilibrate", changed)


def change_vaporock(change, monkeypatch):
    if change in ("vr_latch", "vr_system", "vr_P"):
        import inspect

        launch = vr.launch
        source = inspect.getsource(mutate_child) + f"\nmutate_child({change!r})"

        def mutated(runner, argv, *args):
            code = argv.index("-c") + 1
            argv[code] = argv[code].replace("runpy.run_module", f"exec({source!r}); runpy.run_module")
            return launch(runner, argv, *args)

        monkeypatch.setattr(vr, "launch", mutated)
    elif change in ("vr_axis", "vr_probe"):
        from openvapour.runner import process
        decode = process.decode_line

        def drop_observation(*args):
            frame = decode(*args)
            if change == "vr_probe":
                frame.get("reply", {}).pop("fresh", None)
            elif "reply" in frame:
                reply = frame["reply"]
                index = reply["axis"].index("CoO")
                reply["axis"].pop(index)
                reply["activity"].pop(index)
            return frame

        monkeypatch.setattr(process, "decode_line", drop_observation)
    elif change in ("vr_row", "vr_zero"):
        project = vaporock._vaporock_worker_payload

        def changed_rows(reply, **kwargs):
            rows = reply["rows"]
            if change == "vr_row":
                rows.pop(0)
            else:
                index = rows.index(["Ni(g)", {"nonfinite": "-inf"}])
                rows[index][1] = 0.0
            return project(reply, **kwargs)

        monkeypatch.setattr(vaporock, "_vaporock_worker_payload", changed_rows)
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
    ("am_activity", "equilibrate.activity_coefficients.H2O"),
    ("am_column", "equilibrate.diagnostics.system_enthalpy"),
    ("am_sign", "files.input.melts"),
    ("am_temperature", "env.ALPHAMELTS_"),
    ("am_extra", "native_starts"),
    ("am_reason", "equilibrate.diagnostics.backend_status_reason"),
    ("am_notice", "equilibrate.warnings"),
    ("am_key", "engine_cache_key.bytes"),
    ("te_mu", "equilibrate.chem_potentials"),
    ("te_phase", "counters.stores"),
    ("te_sentinel", "worker_reply.phase_affinities"),
    ("te_extra", "native_starts"),
    ("te_target", "args.tuple[0].Fe"),
    ("te_notice", "equilibrate.warnings"),
    ("te_key", "engine_cache_key.bytes"),
    ("vr_axis", "wire_difference"),
    ("vr_probe", "wire_difference"),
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
    if change.startswith("am_"):
        engine = "alphamelts"
        case = {"am_key": "battery.cold", "am_reason": "backend.after_timeout_success",
                "am_notice": "backend.banner", "am_sign": "backend.buffer"}.get(change, "backend.base")
    elif change.startswith("te_"):
        engine = "thermoengine"
    elif change == "vr_probe":
        case = "pool.reuse"
    elif change == "vr_axis":
        case = "direct.full"
    elif change.startswith("vr_crash_"):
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
    elif change in ("key", "vr_key", "te_key", "am_key"):
        key = engine_cache.engine_cache_key

        def changed_key(engine_id, chem_version, request):
            value = key(engine_id, chem_version, request)
            return value[:-1] + bytes([value[-1] ^ 1])

        monkeypatch.setattr(engine_cache, "engine_cache_key", changed_key)
    elif engine == "alphamelts":
        change_alphamelts(change, monkeypatch)
    elif engine == "thermoengine":
        change_thermoengine(change, monkeypatch)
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
    if change in ("vr_axis", "vr_probe"):
        base = json.loads(before.read_text())
        assert base[case]["result"] == json.loads(after.read_text())[case]["result"]
        del base[case]["runner_frames"]
        routes.dump(before, base)
        assert routes.compare(before, after) == 1
        assert "wire_difference" in capsys.readouterr().out
    if change == "evidence":
        assert "<fingerprint>" in output and "evidence-unavailable" in output
    if change == "am_reason":
        first, second = json.loads(after.read_text())[case]["result"]
        assert dict(first["diagnostics"]["map"])["backend_failure_category"] == "engine_crash"
        assert second["status"] == "ok"
    if change == "am_activity":
        trace = json.loads(after.read_text())[case]
        result = returned(trace, "equilibrate")[0]
        labels = dict(result["diagnostics"]["map"])["diagnostic_activity_label_map"]
        assert "H2O" in dict(labels["map"])
    if change in ("te_extra", "te_target"):
        original, mutated = (json.loads(path.read_text())[case] for path in (before, after))
        assert len(returned(mutated, "request")) == 1
        assert returned(original, "request") == returned(mutated, "request")

        def trials(trace):
            return [e for e in trace["events"] if e.get("call") == "equilibrate_tp" and not e["smoke"]]

        baseline = trials(original)
        assert trials(mutated) == (baseline[:1] + baseline if change == "te_extra" else baseline)
    if change == "start":
        starts = json.loads(before.read_text())[case]["native_starts"]
        assert f"{starts} != {starts + 1}" in output
