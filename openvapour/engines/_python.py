"""Launch a registered engine in its own Python with the pinned native libraries."""


def registered_python(engine, lock, registry):
    from openvapour.install.find import find_registered

    entry = find_registered(engine, lock.engines[engine].pin, registry=registry)
    return entry if entry is not None and entry.kind == "python" else None


def _python_command(lock, entry):
    from openvapour.install.find import engine_install_path

    exe = entry.executable
    prefix = []
    if "thermoengine" in lock.engines:
        lib = engine_install_path(lock, exe.parents[2], "thermoengine") / "lib"
        prefix = ["/usr/bin/env", f"DYLD_LIBRARY_PATH={lib}", f"DYLD_FALLBACK_LIBRARY_PATH={lib}"]
    return [*prefix, exe]


def start_python(engine, label, args, *, registry, diagnostic_log_path, watchdog_grace_s,
                 entry=None, **options):
    from openvapour.runner.failures import MissingProgram, StartupError
    from pathlib import Path
    from openvapour.install.verify import selected_lock
    from openvapour.runner.process import Runner

    lock = selected_lock(engine)
    try:
        if entry is None:
            entry = registered_python(engine, lock, registry)
        if entry is None:
            raise FileNotFoundError(f"{label} private Python is not registered")
    except ValueError as exc:
        error = StartupError(str(exc))
        error.stage = "startup"
        raise error from exc
    except OSError as exc:
        error = MissingProgram(str(exc))
        error.stage = "startup"
        raise error from exc
    # As in installer verification, run the invoking package even with an older venv.
    code = ("import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
            f"runpy.run_module('openvapour.engines.{engine}',run_name='__main__',alter_sys=True)")
    argv = [*_python_command(lock, entry),
            # ThermoEngine's sources warn whenever they are compiled, here at every start.
            "-IB", "-W", "ignore::SyntaxWarning", "-c", code,
            Path(__file__).resolve().parents[2], *args, diagnostic_log_path or ""]
    runner = Runner(argv, engine_version=entry.version, datafile_fingerprint=entry.datafile_fingerprint,
                    watchdog_grace_s=watchdog_grace_s if diagnostic_log_path else 0., **options)
    runner.registration = entry
    return runner
