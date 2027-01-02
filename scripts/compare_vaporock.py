"""VapoRock replay for compare_engine_routes."""
from contextlib import ExitStack
from functools import wraps
from itertools import count
import json
import math
from pathlib import Path
import os
import threading
from types import SimpleNamespace
from unittest.mock import patch

from scripts.compare_trace import emit, exact, observe_warnings

ROOT = Path(__file__).resolve().parents[1]

# The first probe must distinguish values with identical finite species.
VAPOROCK_POINTS = (
    ("basalt", 1750, -8), ("basalt", 1900, -8), ("mare", 1900, -8),
    ("mare", 1750, -8), ("basalt", 1750, -6), ("mare", 1750, -6),
)
CASES = (
    ("battery", ("bypass", "empty")),
    ("direct", ("success", "unproven", "full")),
    ("pool", ("success", "reuse", "reverse", "mismatch", "full", "unproven", "mixed",
              "absent", "nonfinite", "constructor", "exception", "crash",
              "timeout_success", "timeout_twice")),
)


def vaporock_fixture(name, temperature, oxygen=-8):
    suffix = "" if oxygen == -8 else f"_fo2{oxygen:g}"
    path = ROOT / "tests/fixtures/vaporock" / f"{name}_{temperature:g}{suffix}.json"
    return json.loads(path.read_text())


def record_vaporock_reply(log, system, reply):
    if reply is None:
        emit(log, rows=None)
        return
    table, arrays = (reply[0], reply[1:]) if isinstance(reply, tuple) else (reply, ())
    rows = [[k, v if math.isfinite(v) else {"nonfinite": str(v)}]
            for k, v in table.iloc[:, 0].items()]
    shape = dict(type=type(table).__name__, index_name=table.index.name,
                 index_type=type(table.index).__name__, columns_name=table.columns.name,
                 columns=[[type(c).__name__, repr(c)] for c in table.columns],
                 dtypes=list(map(str, table.dtypes)))
    vectors = {}
    for name, array in zip(("lnK", "activity"), arrays):
        shape[name] = [type(array).__name__, str(array.dtype), list(array.shape)]
        vectors[name] = exact(array.tolist())
    emit(log, rows=exact(rows), axis=list(system.vapor.rxn_coefs.columns), shape=shape, **vectors)


def replay_system(case, log):
    import numpy as np
    import pandas as pd

    # Resume after replacement without rereading the trace on every solve.
    calls = [json.loads(line).get("call") for line in log.read_text().splitlines()] if log.exists() else []
    systems = count(1 + calls.count("System"))
    attempts = count(1 + calls.count("eval_gas_abundances"))

    def native(method):
        # Preserve positional vs keyword arguments, including explicit defaults.
        @wraps(method)
        def call(self, *args, **kwargs):
            if method.__name__ == "__init__":
                self.number = next(systems)
            emit(log, call="System" if method.__name__ == "__init__" else method.__name__,
                 system=self.number, args=exact(args), kwargs=exact(kwargs))
            reply = method(self, *args, **kwargs)
            if method.__name__ == "eval_gas_abundances":
                record_vaporock_reply(log, self, reply)
            return reply
        return call

    class System:
        @native
        def __init__(self, liq_mod="v1.0", vapor_database="JANAF", comp=None):
            if case == "pool.constructor" and self.number == 1:
                emit(log, error="RuntimeError", message="native construction failed")
                raise RuntimeError("native construction failed")
            self.last = None

        @native
        def set_melt_comp(self, melt_comp_wts):
            self.melt = "basalt" if "K2O" in melt_comp_wts else "mare"

        @native
        def eval_gas_abundances(self, T, logfO2, P=1e-10, full_output=False, method="activity"):
            if case == "pool.absent":
                return None
            first = next(attempts) == 1
            if case == "pool.timeout_twice" or (case == "pool.timeout_success" and first):
                emit(log, stalled=self.number)
                ticks = log.with_suffix(".ticks")
                offset = float(ticks.read_text()) if ticks.exists() else 0.
                temporary = log.with_suffix(".next")
                temporary.write_text(str(offset + float(log.with_suffix(".timeout").read_text()) + 1))
                temporary.replace(ticks)
                threading.Event().wait()  # The real pool must discard this process.
            if case == "pool.crash" and first:
                if not log.with_suffix(".pid").exists() or int(log.with_suffix(".pid").read_text()) != os.getpid():
                    raise RuntimeError("crash replay requires an isolated worker")
                emit(log, exit=17)
                os.write(2, b"VapoRock fatal error during native solve\n")
                os._exit(17)
            if case == "pool.exception" and first:
                emit(log, error="ValueError", message="native evaluation failed")
                raise ValueError("native evaluation failed")
            data = vaporock_fixture(self.melt, T, logfO2)
            if case == "pool.mismatch" and self.last:
                data = self.last  # Replay residue from the preceding solve.
            self.last = data
            rows = data["rows"]
            if case.endswith(".unproven"):
                # Replay the missing-potassium rows against a K-bearing melt.
                masked = dict(vaporock_fixture("mare", T)["rows"])
                rows = [[k, masked[k] if isinstance(masked[k], dict) else v] for k, v in rows]
            if case == "pool.mixed":
                rows = [[k, {"nonfinite": "nan"} if k == "Na(g)" else v]
                        for k, v in rows if k != "Mg(g)"]
            if case == "pool.nonfinite":
                rows = [[k, {"nonfinite": ("nan", "inf", "-inf")[i % 3]}]
                        for i, (k, _) in enumerate(rows)]
            self.vapor = SimpleNamespace(rxn_coefs=SimpleNamespace(columns=data["axis"]))
            values = [float(v["nonfinite"]) if isinstance(v, dict) else v for _, v in rows]
            table = pd.DataFrame({float(T): values}, dtype="float64",
                                 index=pd.Index([k for k, _ in rows], name="species_name"))
            if full_output:
                return (table, np.asarray(data["lnK"], dtype="float64"),
                        np.asarray(data["activity"], dtype="float64"))
            return table

    return System


def instrument(case, path):
    from openvapour.install import verify
    from openvapour.runner import process

    log = Path(path)
    identity = verify.identity

    def load(*args, **kwargs):
        loaded = identity(*args, **kwargs)
        import vaporock
        vaporock.System = replay_system(case, log)
        observe_warnings(ExitStack(), log)
        log.with_suffix(".pid").write_text(str(os.getpid()))
        return loaded

    verify.identity = load
    if case.startswith("pool.timeout"):
        process.time = replay_clock(log)


def replay_clock(log):
    import time

    ticks = log.with_suffix(".ticks")
    clock = SimpleNamespace(**vars(time))
    clock.monotonic = lambda: time.monotonic() + (float(ticks.read_text()) if ticks.exists() else 0.)
    return clock


def launch(runner, argv, options, case, log):
    code = argv.index("-c") + 1
    hook = f"from scripts.compare_vaporock import instrument; instrument({case!r}, {str(log)!r}); "
    if "runpy.run_module" not in argv[code]:
        raise RuntimeError("could not instrument VapoRock launch")
    argv[code] = argv[code].replace("runpy.run_module", hook + "runpy.run_module")
    return runner(argv, **options)


def record_frame(log, frame):
    if "id" not in frame:
        return
    failure = frame.get("failure")
    if failure:
        frame = {**frame, "failure": {k: v for k, v in failure.items() if k != "traceback"}}
    tables = []
    for line in reversed(log.read_text().splitlines()):
        event = json.loads(line)
        if "runner_frame" in event:
            break
        if "rows" in event:
            tables.append(event)
    emit(log, runner_frame=exact(frame))
    reply = frame.get("reply")
    if failure and failure["evidence"]:
        reply = failure["evidence"][-1]
    observations = []
    if reply and ("rows" in reply or not failure):
        observations = [reply["reused"], reply] if "reused" in reply else [reply]
        if "fresh" in reply:
            observations.append(reply["fresh"])
    if len(tables) != len(observations):
        emit(log, wire_difference="observation count", received=len(observations))
        return
    for table, received in zip(reversed(tables), observations, strict=True):
        if not isinstance(received, dict):
            emit(log, wire_difference="missing observation")
            continue
        if table["rows"] is None:
            if received.get("rows") != [] or received.get("empty_speciation_cause") != "payload_absent":
                emit(log, wire_difference="absent table")
            continue
        fields = ["rows"]
        if "activity" in table:
            fields.extend(("axis", "activity", "lnK"))
        for key in fields:
            if key not in received or exact(received[key]) != table[key]:
                emit(log, wire_difference=key, received=exact(received.get(key)))


def run(stack, log, case):
    from engines.vaporock import VapoRockProvider
    from openvapour.runner import process
    from simulator import engine_pool
    from simulator.melt_backend import vaporock
    from simulator.melt_backend import runner_worker
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
    from scripts.compare_engine_routes import battery_cell, observe
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView
    from simulator.vapour_rail import calibration

    observe_warnings(stack, log)
    runner = process.Runner
    decode = process.decode_line

    def received(*args):
        frame = decode(*args)
        record_frame(log, frame)
        return frame

    stack.enter_context(patch.object(process, "decode_line", received))
    stack.enter_context(patch.object(process, "Runner",
                                     lambda argv, **kw: launch(runner, argv, kw, case, log)))
    if case == "pool.crash":
        stderr = stack.enter_context(log.with_suffix(".stderr").open("w+b"))
        read_output = engine_pool._read_native_output
        reader_done = threading.Event()

        def reader(connection, *, stderr_fd=2):
            read_output(connection, stderr_fd=stderr.fileno())
            reader_done.set()

        stack.enter_context(patch.object(engine_pool, "_read_native_output", reader))
    for name in ("initialize", "equilibrate", "_call_vaporock"):
        observe(stack, vaporock.VapoRockBackend, name, log)
    if not case.startswith("direct."):
        factory = vaporock.VapoRockBackend._worker

        def observed_worker(backend, index):
            worker = factory(backend, index)
            start = worker.start

            def started(**kwargs):
                instance = start(**kwargs)
                emit(log, bootstrap=[backend._temperature_units, backend._vapor_pressure_units,
                                     backend._warm_worker_enabled and backend._reuse_system])
                return instance

            worker.start = started
            return worker

        stack.enter_context(patch.object(vaporock.VapoRockBackend, "_worker", observed_worker))
        observe(stack, runner_worker.RunnerWorker, "call", log)
    if case.startswith("pool.timeout"):
        log.with_suffix(".timeout").write_text(str(vaporock.VAPOROCK_WARM_CALL_TIMEOUT_S))
        clock = replay_clock(log)
        for module in (engine_pool, process, runner_worker):
            stack.enter_context(patch.object(module, "time", clock))

    data = vaporock_fixture("basalt", 1750)
    if case.startswith("battery."):
        pot = battery.BinaryPot(data["name"], None, "VapoRock replay", data["wt"])
        return battery_cell(stack, "vaporock", pot, data["T"], data["logfO2"])
    if case.endswith(".full"):
        if case == "pool.full":
            backend = calibration.open_warm_vaporock_backend()
            stack.callback(backend.close)
        else:
            backend = vaporock.VapoRockBackend()
            stack.callback(backend.close)
            if not backend.initialize({}):
                raise RuntimeError(backend._last_error)
        data = vaporock_fixture("mare", 1750, -6)
        return backend.equilibrate(data["T"] - CELSIUS_TO_KELVIN_OFFSET,
                                   composition_kg=data["wt"], fO2_log=data["logfO2"],
                                   include_oxide_activities=True)
    if case.startswith("direct."):
        stack.enter_context(patch.dict(os.environ, {vaporock.SESSION_WARM_ENV: "0"}))
        provider = VapoRockProvider()
        observe(stack, provider, "dispatch", log)
        _, mol = battery.composition_kg_and_mol(data["wt"])
        try:
            return provider.dispatch(IntentRequest(
                ChemistryIntent.VAPOR_PRESSURE, ProviderAccountView({provider.DECLARED_ACCOUNT: mol}, {}),
                data["T"] - CELSIUS_TO_KELVIN_OFFSET, 1e-6, data["logfO2"],
                control_inputs={"pO2_bar": 10 ** data["logfO2"]}))
        finally:
            if provider._backend is not None:
                provider._backend.close()

    reuse = case in ("pool.reuse", "pool.reverse", "pool.mismatch")
    backend = calibration.open_warm_vaporock_backend(reuse_system=reuse)
    stack.callback(backend.close)
    points = list(VAPOROCK_POINTS)
    if case == "pool.reverse":
        points.reverse()
    elif case in ("pool.nonfinite", "pool.absent", "pool.mixed", "pool.unproven"):
        points = points[:1]
    elif case.startswith("pool.timeout") or case in ("pool.constructor", "pool.exception", "pool.crash"):
        # No automatic retry on this route. Exercise the next request on the same pool.
        points = points[:1] * 2
    results = []
    for name, temperature, oxygen in points:
        data = vaporock_fixture(name, temperature, oxygen)
        _, mol = battery.composition_kg_and_mol(data["wt"])
        form = calibration.Formulation(name, name, mol, "integration", "")
        cell = calibration.CalibrationCell(f"{name}_{temperature}_{oxygen}", form, data["T"], "imposed",
                                           data["logfO2"], calibration.HoldoutSplit.TRAIN)
        results.append(calibration.evaluate_cell(backend, cell))
        if case == "pool.crash" and len(results) == 1:
            if not reader_done.wait(engine_pool.ENGINE_WORKER_STOP_PAIR_JOIN_S):
                raise TimeoutError("crashed worker stderr reader did not finish")
            emit(log, caller_stderr=exact(log.with_suffix(".stderr").read_bytes()))
    return results


def exclude_worker_death_race(events, cells):
    from scripts.compare_engine_routes import WORKER_DIED
    # Only change the recording, after the caller has consumed the original result.
    solves = (event["equilibrate"] for event in events if "equilibrate" in event)
    for solve, cell in zip(solves, cells, strict=True):
        pairs = solve["diagnostics"]["map"]
        diag = dict(pairs)
        if diag.get("backend_failure_disposition") != "worker_died":
            continue
        quoted = f"VapoRock equilibrate failed: {diag['engine_exception']}: {diag['engine_exception_message']}"
        for pair in pairs:
            if pair[0] in ("engine_exception", "engine_exception_message"):
                pair[1] = WORKER_DIED
        for output in (solve, cell):
            output["warnings"] = [WORKER_DIED if w == quoted else w for w in output["warnings"]]


def summarize(log, case, events, result):
    if case == "pool.crash":
        exclude_worker_death_race(events, result)
    starts = sum(e.get("call") == "eval_gas_abundances" for e in events)
    cleanup = dict(system_constructions=sum(e.get("call") == "System" for e in events))
    frames = [[i, e["runner_frame"]] for i, e in enumerate(events) if "runner_frame" in e]
    events[:] = [e for e in events if "runner_frame" not in e]
    return dict(native_starts=starts, runner_frames=frames, **cleanup)
