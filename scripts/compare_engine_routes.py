"""Record with 'record OUT.json', then 'compare BEFORE.json AFTER.json'.

Select --engine magemin, vaporock, thermoengine or alphamelts.
Use the installed native environment for imports and cache identity.
Use --write-warm-cache PATH on the baseline and --read-warm-cache PATH on
the candidate. Without either option warm reads this recording's cold row.
At the MAGEMin switch, record the simulator's received reply before parsing.

Exclusions:
* No PID, uid, lock name, cwd or temporary path (process/slot allocation).
  Files are relative to the native cwd. Inherited environment is private and
  machine-specific. Seed LANG, PATH and DISPLAY. If no executable is installed,
  identify the stand-in version fixture as MAGEMin without its checkout path.
* Mask only the gate origin producer_evidence digest, which includes install
  paths. Keep evidence-unavailable and other non-digest values.
* Third-party import warnings depend on which libraries are already loaded.
* On worker_died only, pipe EOF races process state. Replace the
  reported exception type, message and quoting warning with <worker died>.
* Battery hostname, wall_s and cpu_s measure the host, not the solve.
* SQLite pages, sequences, box and build IDs are storage/forensic metadata.
  Keep actual lookup, HOT, provenance and compressed COLD payload bytes.
* No revision label, timestamps, traceback paths or warning source locations
  (checkout and run identity). Keep exception types and warning text in order.
"""
import argparse
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import fields, is_dataclass
from enum import Enum
from functools import partial, wraps
import json
import logging
from multiprocessing import resource_tracker
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from simulator import engine_cache as cache, engine_pool
from simulator.diagnostic_helpers import binary_pot_battery as battery

WORKER_DIED = "<worker died>"
CELL_METADATA = ("hostname", "wall_s", "cpu_s")


def exact(value):
    if isinstance(value, float):
        return {"f64": struct.pack(">d", value).hex()}
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, Enum):
        return exact(value.value)
    if is_dataclass(value):
        result = {f.name: exact(getattr(value, f.name)) for f in fields(value)
                  if not (isinstance(value, battery.EquilibrateCell)
                          and f.name in CELL_METADATA)}
        if hasattr(value, "vaporock_full_speciation_Pa"):
            result["vaporock_full_speciation_Pa"] = exact(value.vaporock_full_speciation_Pa)
        return result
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


def observe(stack, owner, name, log, *, failure=None):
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
            if entry["provider"] == "vaporock":
                entry["controls"] = exact(request.control_inputs)
        elif name == "start":
            entry.update(startup_timeout=exact(args[0].startup_timeout_s),
                         call_timeout=exact(args[0].call_timeout_s), options=exact(kwargs))
        elif name == "call":
            timeout = kwargs["timeout_s"] if "timeout_s" in kwargs else args[0].call_timeout_s
            entry.update(request=exact(args[1]), timeout=exact(timeout))
        elif name == "_call_vaporock":
            entry.update(arguments=exact(args[1:]), keywords=exact(kwargs))
        elif name == "maybe_contains":
            entry["lookup_key"] = exact(args[1] if len(args) > 1 else kwargs["key"])
        elif name == "initialize":
            entry["config"] = exact(args[1] if len(args) > 1 else kwargs["config"])
        emit(log, call=name, **entry)
        try:
            result = original(*args, **kwargs)
        except Exception as exc:
            if name == "_call_magemin":
                from scripts.compare_magemin import slot_free
                emit(log, slot_free_on_failure=slot_free(log))
            if name in ("call", "_call_vaporock"):
                entry = dict(cause_type=getattr(exc, "external_exception", getattr(exc, "exc_name", None)),
                             phase=getattr(exc, "phase", None), returncode=getattr(exc, "returncode", None))
            else:
                entry = {}
            if name == "call" and isinstance(exc, engine_pool.EngineWorkerTimeout):
                failed_pid = log.with_suffix(".pid").read_bytes()
                emit(log, worker_gone_on_timeout=failed_pid not in child_pids())
            if failure:
                entry.update(failure(exc))
            message = str(exc).partition("\nTraceback (most recent call last):")[0]
            if "ThermoEngine dylibs missing:" in message:
                message = message.replace(str(ROOT), "<checkout>")
            if name == "_call_vaporock" and getattr(exc, "failure_disposition", None) == "worker_died":
                entry["cause_type"] = message = WORKER_DIED
            emit(log, raised=name, error=type(exc).__name__, message=message, **entry,
                 cause=getattr(exc, "exception_type", None),
                 disposition=getattr(exc, "failure_disposition", None))
            raise
        recorded = result
        if name == "request" or (
            name == "call" and isinstance(args[1], Mapping) and args[1].get("qualification")
        ):
            recorded = {k: v for k, v in result.items() if k not in CELL_METADATA}
        if name == "_melt_redox_liquidus_gate_record" and isinstance(result, Mapping):
            origin = result.get("origin")
            evidence = origin.get("producer_evidence") if isinstance(origin, Mapping) else None
            if isinstance(evidence, str) and re.fullmatch(r"[0-9a-f]{64}", evidence):
                recorded = {**result, "origin": {**origin, "producer_evidence": "<fingerprint>"}}
        field = {"call": "worker_reply", "request": "cell_reply"}.get(name, name)
        emit(log, **{field: exact(recorded)})
        return result

    stack.enter_context(patch.object(owner, name, call))


def observe_warnings(stack, log):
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


NATIVE_ENV = {"DISPLAY": "inherited", "LANG": "C", "PATH": "/usr/bin:/bin"}


def native_os():
    local_os = SimpleNamespace(**vars(os))
    local_os.environ = NATIVE_ENV.copy()
    return local_os


def battery_cell(stack, engine, pot, temperature_K, fO2_log, *, qualification=False):
    stack.enter_context(patch.object(cache, "_RUNTIME_IDENTITIES", {}))
    stack.enter_context(patch.object(cache, "_RUNTIME_BACKENDS", {}))
    handle = battery.open_battery_engine(engine)
    if not handle.available:
        raise RuntimeError(handle.unavailable_reason)
    try:
        return battery.equilibrate_cell(
            handle, pot, temperature_K=temperature_K, physical_pressure_bar=1.0,
            qualification=qualification,
            po2=battery.Po2Request(battery.PO2_COMMANDED, 10 ** fO2_log))
    finally:
        handle.backend.close()


def without_vaporock(stack):
    from simulator.melt_backend import vaporock

    # Exercise the real Antoine fallback without starting a second engine.
    def unavailable(name, package=None):
        raise ImportError(name)

    stack.enter_context(patch.object(vaporock, "importlib", SimpleNamespace(import_module=unavailable)))


def cell_bootstrap(engine, engine_settings=None, *, case, log, instrument):
    # The isolated cell opens its own backend and spawns its own solve worker.
    instrument(ExitStack(), log, case)
    resource, identity = battery._bootstrap_isolated_cell_engine(engine, engine_settings)
    emit(log, nested_ready=resource.handle.available)
    return resource, identity


def qualification_cell(stack, log, case, instrument):
    observe(stack, battery._IsolatedCellWorker, "request", log)
    stack.enter_context(patch.object(battery, "_ISOLATED_CELL_WORKERS", {}))
    stack.callback(battery._close_isolated_cell_workers)
    bootstrap = partial(cell_bootstrap, case=case, log=log, instrument=instrument)
    stack.enter_context(patch.object(battery, "_bootstrap_isolated_cell_engine", bootstrap))


def melts_dispatch(stack, log, backend, target, *, cooling=False):
    from engines.alphamelts.provider import AlphaMELTSProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    provider = AlphaMELTSProvider(backend)
    observe(stack, provider, "dispatch", log)
    _, mol = battery.composition_kg_and_mol(target["wt"])
    return provider.dispatch(IntentRequest(
        ChemistryIntent.GATE_LIQUID_FRACTION if cooling else ChemistryIntent.SILICATE_EQUILIBRIUM,
        ProviderAccountView({provider.DECLARED_ACCOUNT: mol}, {}),
        target["temp"], 1.0, target["oxygen"]))


def stored(path):
    if not path.exists():
        return []
    with cache._read_cache(path) as (db, cold):
        return [dict(key=k, hot=v, provenance=cache._read_provenance(db, pid),
                     cold=db.execute("SELECT value FROM cold.engine_values WHERE row_seq=?",
                                     (seq,)).fetchone() if cold else None)
                for k, v, pid, seq in db.execute(
                    "SELECT key,value,provenance_id,row_seq FROM engine_outputs ORDER BY key")]


def timeout_clock(stack, log, timeout, *, freeze=False):
    # Advance past the job deadline only after the native double has stalled.
    # Allow one tick for the parent to establish its deadline after send().
    stall = log.with_suffix(".stall")
    seen = False
    offset = 0.0
    started = time.monotonic()

    def monotonic():
        nonlocal offset, seen
        if stall.exists():
            if seen:
                stall.unlink()
                offset += timeout + 1
            seen = not seen
        if not freeze:
            return time.monotonic() + offset
        # Runs again after ten minutes, so a child that hangs still meets its limit.
        return offset + max(0.0, time.monotonic() - started - 600.0)

    clock = SimpleNamespace(**vars(time))
    clock.monotonic = monotonic
    stack.enter_context(patch.object(engine_pool, "time", clock))


def child_pids():
    children = subprocess.run(["pgrep", "-P", str(os.getpid())], stdout=subprocess.PIPE)
    if children.returncode == 1:
        return set()
    children.check_returncode()
    return set(children.stdout.split())


def children_ended(before):
    deadline = time.monotonic() + 60
    while child_pids() - before:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def engine_module(engine):
    if engine == "alphamelts":
        from scripts import compare_alphamelts as module
    elif engine == "thermoengine":
        from scripts import compare_thermoengine as module
    elif engine == "vaporock":
        from scripts import compare_vaporock as module
    else:
        from scripts import compare_magemin as module
    return module


def record_case(case, path, engine="magemin"):
    with ExitStack() as stack:
        log = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "events.jsonl"
        module = engine_module(engine)
        if engine == "magemin":
            module.prepare(stack, case, log)
        resource_tracker.ensure_running()  # Include the persistent spawn helper in the baseline.
        children = child_pids()
        stack.callback(cache._forget_process_cache, path)
        stack.enter_context(cache._engine_cache_path_scope(path))
        readonly = case in ("battery.empty", "battery.warm", "battery.refusal_warm")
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
        observe(stack, battery, "_call_cached_backend_equilibrate", log,
                failure=module.failure if engine == "thermoengine" else None)
        observe(stack, cache, "engine_cache_key", log)
        observe(stack, cache._Bloom, "maybe_contains", log)
        with ExitStack() as route:
            result = module.run(stack if engine == "magemin" else route, log, case)
        events = [json.loads(line) for line in log.read_text().splitlines()]
        if case.startswith("qualification."):
            # The cell can silently reopen an unavailable handle on its first request.
            if [e["nested_ready"] for e in events if "nested_ready" in e] != [True]:
                raise RuntimeError(f"qualification {engine} bootstrap failed")
            # A slow machine can cut the cell off; that is no record of the route.
            if (any(e.get("raised") == "request" for e in events)
                    or result.refusal_reason == battery.REFUSAL_TIMEOUT):
                raise RuntimeError(f"qualification {engine} cell was cut off")
        summary = module.summarize(log, case, events, result)
        return dict(events=events, result=exact(result),
                    counters=cache.engine_cache_counters().get(engine, {}),
                    stored=[{k: exact(v) for k, v in row.items()} for row in stored(path)],
                    **summary,
                    worker_ended=children_ended(children))


def dump(path, data):
    path.write_text(json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n")


def record(out, write_warm_cache=None, read_warm_cache=None, engine="magemin"):
    if read_warm_cache is not None and not read_warm_cache.is_file():
        raise FileNotFoundError(read_warm_cache)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cold = root / "cold.sqlite"
        data = {"battery.cold": record_case("battery.cold", cold, engine)}
        if engine in ("thermoengine", "alphamelts"):
            data["battery.refusal"] = record_case("battery.refusal", cold, engine)
        if write_warm_cache is not None:
            cache.snapshot_cache(cold, write_warm_cache)
        warm = root / "warm.json"
        seed = read_warm_cache or write_warm_cache or cold
        subprocess.run([sys.executable, __file__, "_warm", warm, seed, "--engine", engine], check=True)
        data.update(json.loads(warm.read_text()))
        for route, names in engine_module(engine).CASES:
            for name in names:
                case = f"{route}.{name}"
                data[case] = record_case(case, root / (case + ".sqlite"), engine)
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
            priority = ("native_starts", "system_constructions", "slot", "logger")
            for k in sorted(keys, key=lambda key: key not in priority):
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
    parser.add_argument("--engine", choices=("magemin", "vaporock", "thermoengine", "alphamelts"), default="magemin")
    seed = parser.add_mutually_exclusive_group()
    seed.add_argument("--write-warm-cache", type=Path)
    seed.add_argument("--read-warm-cache", type=Path)
    args = parser.parse_args()
    if args.action == "record":
        record(args.out, args.write_warm_cache, args.read_warm_cache, args.engine)
    elif args.other is None:
        parser.error("second path required")
    elif args.action == "_warm":
        cases = ["battery.warm"]
        if args.engine in ("thermoengine", "alphamelts"):
            cases.append("battery.refusal_warm")
        dump(args.out, {case: record_case(case, args.other, args.engine) for case in cases})
    else:
        sys.exit(compare(args.out, args.other))
