"""Replay ThermoEngine native answers in the existing smoke and solve processes.

No shipped caller automatically retries a timed-out or crashed ThermoEngine
equilibrium. grid_pregrind.py --retry-failed explicitly reruns saved failures.
The freeze-gate retry is MAGEMin-only. after_timeout cases submit a new
request on the retained backend and observe worker replacement.
"""
import builtins
from contextlib import ExitStack
from functools import partial, wraps
from itertools import count
import json
import math
import multiprocessing
import os
from pathlib import Path
import subprocess
import threading
import weakref
from types import SimpleNamespace as NS
from unittest.mock import patch

from engines.alphamelts import thermoengine as te
from scripts.compare_engine_routes import (
    ROOT, battery_cell, emit, exact, observe, observe_warnings, timeout_clock,
)
from simulator import engine_local_config as local, engine_pool
from simulator.diagnostic_helpers import binary_pot_battery as battery
from simulator.melt_backend import vaporock
from simulator.melt_backend.thermoengine import ThermoEngineBackend
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET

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


def libraries(stack, log, case):
    load = local.ctypes.CDLL
    names = local.thermoengine_artifact_names(local.load_engine_lock())

    if case == "backend.missing_artifact":
        is_file = Path.is_file

        def present(self):
            if self.name == names[-1]:
                emit(log, missing_artifact=self.name)
                return False
            return is_file(self)

        stack.enter_context(patch.object(Path, "is_file", present))

    @wraps(load)
    def traced(name, *args, **kwargs):
        if Path(name).name in names:
            if case == "backend.missing":
                emit(log, missing=name)
                raise OSError("missing library")
            result = load(name, *args, **kwargs)
            emit(log, loaded=name)
            return result
        return load(name, *args, **kwargs)

    stack.enter_context(patch.object(local, "ctypes", NS(CDLL=traced)))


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


def install(case, log):
    stack = ExitStack()
    libraries(stack, log, case)
    original = builtins.__import__

    # Intercept only after production's own from-import has completed.
    @wraps(original)
    def imported(name, globals=None, locals=None, fromlist=(), level=0):
        module = original(name, globals, locals, fromlist, level)
        if name == "thermoengine" and globals is vars(te) and fromlist:
            builtins.__import__ = original
            replay(stack, case, log, module)
        return module

    builtins.__import__ = imported


def replay(stack, case, log, module):
    chem, equilibrate, model = module.chem, module.equilibrate, module.model
    observe_warnings(stack, log)
    smoke = case == "smoke"
    numbers = count(1)
    data = fixture("smoke" if smoke else "basalt")
    replies = iter(data["calls"])
    if smoke:
        observe(stack, te.ThermoEngineTransport, "_equilibrate_in_process", log)
    else:
        log.with_suffix(".pid").write_text(str(os.getpid()))
        handler = te._handle_thermoengine_request

        @wraps(handler)
        def request(transport, kwargs, errlog):
            nonlocal data, replies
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

        stack.enter_context(patch.object(te, "_handle_thermoengine_request", request))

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
                if case == "backend.crash" and multiprocessing.parent_process():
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


def bootstrap(model_name, activity_converter, *, case, log):
    install(case, log)
    emit(log, bootstrap=model_name)
    return te._bootstrap_thermoengine_worker(model_name, activity_converter)


def failure(exc):
    result = dict(typed_cause=exact(getattr(exc, "cause", None)),
                  notes=list(getattr(exc, "__notes__", ())),
                  chained=type(exc.__cause__).__name__ if exc.__cause__ else None)
    if isinstance(exc, te.ThermoEngineOutOfDomainError):
        result.update(requested=exact(exc.requested), solved=exact(exc.solved))
    if isinstance(exc, (*te.DECLARED_THERMOENGINE_FAILURE_TYPES, ImportError)):
        disposition = te.thermoengine_failure_disposition_from_exception(exc)
        result.update(category=disposition.status, reason=disposition.reason_code)
    return result


def instrument(stack, log, case):
    libraries(stack, log, case)
    observe_warnings(stack, log)

    # Exercise the real Antoine fallback without starting a second engine.
    def unavailable(name, package=None):
        raise ImportError(name)

    stack.enter_context(patch.object(vaporock, "importlib", NS(import_module=unavailable)))
    stack.enter_context(patch.object(te, "_bootstrap_thermoengine_worker",
                                     partial(bootstrap, case=case, log=log)))

    @wraps(subprocess.run)
    def probe(argv, **kwargs):
        emit(log, probe=Path(argv[0]).name, options=exact(kwargs))
        prefix = ("from scripts.compare_thermoengine import install, Path\n"
                  f"install('smoke', Path({str(log)!r}))\n")
        return subprocess.run([*argv[:2], prefix + argv[2]], **kwargs)

    process = NS(**vars(subprocess))
    process.run = probe
    stack.enter_context(patch.object(te, "subprocess", process))
    for name in ("initialize", "equilibrate"):
        observe(stack, ThermoEngineBackend, name, log, failure=failure)
    observe(stack, te.ThermoEngineTransport, "health_check", log)
    observe(stack, engine_pool.WarmEngineWorker, "start", log)
    observe(stack, engine_pool.WarmEngineWorker, "call", log, failure=failure)


def cell_bootstrap(engine, engine_settings=None, *, case, log):
    # The isolated cell opens its own backend and spawns its own solve worker.
    instrument(ExitStack(), log, case)
    resource, identity = battery._bootstrap_isolated_cell_engine(engine, engine_settings)
    emit(log, nested_ready=resource.handle.available)
    return resource, identity


def close_qualification_workers():
    launches = [cell._worker._launch_owner for cell in battery._ISOLATED_CELL_WORKERS.values()]
    battery._close_isolated_cell_workers()
    for launch in launches:
        if launch is not None and not launch.finished.wait(60):
            raise TimeoutError("qualification worker was not reaped")


def run(stack, log, case):
    instrument(stack, log, case)
    qualification = case.startswith("qualification.")
    if qualification:
        observe(stack, battery._IsolatedCellWorker, "request", log)
        stack.enter_context(patch.object(battery, "_ISOLATED_CELL_WORKERS", {}))
        stack.callback(close_qualification_workers)
        stack.enter_context(patch.object(battery, "_bootstrap_isolated_cell_engine",
                                         partial(cell_bootstrap, case=case, log=log)))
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
    if case.startswith("backend.after_timeout") or case in ("backend.crash", "backend.exception"):
        worker = backend.transport._worker
        timeout_clock(stack, log, worker.call_timeout_s, freeze=True)
        if case == "backend.crash":
            launch = worker._launch_owner
            send = worker.connection.send

            def sent(obj):
                send(obj)
                if not launch.finished.wait(60):
                    raise AssertionError("crashed worker was not reaped")
                emit(log, reaped=launch.process.exitcode)

            stack.enter_context(patch.object(worker.connection, "send", sent))
    if case.startswith("provider."):
        from engines.alphamelts.provider import AlphaMELTSProvider
        from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
        from simulator.chemistry.kernel.dto import ProviderAccountView

        provider = AlphaMELTSProvider(backend)
        observe(stack, provider, "dispatch", log)
        _, mol = battery.composition_kg_and_mol(target["wt"])
        return provider.dispatch(IntentRequest(
            ChemistryIntent.SILICATE_EQUILIBRIUM, ProviderAccountView({provider.DECLARED_ACCOUNT: mol}, {}),
            target["temp"], 1.0, target["oxygen"]))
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
    if case.startswith("qualification."):
        # The cell can silently reopen an unavailable handle on its first request.
        if [e["nested_ready"] for e in events if "nested_ready" in e] != [True]:
            raise RuntimeError("qualification ThermoEngine bootstrap failed")
        # A slow machine can cut the cell off; that is no record of the route.
        if (any(e.get("raised") == "request" for e in events)
                or result.refusal_reason == battery.REFUSAL_TIMEOUT):
            raise RuntimeError("qualification cell was cut off")
    return dict(native_starts=sum(e.get("call") == "equilibrate_tp" and not e["smoke"] for e in events))
