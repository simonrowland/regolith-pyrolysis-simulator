"""Replay ThermoEngine native answers in the existing smoke and solve processes.

No shipped caller automatically retries a timed-out or crashed ThermoEngine
equilibrium. grid_pregrind.py --retry-failed explicitly reruns saved failures.
The freeze-gate retry is MAGEMin-only. after_timeout cases submit a new
request on the retained backend and observe worker replacement.
"""
from contextlib import ExitStack
from functools import partial, wraps
from itertools import count
import json
import math
import sys
import os
from pathlib import Path
import threading
import weakref
from types import SimpleNamespace as NS
from unittest.mock import patch

from scripts.compare_trace import emit, exact, observe_warnings

ROOT = Path(__file__).resolve().parents[1]

CASES = (
    ("battery", ("bypass", "empty")),
    ("qualification", ("success", "refusal")),
    ("provider", ("target",)),
    ("compilation", ("pure",)),
    ("backend", ("reuse", "reverse", "solid", "nonconverged", "exception", "crash", "missing",
                 "missing_artifact", "after_timeout_success", "after_timeout_timeout")),
)
POINTS = ("basalt", "cool", "mare", "mare_hot", "target")


def refusal_case(case):
    return case.endswith((".refusal", ".refusal_warm"))


def fixture(point):
    path = ROOT / "tests/fixtures/thermoengine" / f"{point}.json"
    return json.loads(path.read_text(), object_hook=lambda obj: (
        float(obj["nonfinite"]) if obj.keys() == {"nonfinite"} else obj))


def missing_library(stack, log, case):
    from openvapour.install import verify
    from openvapour.install.pins import thermoengine_artifact_names

    names = thermoengine_artifact_names(verify.selected_lock("thermoengine"))
    if case == "backend.missing_artifact":
        is_file = Path.is_file

        def present(self):
            if self.name == names[-1]:
                emit(log, missing_artifact=self.name)
                return False
            return is_file(self)

        stack.enter_context(patch.object(Path, "is_file", present))
    else:
        load = verify.ctypes.CDLL

        @wraps(load)
        def traced(name, *args, **kwargs):
            if name and Path(name).name == names[0]:
                emit(log, missing=name)
                raise OSError("missing library")
            return load(name, *args, **kwargs)

        stack.enter_context(patch.object(verify, "ctypes", NS(CDLL=traced)))


def points(case):
    if case == "backend.reuse":
        return POINTS
    if case == "backend.reverse":
        return POINTS[::-1]
    if case == "backend.crash":
        return ("basalt",)
    if case == "backend.nonconverged":
        return ("solid", "solid2", "basalt")
    if case == "backend.solid":
        return tuple(f"dry{i}_{temp}" for i in range(5) for temp in (1100, 1000, 900))
    return ("basalt", "basalt")


def install(case, path):
    from openvapour.install import verify

    log = Path(path)
    identity = verify.identity

    def load(key, target, exe, *, solve=False):
        if case.startswith("backend.missing"):
            with ExitStack() as stack:
                missing_library(stack, log, case)
                return identity(key, target, exe, solve=solve)
        if case != "smoke":
            emit(log, bootstrap=sys.argv[1])
        loaded = identity(key, target, exe, solve=solve)
        from thermoengine import chem, equilibrate, model
        emit(log, loaded=loaded)
        replay(ExitStack(), case, log, chem, equilibrate, model)
        return loaded

    verify.identity = load


def replay(stack, case, log, chem, equilibrate, model):
    observe_warnings(stack, log)
    smoke = case == "smoke"
    numbers = count(1)
    data = fixture("smoke" if smoke else "basalt")
    replies = iter(data["calls"])
    if smoke:
        emit_smoke = sys.modules["__main__"].ThermoEngineSession._equilibrate_in_process

        @wraps(emit_smoke)
        def solve(*args, **kwargs):
            emit(log, call="_equilibrate_in_process")
            return emit_smoke(*args, **kwargs)

        stack.enter_context(patch.object(sys.modules["__main__"].ThermoEngineSession,
                                         "_equilibrate_in_process", solve))
    else:
        log.with_suffix(".pid").write_text(str(os.getpid()))
        handler = sys.modules["__main__"]._handle

        @wraps(handler)
        def request(transport, kwargs, errlog):
            nonlocal data, replies
            if "request_kind" in kwargs:
                return handler(transport, kwargs, errlog)
            point = log.with_suffix(".point").read_text() if case.startswith("backend.") else (
                "smoke" if refusal_case(case) else "target")
            data = fixture(point)
            calls = data["calls"]
            if refusal_case(case):
                # Reverse two captured echoes. The real monotonicity check
                # refuses after three trials and cleans up their roots.
                i, j, k = [n for n, (method, _) in enumerate(calls) if method == "redox_state"][:3]
                calls[i], calls[j] = calls[j], calls[i]
                calls = calls[:k + 1] + [row for row in calls[:k] if row[0] == "get_list_of_phases_in_assemblage"]
            replies = iter(calls)
            return handler(transport, kwargs, errlog)

        stack.enter_context(patch.object(sys.modules["__main__"], "_handle", request))

    def serial(value):
        if isinstance(value, Vector):
            return value.source
        if isinstance(value, Pointer):
            return value.identity()
        if hasattr(value, "tolist"):
            return dict(type=type(value).__name__, dtype=str(value.dtype), shape=value.shape,
                        values=serial(value.tolist()))
        if isinstance(value, float) and not math.isfinite(value):
            return {"nonfinite": str(value)}
        if isinstance(value, list):
            return list(map(serial, value))
        if isinstance(value, dict):
            return {k: serial(v) for k, v in value.items()}
        if isinstance(value, tuple):
            return tuple(map(serial, value))
        return value

    def native(name, result, model_id=None):
        @wraps(result)
        def call(*args, **kwargs):
            emit(log, call=name, model=model_id, args=exact(serial(args)),
                 kwargs=exact(serial(kwargs)), smoke=smoke)
            value = result(*args, **kwargs)
            if not isinstance(value, NS):
                emit(log, **{name: exact(serial(value))})
            return value
        return call

    owners = count(1)

    class Pointer:
        def __init__(self, vector):
            self.owner = weakref.ref(vector)
            self.source = vector.source

        def identity(self):
            return dict(source=self.source, retained=self.owner() is not None)

        def __getitem__(self, index):
            emit(log, read=self.identity(), index=index)
            return self.owner().values[index]

    class Vector:
        def __init__(self, model_id, phase, kind, values=None):
            self.source = (model_id, phase, kind, next(owners))
            self.values = values

        def pointerToDouble(self):
            pointer = Pointer(self)
            emit(log, call="pointerToDouble", pointer=pointer.identity())
            return pointer

    def phase_state(model_id, key):
        phases = {}
        for phase, (temperature, pressure, components) in data["state"].items():
            source = (model_id, phase)
            vector = partial(Vector, *source)
            obj = NS(
                convertElementsToMoles_=native(
                    "convertElementsToMoles_", lambda pointer, v=vector: v("moles"), source),
                getChemicalPotentialFromMolesOfComponents_andT_andP_=native(
                    "getChemicalPotentialFromMolesOfComponents_andT_andP_",
                    lambda pointer, t, p, c=components, v=vector: v("mu", [x for _, x in c]), source),
                numberOfSolutionComponents=native("numberOfSolutionComponents", lambda c=components: len(c), source),
                componentAtIndex_=native("componentAtIndex_", lambda i, c=components: NS(phaseName=c[i][0]), source),
            )
            phases[phase] = NS(phaseClassInstance=obj, bulkCompositionInElements=vector("elements"))
        emit(log, state=exact(serial(data["state"])))
        lookup = NS(get=native("phasesInSystem.get", phases.get, model_id))
        return NS(phasesInSystem=lookup, T=temperature, P=pressure)

    def answer(name, model_id=None):
        def reply(*args, **kwargs):
            expected, value = next(replies)
            if name != expected:
                raise AssertionError(f"expected {expected}, got {name}")
            if name == "equilibrate_tp":
                first = not smoke and not log.with_suffix(".attempt").exists()
                if first:
                    log.with_suffix(".attempt").touch()
                if case == "backend.after_timeout_timeout" or (case == "backend.after_timeout_success" and first):
                    emit(log, stalled=model_id)
                    log.with_suffix(".stall").touch()
                    threading.Event().wait()
                if case == "backend.crash":
                    emit(log, exit=17)
                    os._exit(17)
                if case == "backend.exception" and first:
                    emit(log, error="ValueError", message="native equilibrium failed")
                    raise ValueError("native equilibrium failed")
                return [(status, t, p, model_id) for status, t, p in value]
            if name == "wt_to_mol_oxide":
                return convert(*args, **kwargs)
            return value
        return native(name, reply, model_id)

    class Phase:
        def __init__(self, model_id, name):
            self.source = (model_id, name)

        def __setattr__(self, key, value):
            if key == "operationParent":
                value = value.replace(f"-{os.getpid()}-", "-<pid>-")
                emit(log, assigned=self.source, operation=value)
            super().__setattr__(key, value)

        def decrementInstanceCountOfPhase(self):
            emit(log, call="decrementInstanceCountOfPhase", source=self.source,
                 operation=self.operationParent)

    @wraps(equilibrate.MELTSmodel)
    def construct(version="1.0.2"):
        number = next(numbers)
        palette = {name: NS(phaseClassInstance=Phase(number, name)) for name in data["phases"]}
        emit(log, constructed=number, palette=list(palette), smoke=smoke)
        return NS(melts=NS(dictionaryOfPhasesInSystem=palette,
                           valueForKey_=native("valueForKey_", partial(phase_state, number), number)),
                  **{name: answer(name, number) for name in (
                      "get_oxide_names", "set_bulk_composition", "equilibrate_tp",
                      "get_list_of_phases_in_assemblage", "get_mass_of_phase", "get_composition_of_phase",
                      "get_property_of_phase", "get_thermo_properties_of_phase_components",
                      "get_dictionary_of_affinities", "get_phase_names")})

    @wraps(model.Database)
    def database(database="Berman", liq_mod="v1.0", calib=True, phase_tuple=None):
        emit(log, endmembers=data["endmembers"], oxide_order=list(map(str, chem.OXIDE_ORDER)))
        liquid = NS(endmember_names=data["endmembers"], chem_potential=answer("chem_potential"),
                    gibbs_energy=answer("gibbs_energy"))

        def get_phase(symbol):
            nonlocal replies
            if symbol == "Liq":
                return liquid
            pure = fixture("forsterite")
            replies = iter(pure["calls"])
            emit(log, formula=pure["formula"])
            return NS(formula=pure["formula"], **{name: answer(name) for name, _ in pure["calls"]})

        return NS(get_phase=native("get_phase", get_phase), redox_state=answer("redox_state"))

    stack.enter_context(patch.object(model, "Database", native("Database", database)))
    stack.enter_context(patch.object(equilibrate, "MELTSmodel", native("MELTSmodel", construct)))
    convert = chem.wt_to_mol_oxide
    stack.enter_context(patch.object(chem, "wt_to_mol_oxide", wraps(convert)(answer("wt_to_mol_oxide"))))


def failure(exc):
    from engines.alphamelts import thermoengine as te

    result = dict(typed_cause=exact(getattr(exc, "cause", None)),
                  notes=list(getattr(exc, "__notes__", ())),
                  chained=type(exc.__cause__).__name__ if exc.__cause__ else None)
    if isinstance(exc, te.ThermoEngineOutOfDomainError):
        result.update(requested=exact(exc.requested), solved=exact(exc.solved))
    if isinstance(exc, (*te.DECLARED_THERMOENGINE_FAILURE_TYPES, ImportError)):
        disposition = te.thermoengine_failure_disposition_from_exception(exc)
        result.update(category=disposition.status, reason=disposition.reason_code)
    return result


def launch(runner, argv, options, case, log):
    code = argv.index("-c") + 1
    if argv[code + 3] == "1":
        case = "smoke"
        emit(log, probe=Path(argv[3]).name, options=exact(dict(timeout=options["startup_timeout_s"])))
    hook = f"from scripts.compare_thermoengine import install; install({case!r}, {str(log)!r}); "
    argv[code] = argv[code].replace("runpy.run_module", hook + "runpy.run_module")
    return runner(argv, **options)


def instrument(stack, log, case):
    from engines.alphamelts import thermoengine as te
    from openvapour.runner import process
    from scripts.compare_engine_routes import observe, without_vaporock
    from simulator import engine_pool
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    observe_warnings(stack, log)
    without_vaporock(stack)
    runner, decode = process.Runner, process.decode_line

    def received(*args):
        frame = decode(*args)
        if "failure" in frame:
            frame = dict(frame, failure=dict(frame["failure"]))
            frame["failure"]["traceback"] = frame["failure"]["traceback"].replace(str(ROOT), "<checkout>")
        emit(log, runner_frame=exact(frame))
        return frame

    stack.enter_context(patch.object(process, "decode_line", received))
    stack.enter_context(patch.object(process, "Runner",
                                     lambda argv, **kw: launch(runner, argv, kw, case, log)))
    factory = te.ThermoEngineTransport._new_worker

    def worker(transport, *, smoke=False):
        slot = factory(transport, smoke=smoke)
        if smoke:
            project = slot.project

            def projected(request, reply):
                payload = project(request, reply)
                emit(log, _equilibrate_in_process=exact(payload))
                return payload

            slot.project = projected
            return slot
        original = slot.start

        def started(**kwargs):
            if not case.startswith("backend.missing"):
                emit(log, call="start", startup_timeout=exact(slot.startup_timeout_s),
                     call_timeout=exact(slot.call_timeout_s), options=exact({}))
            instance = original(**kwargs)
            emit(log, start=transport.engine_version)
            return instance

        slot.start = started
        return slot

    stack.enter_context(patch.object(te.ThermoEngineTransport, "_new_worker", worker))
    slot_call = te.RunnerWorker.call

    @wraps(slot_call)
    def called(self, *args, **kwargs):
        process_before = self.process
        try:
            return slot_call(self, *args, **kwargs)
        except engine_pool.EngineWorkerDied:
            emit(log, reaped=process_before.returncode)
            raise

    stack.enter_context(patch.object(te.RunnerWorker, "call", called))
    observe(stack, te.RunnerWorker, "call", log, failure=failure)
    observed = te.RunnerWorker.call

    def selected(self, *args, **kwargs):
        method = observed if self.engine == "thermoengine" and self.diagnostic_log_path else slot_call
        return method(self, *args, **kwargs)

    stack.enter_context(patch.object(te.RunnerWorker, "call", selected))
    for name in ("initialize", "equilibrate"):
        observe(stack, ThermoEngineBackend, name, log, failure=failure)
    observe(stack, te.ThermoEngineTransport, "health_check", log)


def run(stack, log, case):
    from engines.alphamelts import thermoengine as te
    from scripts.compare_engine_routes import (
        battery_cell, melts_dispatch, observe, qualification_cell, timeout_clock,
    )
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.melt_backend.thermoengine import ThermoEngineBackend
    from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
    from openvapour.runner import process
    from simulator import engine_pool
    from simulator.melt_backend import runner_worker

    # A replayed call has no speed to measure. With a running clock a busy
    # machine turns any of them into a timeout at the 3 s call limit.
    timeout_clock(stack, log, te.THERMOENGINE_WARM_CALL_TIMEOUT_S, freeze=True)
    for module in (process, runner_worker):
        stack.enter_context(patch.object(module, "time", engine_pool.time))
    instrument(stack, log, case)
    qualification = case.startswith("qualification.")
    if qualification:
        observe(stack, engine_pool.WarmEngineWorker, "start", log)
        observe(stack, engine_pool.WarmEngineWorker, "call", log, failure=failure)
        qualification_cell(stack, log, case, instrument)
    target = fixture("smoke" if refusal_case(case) else "target")
    if qualification or case.startswith("battery."):
        pot = battery.BinaryPot("basalt", None, "ThermoEngine replay", target["wt"])
        return battery_cell(stack, "thermoengine", pot, target["temp"] + CELSIUS_TO_KELVIN_OFFSET,
                            target["oxygen"], qualification=qualification)
    if case == "compilation.pure":
        from simulator.battery import compilation_tier as tier

        stack.enter_context(patch.object(tier, "_BACKENDS", {}))
        row = fixture("forsterite")
        try:
            return tier.default_pure_phase(tier.Engine.THERMOENGINE, row["symbol"], row["temp"], row["pressure"])
        finally:
            if tier.Engine.THERMOENGINE in tier._BACKENDS:
                tier._BACKENDS[tier.Engine.THERMOENGINE].close()
    backend = ThermoEngineBackend()
    stack.callback(backend.close)
    try:
        backend.initialize({})
    except ImportError as exc:
        if not case.startswith("backend.missing"):
            raise
        return dict(error=type(exc).__name__, message=str(exc).replace(str(ROOT), "<checkout>"))
    backend.health_check()
    if case.startswith("provider."):
        return melts_dispatch(stack, log, backend, target)
    failures = (te.ThermoEngineTimeoutError, te.ThermoEngineNonFiniteField,
                te.ThermoEngineFO2OmittedError, te.ThermoEngineNotConvergedError)
    if case == "backend.crash":
        failures = (RuntimeError,)
    results = []
    for point in points(case):
        # Remote errors discard the process even when the backend stays available.
        log.with_suffix(".point").write_text(point)
        row = fixture(point)
        try:
            results.append(backend.equilibrate(row["temp"], composition_kg=row["wt"],
                                               pressure_bar=1.0, fO2_log=row["oxygen"]))
        except failures as exc:
            results.append(dict(error=type(exc).__name__, available=backend.is_available()))
    return results


def summarize(log, case, events, result):
    frames = [[i, e["runner_frame"]] for i, e in enumerate(events) if "runner_frame" in e]
    events[:] = [e for e in events if "runner_frame" not in e]
    starts = sum(e.get("call") == "equilibrate_tp" and not e["smoke"] for e in events)
    return dict(runner_frames=frames, native_starts=starts)


def normalize_library_failure(case, record):
    # The shared loader reported search locations. The private verifier names the pinned file.
    def diagnostic(message):
        if case == "backend.missing":
            message = message.replace("ThermoEngine Objective-C library", "ThermoEngine library")
            prefix, marker, path = message.partition("library could not be loaded from ")
            library, separator, error = path.partition(": ")
            return prefix + marker + Path(library).name + separator + error if marker else message
        prefix, marker, paths = message.partition("ThermoEngine dylibs missing: ")
        if not marker:
            return message
        files, guidance, _ = paths.partition(". Configure ")
        if guidance:
            missing = next(e["missing_artifact"] for e in record["events"] if "missing_artifact" in e)
            return prefix + marker + missing if missing in files.split(", ") else message
        return prefix + marker + Path(files).name

    for event in record["events"]:
        if "missing" in event:
            event["missing"] = Path(event["missing"]).name
        if event.get("raised") == "initialize" and event.get("error") == "ImportError":
            event["message"] = diagnostic(event["message"])
    for item in record["result"]["map"]:
        if item[0] == "message":
            item[1] = diagnostic(item[1])


def comparable_events(case, events):
    # The old loader ran in both processes. The private identity includes all libraries.
    for event in events:
        if "loaded" in event:
            continue
        if "probe" in event:
            event = dict(smoke_timeout=dict(event["options"]["map"])["timeout"])
        if event.get("raised") == "call" and event.get("chained") in ("NativeError", "RunnerTimeout"):
            event = dict(event, chained=None)
        # A dead child may surface EOF or a broken pipe depending on the transport.
        if case == "backend.crash" and event.get("error") == "EngineWorkerDied":
            event = dict(event, chained=None)
        yield event
