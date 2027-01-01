"""Replay alphaMELTS at Popen and PetThermoTools inside each spawned solve.

The automatic watchdog retry belongs to the simulator freeze gate, which no
longer calls this engine. after_timeout submits a second request on the same
backend. Dry runs report H2O activity zero. Use the measured logfO2
for matched requests on buffer and Python routes (neither passes the
absolute scalar to the native solve). The incomplete cooling case calls
the provider directly.
"""
from contextlib import ExitStack
from functools import partial, wraps
from importlib import metadata
import json
import multiprocessing
from multiprocessing.connection import Connection, wait
from pathlib import Path
import select
import selectors
import signal
import subprocess
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch

from openvapour.engines import alphamelts as native
from scripts.compare_engine_routes import (
    ROOT, NATIVE_ENV, native_os, battery_cell, emit, exact, melts_dispatch, observe, observe_warnings,
    qualification_cell, without_vaporock,
)
from openvapour.install import find
from simulator import engine_local_config as local, engine_pool
from simulator.diagnostic_helpers import binary_pot_battery as battery
from simulator.melt_backend import alphamelts as am
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET

DECOMPRESSION_WARNING = (
    "Adding small amounts of H2O may improve the ability of MELTS to accurately reproduce the "
    "saturation of oxide minerals. Additionally, sufficient H2O is required in the model for "
    "MELTS to predict the crystallisation of apatite, rather than whitlockite."
)
PET_VERSION = "0.4.5"  # Captured package __version__.
FIXTURES = ROOT / "tests/fixtures/alphamelts"
CASES = (
    ("battery", ("bypass", "empty", "segv", "kill")),
    ("qualification", ("success", "exit")),
    ("provider", ("success", "incomplete")),
    ("volatility", ("success",)),
    ("backend", ("base", "buffer", "mare", "hot", "solid", "nonconverged", "absent", "liquidus",
                 "missing_table", "number", "exit", "segv", "abort", "missing_binary",
                 "banner", "clamp", "after_timeout_success", "after_timeout_timeout")),
    ("pet", ("base", "buffer", "mare", "hot", "solid", "clamp", "exception", "timeout", "missing",
             "provider", "liquidus", "fallback_liquidus", "decompression", "shutdown")),
)


def fixture(case):
    name = case.split(".")[1]
    if case.startswith("qualification."):
        name = "cell"
    elif case == "provider.incomplete":
        name = "cooling"
    elif case == "backend.liquidus":
        name = "liquidus"
    elif case == "pet.exception":
        name = "solid2"
    elif name not in ("buffer", "mare", "hot", "solid"):
        name = "base"
    return json.loads((FIXTURES / f"{name}.json").read_text())


def reply(case):
    row = fixture(case)
    tables = row["tables"]
    if case.endswith(".exit"):
        return 1, "", "solve failed", {}
    if case.endswith(".kill"):
        return -signal.SIGKILL, "", "SIGKILL", {}
    if case.endswith((".segv", ".abort")):
        code = signal.SIGSEGV if case.endswith(".segv") else signal.SIGABRT
        return -code, "", code.name, {}
    if case.endswith(".missing_table"):
        del tables["System_main_tbl.txt"]
    if case.endswith(".number"):
        key = "System_main_tbl.txt"
        lines = tables[key].splitlines(keepends=True)
        i = next(i for i, line in enumerate(lines) if "Temperature" in line.split())
        token = lines[i + 1].split()[lines[i].split().index("Temperature")]
        tables[key] = tables[key].replace(token, "unreadable", 1)
    if case.endswith(".banner"):
        for stream in ("stdout", "stderr"):
            row[stream] = row[stream].replace("<> Stable", "<> Unknown")
    if case.endswith(".nonconverged"):
        row["stderr"] += "\nQuadratic convergence failure. Aborting.\n"
    return row["exit"], row["stdout"], row["stderr"], tables


# The child echoes the delivered input and blocks until cleanup. On cooling
# it publishes one completed row before rejecting the continuation.
SCRIPT = """
import json, sys, time
from pathlib import Path
if sys.argv[1] == 'timeout':
    print(json.dumps(sys.stdin.read()), flush=True)
    print('stalled', file=sys.stderr, flush=True)
else:
    row = json.loads(Path(sys.argv[1]).read_text())
    # Corrupt only the carried enthalpy. The new temperature row stays valid.
    key = 'System_main_tbl.txt'
    lines = row['continuation'][key].splitlines(keepends=True)
    header = next(line.split() for line in lines if line.startswith('index '))
    carried = [i for i, line in enumerate(lines) if line.split() and line.split()[0].isdigit()][-2]
    token = lines[carried].split()[header.index('H')]
    lines[carried] = lines[carried].replace(token, 'nan', 1)
    row['continuation'][key] = ''.join(lines)
    with open(sys.argv[2], 'a') as menu:
        for count, tables in ((0, None), (2, None), (3, row['tables']), (3, row['continuation'])):
            commands = ''.join(sys.stdin.readline() for _ in range(count))
            prompt = 'Your choice:'
            if tables:
                for name, text in tables.items():
                    Path(name).write_text(text)
                prompt = 'Successful return from alphamelts ' + prompt
            print(json.dumps(dict(menu=commands, prompt=prompt)), file=menu, flush=True)
            print(prompt, flush=True)
time.sleep(120)
"""


def scripted(stack, log, args, kwargs, timeout_case, clock, local_os):
    mode = "timeout" if timeout_case else str(FIXTURES / "cooling.json")
    proc = subprocess.Popen([sys.executable, "-c", SCRIPT, mode, str(log)], **kwargs)
    real_wait, kill = proc.wait, proc.kill
    stack.callback(real_wait, timeout=60)
    stack.callback(kill)
    missed = False

    def reap(timeout=None):
        nonlocal missed
        emit(log, wait=exact(timeout))
        if timeout_case and not missed:
            missed = True
            clock.now += timeout
            raise subprocess.TimeoutExpired(args, timeout)
        # Synchronize the OS exit outside the virtual wait budget.
        try:
            real_wait(timeout=60)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("scripted launcher failed to exit") from exc
        status = real_wait(timeout=timeout)
        emit(log, exit=status)
        return status

    proc.wait = reap
    if not timeout_case:
        class BoundedSelector(selectors.DefaultSelector):
            def select(self, timeout=None):
                ready = super().select(min(timeout, 60))
                if not ready:
                    raise RuntimeError("cooling handshake expired")
                return ready

        stack.enter_context(patch.object(am, "selectors", NS(
            DefaultSelector=BoundedSelector, EVENT_READ=selectors.EVENT_READ)))
        return proc

    # Keep the launcher pending until the retry. Deliver the final launcher
    # signal to the real stalled process, then wait for its exit out of band.
    def group(pid, sig):
        emit(log, group_signal=int(sig))
        if pid != proc.pid:
            raise RuntimeError("unexpected process group")

    def launcher():
        emit(log, launcher_signal=int(signal.SIGKILL))
        if missed:
            kill()

    def communicate(input=None, timeout=None):
        if input is not None:
            proc.stdin.write(input)
            proc.stdin.close()
            if not select.select([proc.stdout], [], [], 60)[0]:
                raise RuntimeError("launcher handshake expired")
            delivered = json.loads(proc.stdout.readline())
            emit(log, input=delivered, timeout=exact(timeout), error="TimeoutExpired")
            clock.now += timeout
            raise subprocess.TimeoutExpired(args, timeout)
        if not select.select([proc.stderr], [], [], 60)[0]:
            raise RuntimeError("launcher drain expired")
        stderr = proc.stderr.readline()
        emit(log, cleanup_timeout=exact(timeout), stdout="", stderr=stderr)
        return "", stderr

    local_os.killpg = group
    proc.kill = launcher
    proc.communicate = communicate
    return proc


def executable(stack, log, case):
    starts = 0
    local_os = native_os()
    stack.enter_context(patch.object(am, "os", local_os))
    stack.enter_context(patch.object(native, "os", local_os))
    if case == "backend.absent":
        selected = local.find_alphamelts_binary()
        exists = Path.exists

        def present(self):
            if self == selected or self.name in (*find._ALPHAMELTS_BINARY_NAMES, "run_alphamelts.command"):
                return False
            return exists(self)

        stack.enter_context(patch.object(Path, "exists", present))
    clock = NS(now=0.)
    clock.monotonic = lambda: clock.now
    stack.enter_context(patch.object(am, "time", clock))
    stack.enter_context(patch.object(native, "time", clock))

    read = Path.read_text

    @wraps(read)
    def table(self, *args, **kwargs):
        text = read(self, *args, **kwargs)
        if self.name.endswith("_tbl.txt"):
            emit(log, table=self.name, text=text)
        return text

    stack.enter_context(patch.object(Path, "read_text", table))

    @wraps(subprocess.Popen)
    def launch(args, **kwargs):
        nonlocal starts
        cwd = Path(kwargs["cwd"] or ".")
        probe = "--version" in args
        if not probe:
            starts += 1
        env = kwargs["env"]
        delta = None if env is None else {k: env.get(k) for k in sorted(env.keys() | NATIVE_ENV.keys())
                                          if env.get(k) != NATIVE_ENV.get(k)}
        argv = [arg.replace(str(ROOT), "<checkout>") for arg in args]
        role = "inherited" if not kwargs["cwd"] else "input" if (cwd / "input.melts").is_file() else "other"
        emit(log, call="native", argv=argv, cwd=role, env=delta,
             options=exact({k: v for k, v in kwargs.items() if k not in ("env", "cwd")}),
             files={} if probe else {p.name: p.read_bytes().decode() for p in sorted(cwd.iterdir())})
        if case == "backend.absent" or (case.endswith(".missing_binary") and not probe):
            emit(log, error="FileNotFoundError")
            raise FileNotFoundError("alphaMELTS")
        timeout = "after_timeout" in case and (starts == 1 or case.endswith("_timeout"))
        if not probe and (timeout or case.endswith(".incomplete")):
            return scripted(stack, log, args, kwargs, timeout, clock, local_os)

        if probe:
            banner = next(line for line in fixture("backend.base")["stdout"].splitlines()
                          if line.startswith("*** alphaMELTS"))
            status, stdout, stderr, tables = 0, banner, "", {}
        else:
            status, stdout, stderr, tables = reply(case)

        def communicate(input=None, timeout=None):
            for name, content in tables.items():
                (cwd / name).write_bytes(content.encode())
            emit(log, input=input, timeout=exact(timeout), exit=status, stdout=stdout,
                 stderr=stderr, tables=tables)
            return stdout, stderr

        return NS(communicate=communicate, poll=lambda: status, wait=lambda timeout=None: status,
                  returncode=status)

    stack.enter_context(patch.object(native, "subprocess", NS(**{**vars(subprocess), "Popen": launch})))


def payload(message):
    import pandas as pd

    def serialize(value):
        if isinstance(value, pd.DataFrame):
            def axis(index):
                return (type(index).__name__, str(index.dtype), index.names, index.tolist())

            return dict(frame=type(value).__name__, columns=axis(value.columns),
                        index=axis(value.index), dtypes=list(map(str, value.dtypes)),
                        rows=list(value.itertuples(index=False, name=None)))
        if isinstance(value, dict):
            return {k: serialize(v) for k, v in value.items()}
        if isinstance(value, tuple):
            return tuple(map(serialize, value))
        return value

    # Remote error's fourth element is the checkout-dependent traceback.
    return exact(serialize(message[:3] if message[0] == "error" else message))


def pet_imports(stack, log, case, child=False, solve=None):
    upper = case == "pet.provider"

    def loader(owner, code):
        emit(log, call="MELTSdynamic", code=code, owner=owner)
        return code

    def unavailable(*args, **kwargs):
        emit(log, capability=exact((args, kwargs)))
        if case == "pet.decompression":
            raise Warning(DECOMPRESSION_WARNING)
        raise ValueError("native operation failed")

    def find_liq(q, index, *, Model=None, P_bar=None, T_initial_C=None, comp=None,
                 fO2_buffer=None, fO2_offset=None, Affinity=False):
        unavailable(q, index, Model=Model, P_bar=P_bar, T_initial_C=T_initial_C, comp=comp,
                    fO2_buffer=fO2_buffer, fO2_offset=fO2_offset, Affinity=Affinity)

    module = NS(__version__=PET_VERSION, equilibrate_MELTS=solve, findLiq=find_liq,
                isothermal_decompression=unavailable)
    if case != "pet.fallback_liquidus":
        module.findLiq_MELTS = unavailable
    loaders = {owner: partial(loader, owner) for owner in ("package", "meltsdynamic")}
    if upper:
        module.MELTSdynamic = loaders["package"]
    if not child:
        preload = am.AlphaMELTSBackend._preload_petthermotools_payload

        @wraps(preload)
        def preloaded(self, module):
            preload(self, module)
            selected = next(owner for owner, fn in loaders.items() if self._pet_melts is fn)
            emit(log, preload=selected, available=self._pet_payload_preloaded)

        stack.enter_context(patch.object(am.AlphaMELTSBackend, "_preload_petthermotools_payload", preloaded))

    def imported(name, package=None):
        emit(log, imported=name, in_child=child)
        if name == "meltsdynamic":
            if case == "pet.missing":
                raise ImportError(name)
            return NS(MELTSdynamic=loaders["meltsdynamic"])
        if name == ("PetThermoTools" if upper else "petthermotools"):
            return module
        raise ImportError(name)

    def version(distribution_name):
        emit(log, metadata_lookup=distribution_name)
        return metadata.version(distribution_name)

    observed = NS(version=version, PackageNotFoundError=metadata.PackageNotFoundError)
    stack.enter_context(patch.object(am, "importlib", NS(import_module=imported, metadata=observed)))


def pet_worker(connection, operation, model_code, args, kwargs, *, case, log, stalled):
    import pandas as pd

    emit(log, child=operation, model=model_code, args=exact(args), kwargs=exact(kwargs))

    def solve(Model=None, P_bar=None, T_C=None, comp=None, fO2_buffer=None, fO2_offset=None,
              Suppress=None, Suppress_except=None, trail=None, melts=None):
        emit(log, call="equilibrate_MELTS", inputs=exact(dict(
            Model=Model, P_bar=P_bar, T_C=T_C, comp=comp, fO2_buffer=fO2_buffer,
            fO2_offset=fO2_offset, Suppress=Suppress, Suppress_except=Suppress_except,
            trail=trail, melts=melts)))
        if case == "pet.exception":
            kind, message = fixture(case)["raised"]
            emit(log, native_error=kind, detail=message)
            raise TypeError(message)
        if case == "pet.timeout":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            stalled.set()
            signal.pause()

        def restore(obj):
            if "special" in obj:
                return float(obj["special"])
            if "frame" in obj:
                frame = pd.DataFrame(**obj["frame"])
                return frame.astype(dict(zip(frame.columns, obj["types"], strict=True)))
            return obj

        return tuple(json.loads(json.dumps(fixture(case)["ptt"]), object_hook=restore))

    send = connection.send

    def sent(obj):
        emit(log, sent=payload(obj))
        send(obj)

    with ExitStack() as stack:
        pet_imports(stack, log, case, True, solve)
        connection.send = sent
        am._run_petthermotools_worker(connection, operation, model_code, args, kwargs)
        if case == "pet.shutdown":
            signal.pause()


def pet(stack, log, case):
    pet_imports(stack, log, case)
    context = multiprocessing.get_context("spawn")
    stalled = context.Event()
    worker = partial(pet_worker, case=case, log=log, stalled=stalled)
    stack.enter_context(patch.object(am, "_run_petthermotools_worker", worker))
    poll, recv = Connection.poll, Connection.recv
    process = context.Process

    def deadline(self, timeout=0.0):
        # Virtual time stays at zero until a reply or a native stall.
        if case == "pet.timeout":
            if not stalled.wait(60):
                raise RuntimeError("PetThermoTools double never stalled")
            elapsed = timeout
        else:
            if not poll(self, 60):
                raise RuntimeError("PetThermoTools double did not answer")
            elapsed = 0.
        ready = poll(self, timeout - elapsed)
        emit(log, poll_timeout=exact(timeout), elapsed=exact(elapsed), ready=ready)
        return ready

    def received(self):
        message = recv(self)
        emit(log, native_reply=payload(message))
        return message

    def lifecycle(name):
        original = getattr(process, name)

        @wraps(original)
        def call(self, *args, **kwargs):
            emit(log, lifecycle=name, args=exact(args), kwargs=exact(kwargs))
            result = original(self, *args, **kwargs)
            if name == "join":
                # Let production close and join first. Only ordinary interpreter
                # teardown gets extra wall time outside the virtual clock.
                if case not in ("pet.timeout", "pet.shutdown") and self.is_alive():
                    original(self, timeout=60)
                    if self.is_alive():
                        raise RuntimeError("PetThermoTools child did not exit")
                emit(log, child_exit=self.exitcode)
            elif name == "kill" or (name == "terminate" and case == "pet.shutdown"):
                if not wait([self.sentinel], 60):
                    raise RuntimeError("PetThermoTools child survived signal")
            return result
        return call

    for name in ("join", "terminate", "kill"):
        stack.enter_context(patch.object(process, name, lifecycle(name)))
    stack.enter_context(patch.object(Connection, "poll", deadline))
    stack.enter_context(patch.object(Connection, "recv", received))


def failure(exc):
    return dict(reason=getattr(exc, "backend_failure_reason_code", None),
                category=getattr(exc, "backend_failure_category", None),
                external=getattr(exc, "exception_class", None),
                notes=list(getattr(exc, "__notes__", ())),
                chained=type(exc.__cause__).__name__ if exc.__cause__ else None)


def instrument(stack, log, case):
    stack.enter_context(patch.object(local, "_WARNING_REPEAT_COUNTS", {}))
    stack.enter_context(patch.object(am, "_regolith_diagnostics_root", lambda: log.parent))
    without_vaporock(stack)
    if case.startswith("pet."):
        # Keep pandas loaded across temporary native imports and IPC unpickling.
        __import__("pandas")
        pet(stack, log, case)
    else:
        executable(stack, log, case)
    observe_warnings(stack, log)
    for name in ("initialize", "equilibrate", "gate_cooling_path", "find_liquidus_solidus",
                 "decompression_path", "get_engine_version"):
        observe(stack, am.AlphaMELTSBackend, name, log, failure=failure)


def run(stack, log, case):
    instrument(stack, log, case)
    row = fixture(case)
    wt, temp = row["wt"], row["temp"]
    if case.startswith(("battery.", "qualification.")):
        qualification = case.startswith("qualification.")
        if qualification:
            observe(stack, engine_pool.WarmEngineWorker, "start", log)
            observe(stack, engine_pool.WarmEngineWorker, "call", log, failure=failure)
            qualification_cell(stack, log, case, instrument)
        if case.endswith((".refusal", ".refusal_warm")):
            wt = {"CaO": 40., "SiO2": 60.}
        pot = battery.BinaryPot("basalt", None, "alphaMELTS replay", wt)

        def cell():
            return battery_cell(stack, "alphamelts", pot, temp + CELSIUS_TO_KELVIN_OFFSET,
                                -8., qualification=qualification)

        return [cell(), cell()] if case in ("battery.segv", "battery.kill") else cell()
    if case.startswith("volatility."):
        from simulator.diagnostic_helpers.alphamelts_volatility import alphamelts_equilibrium_activity_source
        return alphamelts_equilibrium_activity_source(
            temperature_C=temp, pressure_bar=1., composition_wt_pct=wt, fO2_log=-8.)

    backend = am.AlphaMELTSBackend()
    stack.callback(backend.close)
    python = case.startswith("pet.")
    oxygen = row.get("oxygen", -8.)
    if python and case not in ("pet.clamp", "pet.exception", "pet.timeout", "pet.missing"):
        oxygen = row["pet_oxygen"]
    config = dict(mode="python_api" if python else "subprocess")
    if case.endswith(".buffer"):
        config.update(fO2_buffer="QFM", fO2_offset=-1.)
    try:
        if not backend.initialize(config):
            raise RuntimeError("alphaMELTS unavailable")
        if case.endswith(".liquidus") or case == "pet.fallback_liquidus":
            return backend.find_liquidus_solidus(composition_kg=wt, pressure_bar=1., fO2_log=oxygen)
        if case == "pet.decompression":
            return backend.decompression_path(temp, 10., 1., 1., composition_kg=wt, fO2_log=oxygen)
        if case.startswith("provider.") or case == "pet.provider":
            return melts_dispatch(stack, log, backend, dict(row, oxygen=oxygen),
                                  cooling=case.endswith(".incomplete"))
        # Repeat a Python solve on the same backend to expose worker reuse.
        repeat = "after_timeout" in case or case == "pet.base"
        return [backend.equilibrate(temp, composition_kg=wt, pressure_bar=1.,
                                    fO2_log=-7. if case == "backend.clamp" else oxygen,
                                    subprocess_run_mode="isothermal")
                for _ in range(2 if repeat else 1)]
    except (am.AlphaMELTSSubprocessContractError, am._PetThermoToolsExternalCallFailure, ImportError) as exc:
        result = dict(error=type(exc).__name__, available=backend.is_available(), **failure(exc))
        if isinstance(exc, am._PetThermoToolsExternalCallFailure):
            result["detail"] = exc.message
        return result


def summarize(log, case, events, result):
    # Normalize recorded diagnostics only, after the cache and callers saw them.
    for event in events:
        for field in ("equilibrate", "_call_cached_backend_equilibrate"):
            reply = event.get(field)
            if not reply or "diagnostics" not in reply:
                continue
            details = dict(reply["diagnostics"]["map"]).get("subprocess_failure")
            if details:
                fields = dict(details["map"])
                fields.pop("pid", None)
                if "command" in fields:
                    fields["command"] = [arg.replace(str(ROOT), "<checkout>") for arg in fields["command"]]
                if "melts_path" in fields:
                    retained = Path(fields["melts_path"])
                    fields["melts_path"] = str(retained.relative_to(log.parent))
                    reply["retained"] = exact(retained.read_bytes())
                details["map"] = list(map(list, fields.items()))
    if "after_timeout" in case or case in ("backend.segv", "backend.abort"):
        for eq, event in zip(result, (e for e in events if "equilibrate" in e), strict=True):
            if "subprocess_failure" in eq.diagnostics:
                failure = eq.diagnostics["subprocess_failure"]
                failure.pop("pid", None)
                recorded = dict(event["equilibrate"]["diagnostics"]["map"])["subprocess_failure"]
                for name, value in recorded["map"]:
                    if name in ("melts_path", "command"):
                        failure[name] = value
    return dict(native_starts=sum(
        "child" in e or
        (e.get("call") == "native" and "--version" not in e["argv"]) for e in events))
