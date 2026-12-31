"""Record with 'record OUT.json', then 'compare BEFORE.json AFTER.json'.

Use --write-warm-cache PATH on the baseline and --read-warm-cache PATH on
the candidate. Without either option warm reads this recording's cold row.
At the MAGEMin switch, record the simulator's received reply before parsing.

Exclusions:
* No PID, uid, lock name, cwd or temporary path (process/slot allocation).
  Files are relative to the native cwd. Inherited environment is private and
  machine-specific. Seed LANG, PATH and DISPLAY. If no executable is installed,
  identify the stand-in version fixture as MAGEMin without its checkout path.
* Battery hostname, wall_s and cpu_s measure the host, not the solve.
* SQLite pages, sequences, box and build IDs are storage/forensic metadata.
  Keep actual lookup, HOT, provenance and compressed COLD payload bytes.
* No revision label, timestamps, traceback paths or warning source locations
  (checkout and run identity). Keep exception types and warning text in order.
"""
import argparse
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import fields, is_dataclass
from enum import Enum
import fcntl
from functools import partial, wraps
import json
import logging
import multiprocessing
from multiprocessing import resource_tracker
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from simulator import engine_cache as cache, reduced_real_determinism as determinism
from simulator.diagnostic_helpers import binary_pot_battery as battery
from simulator.evaporation import EvaporationFluxRefusal
from simulator.melt_backend import liquidus, magemin
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
from engines.magemin import provider as provider_module
from tests.chemistry.support import _build_sim, _load_yaml
from tests.magemin_test_support import close_test_owned_magemin_backend

FIXTURES = ROOT / "tests/fixtures/magemin"
MARE = "mare_1200_corrected"
OTHER_CAPTURES = ("mare_1500_liquid", "basalt_1150_partly_molten")
BATTERY = ("bypass", "empty", *OTHER_CAPTURES, "permission", "crash", "refusal")
GATE = ("success", "invalid", "refusal", "crash", "timeout_success", "timeout_twice")


def exact(value):
    if isinstance(value, float):
        return {"f64": struct.pack(">d", value).hex()}
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, Enum):
        return exact(value.value)
    if is_dataclass(value):
        return {f.name: exact(getattr(value, f.name)) for f in fields(value)
                if not (isinstance(value, battery.EquilibrateCell)
                        and f.name in ("hostname", "wall_s", "cpu_s"))}
    if isinstance(value, Mapping):
        return {"map": [[k, exact(v)] for k, v in value.items() if k != "producer_pid"]}
    if isinstance(value, tuple):
        return {"tuple": [exact(v) for v in value]}
    if isinstance(value, list):
        return [exact(v) for v in value]
    return value


def emit(log, **event):
    # Synchronous worker requests let parent and child share one ordered log.
    with log.open("a") as stream:
        print(json.dumps(event, allow_nan=False), file=stream)


def observe(stack, owner, name, log):
    original = getattr(owner, name)

    @wraps(original)
    def call(*args, **kwargs):
        entry = {}
        if name == "dispatch":
            request = args[0] if args else kwargs["request"]
            entry = dict(provider=owner.capability_profile().provider_id,
                         intent=request.intent.value, composition=exact(request.account_view.accounts),
                         temperature_C=exact(request.temperature_C), pressure_bar=exact(request.pressure_bar),
                         oxygen=exact((request.fO2_log, request.redox_state, request.fe_redox_policy)))
        elif name == "maybe_contains":
            entry["lookup_key"] = exact(args[1] if len(args) > 1 else kwargs["key"])
        elif name == "initialize":
            entry["config"] = exact(args[1] if len(args) > 1 else kwargs["config"])
        emit(log, call=name, **entry)
        try:
            result = original(*args, **kwargs)
        except Exception as exc:
            if name == "_call_magemin":
                emit(log, slot_free_on_failure=slot_free(log))
            emit(log, raised=name, error=type(exc).__name__, message=str(exc),
                 cause=getattr(exc, "exception_type", None),
                 disposition=getattr(exc, "failure_disposition", None))
            raise
        emit(log, **{name: exact(result)})
        return result

    stack.enter_context(patch.object(owner, name, call))


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def capture(case):
    name = case.split(".")[1]
    return fixture(name if name in OTHER_CAPTURES else MARE)


def reply(case, argv, index, attempt):
    if "--version" in argv:
        return fixture("version")
    if case == "gate.timeout_twice" or (case == "gate.timeout_success" and index == 0):
        return fixture("timeout")
    if case.endswith((".crash", ".refusal")):
        return fixture(case.split(".")[1])
    if case.startswith("gate."):
        temperature = float(next(a.split("=")[1] for a in argv if a.startswith("--Temp=")))
        row = next(r for r in fixture("gate") if "below_C" not in r or temperature < r["below_C"])
        if "stdout_file" in row:
            row["stdout"] = (FIXTURES / row["stdout_file"]).read_bytes().decode()
        if "capture" not in row:
            return row
        data = fixture(row["capture"])
    else:
        data = capture(case)
    return data["starts"][min(attempt, len(data["starts"]) - 1)]


def native_run(case, log, clock):
    @wraps(subprocess.run)
    def run(*popenargs, input=None, capture_output=False, timeout=None, check=False, **kwargs):
        argv = popenargs[0] if popenargs else kwargs["args"]
        cwd = Path(kwargs["cwd"])
        files = {str(p.relative_to(cwd)): p.read_bytes() for p in cwd.rglob("*") if p.is_file()}
        # A timeout may replace the worker. Only a new solve resets the QFM index.
        solves = attempt = 0
        with log.open() as stream:
            for line in stream:
                event = json.loads(line)
                if event.get("call") == "_call_magemin":
                    attempt = 0
                if event.get("call") == "native" and "--version" not in event["argv"]:
                    solves += 1
                    attempt += 1
        denied = case == "battery.permission" and "--version" not in argv
        row = (dict(exit=None, stdout=None, stderr=None, matlab=None) if denied
               else reply(case, argv, solves, attempt))
        if argv[0] == str(FIXTURES / "version.json"):
            argv = ["MAGEMin", *argv[1:]]
        options = {k: exact(v) for k, v in kwargs.items() if k not in ("args", "cwd", "env")}
        options.setdefault("stdin", "inherited" if input is None else "pipe")
        emit(log, call="native", argv=argv, input=exact(input), env=kwargs.get("env"),
             options=options, capture_output=capture_output, check=check, cwd=str(cwd),
             slot_held=not slot_free(log),
             files=exact(files), timeout=exact(timeout), exit=row["exit"], stdout=row["stdout"],
             stderr=row["stderr"], matlab=row["matlab"],
             error="PermissionError" if denied else "TimeoutExpired" if row["exit"] is None else None)
        if denied:
            raise PermissionError("MAGEMin execution denied")
        if row["exit"] is None:
            clock.now += timeout
            raise subprocess.TimeoutExpired(argv, timeout)
        clock.now += 0.4  # test_magemin_fo2_readback corrective solve
        if row["matlab"] is not None:
            output = cwd / "output"
            output.mkdir(exist_ok=True)
            (output / "_matlab_output.txt").write_bytes(row["matlab"].encode())
        completed = subprocess.CompletedProcess(argv, row["exit"], row["stdout"], row["stderr"])
        if check:
            completed.check_returncode()
        return completed

    return run


def install(stack, case, log):
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    local_os = SimpleNamespace(**vars(os))
    local_os.environ = {"DISPLAY": "inherited", "LANG": "C", "PATH": "/usr/bin:/bin"}
    process = SimpleNamespace(**vars(subprocess))
    process.run = native_run(case, log, clock)
    for name, value in (
        ("_MAGEMIN_SUBPROCESS_LOCK_DIR", log.parent),
        ("_MAGEMIN_SUBPROCESS_LOCK", log.parent / "slot.lock"),
        ("os", local_os),
        ("time", clock), ("subprocess", process),
    ):
        stack.enter_context(patch.object(magemin, name, value))
    stack.enter_context(patch.object(liquidus, "time", clock))
    original_slot = magemin._magemin_subprocess_slot
    owner = "worker" if multiprocessing.parent_process() else "caller"

    @contextmanager
    def slot(timeout_s):
        try:
            with original_slot(timeout_s):
                emit(log, slot="enter", owner=owner)
                yield
        finally:
            emit(log, slot="exit", owner=owner)

    stack.enter_context(patch.object(magemin, "_magemin_subprocess_slot", slot))
    observe(stack, magemin, "_magemin_corrected_buffer_offset", log)
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: emit(log, logger=record.name, level=record.levelname,
                                       message=record.getMessage())
    logging.getLogger().addHandler(handler)
    stack.callback(logging.getLogger().removeHandler, handler)
    stack.enter_context(warnings.catch_warnings())
    warnings.simplefilter("always")

    def warning(message, category, filename, lineno, file=None, line=None):
        emit(log, warning=category.__name__, message=str(message))

    stack.enter_context(patch.object(warnings, "showwarning", warning))


def bootstrap(binary_path, database, config, *, case, log):
    # Spawn imports this module afresh. Keep patches until worker exit.
    install(ExitStack(), case, log)
    return magemin._bootstrap_magemin_subprocess_worker(binary_path, database, config)


def binary_pot():
    pots, _ = battery.load_binary_pots()
    return next(p for p in pots if p.pot_id == "mgo_sio2_40_60")


def forbidden(request):
    raise AssertionError("terminal input reached a second provider")


def gate(stack, log, case):
    pot = binary_pot()
    settings = _load_yaml("setpoints.yaml")
    settings["chemistry_kernel"]["liquid_fraction_provider"] = "magemin"
    feed = {"binary": {"composition_wt_pct": dict(pot.composition_wt_pct)}}
    sim = _build_sim("binary", _load_yaml("vapor_pressures.yaml"), feed, settings)
    sim._register_freeze_gate_liquid_fraction_providers()
    primary, *others = sim._chem_registry.gate_provider_order
    if case == "gate.invalid":
        stack.enter_context(patch.dict(provider_module._SHADOW_BACKEND_CONFIG,
                                       liquidus_finder_budget_s=None))
        for other in others:
            stack.enter_context(patch.object(other, "dispatch", forbidden))
    else:
        sim._chem_registry.register_gate_provider_order([primary])
    observe(stack, sim, "_freeze_gate_cache_key_and_domain", log)
    observe(stack, sim, "_dispatch_only", log)
    observe(stack, sim, "_melt_redox_liquidus_gate_record", log)
    observe(stack, primary, "dispatch", log)
    observe(stack, determinism, "gate_curve_provider_timeout_reason", log)
    try:
        result = sim._melt_redox_liquidus_gate_curve()
        if case == "gate.success":
            emit(log, memo_read=True)
            emit(log, repeated_curve=exact(sim._melt_redox_liquidus_gate_curve()))
        return result
    except EvaporationFluxRefusal as exc:
        cause = exc.__cause__ or exc.__context__
        return dict(error=type(exc).__name__, reason=exc.reason, diagnostic=exc.diagnostic,
                    terminal_refusal=exc.terminal_refusal,
                    cause=(type(cause).__name__, str(cause)) if cause else None)
    finally:
        close_test_owned_magemin_backend(sim)


def stored(path):
    if not path.exists():
        return []
    with cache._read_cache(path) as (db, cold):
        return [dict(key=k, hot=v, provenance=cache._read_provenance(db, pid),
                     cold=db.execute("SELECT value FROM cold.engine_values WHERE row_seq=?",
                                     (seq,)).fetchone() if cold else None)
                for k, v, pid, seq in db.execute(
                    "SELECT key,value,provenance_id,row_seq FROM engine_outputs ORDER BY key")]


def slot_free(log):
    for lock in log.parent.glob("slot.*"):
        with lock.open() as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
    return True


def child_pids():
    return set(subprocess.check_output(["pgrep", "-P", str(os.getpid())]).split())


def record_case(case, path):
    with ExitStack() as stack:
        log = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "events.jsonl"
        install(stack, case, log)
        resource_tracker.ensure_running()  # Include the persistent spawn helper in the baseline.
        children = child_pids()
        stack.enter_context(patch.object(magemin, "_MAGEMIN_ENGINE_VERSION_CACHE", {}))
        if magemin.MAGEMinBackend()._resolve_binary_path() is None:
            # A readable identity lets the real gate memo verify its producer.
            stack.enter_context(patch.object(magemin.MAGEMinBackend, "_resolve_binary_path",
                                             lambda self: FIXTURES / "version.json"))
        stack.enter_context(patch.object(magemin, "_bootstrap_magemin_subprocess_worker",
                                         partial(bootstrap, case=case, log=log)))
        stack.callback(cache._forget_process_cache, path)
        stack.enter_context(cache._engine_cache_path_scope(path))
        readonly = case in ("battery.empty", "battery.warm")
        stack.enter_context(patch.dict(os.environ, REGOLITH_ENGINE_CACHE_BOX="s1",
                                       REGOLITH_ENGINE_CACHE_MODE="readonly" if readonly else ""))
        stack.enter_context(patch.object(cache, "_COUNTERS", {}))
        connect = cache._connect

        def trace(sql):
            if sql.startswith("SELECT ") and f" FROM {cache._TABLE} WHERE key=" in sql:
                emit(log, sqlite_lookup=sql.partition("WHERE key=")[2])

        def traced_connect(path, *, readonly):
            db = connect(path, readonly=readonly)
            if db is not None:
                db.set_trace_callback(trace)
            return db

        stack.enter_context(patch.object(cache, "_connect", traced_connect))
        if case == "battery.empty":
            cache._connect(path, readonly=False)
            cache._forget_process_cache(path)
        if case == "battery.bypass":
            stack.enter_context(cache._without_engine_cache())
        for name in ("initialize", "equilibrate", "_call_magemin"):
            observe(stack, magemin.MAGEMinBackend, name, log)
        observe(stack, battery, "_call_cached_backend_equilibrate", log)
        observe(stack, cache, "engine_cache_key", log)
        observe(stack, cache._Bloom, "maybe_contains", log)
        if case.startswith("gate."):
            result = gate(stack, log, case)
        else:
            data = capture(case)
            pot = (binary_pot() if case == "battery.refusal" else
                   battery.BinaryPot(data["case"], None, "MAGEMin replay", data["wt"]))
            stack.enter_context(patch.object(cache, "_RUNTIME_IDENTITIES", {}))
            stack.enter_context(patch.object(cache, "_RUNTIME_BACKENDS", {}))
            handle = battery.open_battery_engine("magemin")
            if not handle.available:
                raise RuntimeError(handle.unavailable_reason)
            try:
                result = battery.equilibrate_cell(
                    handle, pot, temperature_K=data["temperature_C"] + CELSIUS_TO_KELVIN_OFFSET,
                    physical_pressure_bar=1.0,
                    po2=battery.Po2Request(battery.PO2_COMMANDED, 10 ** data["fO2_log"]))
            finally:
                handle.backend.close()
        events = [json.loads(line) for line in log.read_text().splitlines()]
        directories = [Path(e.pop("cwd")) for e in events if "cwd" in e]
        starts = sum(e.get("call") == "native" and e["error"] != "PermissionError" for e in events)
        return dict(native_starts=starts, events=events, result=exact(result),
                    counters=cache.engine_cache_counters().get("magemin", {}),
                    stored=[{k: exact(v) for k, v in row.items()} for row in stored(path)],
                    slot_free=slot_free(log), cwd_gone=not any(d.exists() for d in directories),
                    worker_ended=not (child_pids() - children))


def dump(path, data):
    path.write_text(json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n")


def record(out, write_warm_cache=None, read_warm_cache=None):
    if read_warm_cache is not None and not read_warm_cache.is_file():
        raise FileNotFoundError(read_warm_cache)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cold = root / "cold.sqlite"
        data = {"battery.cold": record_case("battery.cold", cold)}
        if write_warm_cache is not None:
            cache.snapshot_cache(cold, write_warm_cache)
        warm = root / "warm.json"
        seed = read_warm_cache or write_warm_cache or cold
        subprocess.run([sys.executable, __file__, "_warm", warm, seed], check=True)
        data["battery.warm"] = json.loads(warm.read_text())
        for route, names in (("battery", BATTERY), ("gate", GATE)):
            for name in names:
                case = f"{route}.{name}"
                data[case] = record_case(case, root / (case + ".sqlite"))
        dump(out, data)


def difference(a, b, path):
    if type(a) is type(b):
        if isinstance(a, (list, dict)):
            if isinstance(a, dict) and a.keys() == b.keys() == {"map"}:
                a, b = dict(a["map"]), dict(b["map"])
                if a.keys() == b.keys() and list(a) != list(b):
                    return f"{path}.keys: {list(a)!r} != {list(b)!r}"
            if isinstance(a, list):
                a, b = dict(enumerate(a)), dict(enumerate(b))
            keys = dict.fromkeys((*a, *b))
            for k in sorted(keys, key=lambda key: key not in ("native_starts", "slot", "logger")):
                child = f"{path}[{k}]" if isinstance(k, int) else f"{path}.{k}"
                if k not in a or k not in b:
                    return f"{child}: {a.get(k, '<missing>')!r} != {b.get(k, '<missing>')!r}"
                diff = difference(a[k], b[k], child)
                if diff:
                    return diff
            return None
        if a == b:
            return None
    return f"{path}: {a!r} != {b!r}"


def compare(before, after):
    a, b = (json.loads(p.read_text()) for p in (before, after))
    failed = False
    for case in sorted(a.keys() | b.keys()):
        diff = difference(a.get(case, "<missing>"), b.get(case, "<missing>"), case)
        if diff:
            print(diff)
            failed = True
    return int(failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("record", "compare", "_warm"))
    parser.add_argument("out", type=Path)
    parser.add_argument("other", type=Path, nargs="?")
    seed = parser.add_mutually_exclusive_group()
    seed.add_argument("--write-warm-cache", type=Path)
    seed.add_argument("--read-warm-cache", type=Path)
    args = parser.parse_args()
    if args.action == "record":
        record(args.out, args.write_warm_cache, args.read_warm_cache)
    elif args.other is None:
        parser.error("second path required")
    elif args.action == "_warm":
        dump(args.out, record_case("battery.warm", args.other))
    else:
        sys.exit(compare(args.out, args.other))
