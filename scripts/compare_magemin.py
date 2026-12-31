"""MAGEMin replay for compare_engine_routes."""
from contextlib import ExitStack, contextmanager
import fcntl
from functools import partial, wraps
import json
import multiprocessing
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

from openvapour.engines import magemin as native_magemin
from simulator import reduced_real_determinism as determinism
from simulator.melt_backend import liquidus, magemin
from simulator.diagnostic_helpers import binary_pot_battery as battery
from simulator.evaporation import EvaporationFluxRefusal
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
from engines.magemin import provider as provider_module
from tests.chemistry.support import _build_sim, _load_yaml
from tests.magemin_test_support import close_test_owned_magemin_backend
from scripts.compare_engine_routes import ROOT, battery_cell, emit, exact, native_os, observe, observe_warnings

FIXTURES = ROOT / "tests/fixtures/magemin"
MARE = "mare_1200_corrected"
OTHER_CAPTURES = ("mare_1500_liquid", "basalt_1150_partly_molten")
BATTERY = ("bypass", "empty", *OTHER_CAPTURES, "permission", "crash", "refusal")
GATE = ("success", "invalid", "refusal", "crash", "timeout_success", "timeout_twice")
CASES = (("battery", BATTERY), ("gate", GATE))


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
    local_os = native_os()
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
    stack.enter_context(patch.object(native_magemin, "os", local_os))
    stack.enter_context(patch.object(native_magemin, "subprocess", process))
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
    observe_warnings(stack, log)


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


def slot_free(log):
    for lock in log.parent.glob("slot.*"):
        with lock.open() as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
    return True


def prepare(stack, case, log):
    install(stack, case, log)
    stack.enter_context(patch.object(magemin, "_MAGEMIN_ENGINE_VERSION_CACHE", {}))
    if magemin.MAGEMinBackend()._resolve_binary_path() is None:
        # A readable identity lets the real gate memo verify its producer.
        stack.enter_context(patch.object(magemin.MAGEMinBackend, "_resolve_binary_path",
                                         lambda self: FIXTURES / "version.json"))
    stack.enter_context(patch.object(magemin, "_bootstrap_magemin_subprocess_worker",
                                     partial(bootstrap, case=case, log=log)))


def run(stack, log, case):
    for name in ("initialize", "equilibrate", "_call_magemin"):
        observe(stack, magemin.MAGEMinBackend, name, log)
    if case.startswith("gate."):
        result = gate(stack, log, case)
    else:
        data = capture(case)
        pot = (binary_pot() if case == "battery.refusal" else
               battery.BinaryPot(data["case"], None, "MAGEMin replay", data["wt"]))
        result = battery_cell(stack, "magemin", pot, data["temperature_C"] + CELSIUS_TO_KELVIN_OFFSET,
                              data["fO2_log"])
    return result


def summarize(log, case, events, result):
    directories = [Path(e.pop("cwd")) for e in events if "cwd" in e]
    starts = sum(e.get("call") == "native" and e["error"] != "PermissionError" for e in events)
    cleanup = dict(slot_free=slot_free(log), cwd_gone=not any(d.exists() for d in directories))
    return dict(native_starts=starts, **cleanup)
