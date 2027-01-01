"""One request per process. Reusing MELTS after a colder solve changes the result."""

from dataclasses import dataclass
from functools import wraps
from importlib import import_module
from pathlib import Path

from openvapour.runner.failures import ProtocolError
from openvapour.runner.messages import evidence_number, ready


@dataclass(frozen=True)
class Runtime:
    version: str
    operations: tuple[str, ...]
    package: Path
    loader: Path
    registration: object


def runtime():
    from ._python import registered_python
    from openvapour.install.find import engine_install_path
    from openvapour.install.verify import _package, alphamelts_py_directory, selected_lock

    lock = selected_lock("petthermotools")
    entry = registered_python("petthermotools", lock, None)
    if entry is None:
        return None
    target = entry.executable.parents[2]
    src = engine_install_path(lock, target, "petthermotools")
    package = _package(src, lock.engines["petthermotools"])
    library = alphamelts_py_directory(target)
    operations, version = entry.version.partition(" api=")[2].split()
    return Runtime(version, tuple(operations.split(",")), package / "__init__.py",
                   library / "meltsdynamic.py", entry)


def start(entry, timeout_s, deadline):
    from ._python import start_python

    return start_python("petthermotools", "PetThermoTools", [], registry=None, entry=entry,
                        startup_timeout_s=timeout_s, call_timeout_s=timeout_s,
                        deadline=deadline, diagnostic_log_path=None, watchdog_grace_s=0.)


@dataclass(frozen=True)
class Table:
    columns: list
    index: list
    rows: list

    def record(self, index):
        return dict(zip(self.columns, self.rows[index], strict=True))


def _plain(value):
    # Only raw output (including labels and liquidus metadata) allows tags and booleans.
    if hasattr(value, "itertuples"):
        rows = [list(row) for row in value.itertuples(index=False, name=None)]
        if not len(value.columns):
            rows = [[] for _ in value.index]
        return {"table": _plain(dict(columns=list(value.columns), index=list(value.index), rows=rows))}
    if isinstance(value, dict):
        return {"mapping": [[_plain(key), _plain(item)] for key, item in value.items()]}
    if isinstance(value, tuple):
        return {"tuple": [_plain(item) for item in value]}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if hasattr(value, "tolist"):
        return _plain(value.tolist())
    if value is None or isinstance(value, (str, bool)):
        return value
    return evidence_number(value)


def unpack(value):
    if isinstance(value, list):
        return [unpack(item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.keys() == {"nonfinite"}:
        return float(value["nonfinite"])
    if value.keys() == {"tuple"}:
        return tuple(unpack(value["tuple"]))
    if value.keys() == {"table"}:
        return Table(**unpack(value["table"]))
    return {unpack(key): unpack(item) for key, item in value["mapping"]}


class ExternalCallFailure(Exception):
    pass


class RemoteInterrupt(Exception):
    def __init__(self, exc):
        super().__init__(str(exc))
        self.code = type(exc).__name__


def _solve(module, loader, request):
    from openvapour.install.verify import PETTHERMOTOOLS_OPERATIONS

    if request.keys() != {"operation", "model_code", "args", "kwargs"}:
        raise ProtocolError("invalid PetThermoTools request")
    operation = request["operation"]
    model_code = request["model_code"]
    if type(model_code) is not int or operation not in PETTHERMOTOOLS_OPERATIONS:
        raise ProtocolError("invalid PetThermoTools operation or model code")
    if not isinstance(request["kwargs"], dict) or not isinstance(request["args"], list):
        raise ProtocolError("invalid PetThermoTools arguments")
    kwargs = dict(request["kwargs"])
    for name, value in kwargs.items():
        if name in ("Model", "fO2_buffer"):
            valid = value is None or isinstance(value, str)
        elif name in ("comp", "bulk"):
            valid = isinstance(value, dict) and all(type(x) in (float, int) for x in value.values())
        elif name == "multi_processing":
            valid = value is False
        else:
            valid = type(value) in (int, float) or (name == "fO2_offset" and value is None)
        if not valid:
            raise ProtocolError(f"invalid PetThermoTools {name}")
    args = request["args"]
    if args and (operation != "findLiq" or args != [None, 0] or type(args[1]) is not int):
        raise ProtocolError("invalid PetThermoTools positional arguments")
    try:
        if operation in ("equilibrate_MELTS", "findLiq_MELTS"):
            kwargs["melts"] = loader(model_code)
        result = getattr(module, operation)(*args, **kwargs)
    except Exception as exc:
        raise ExternalCallFailure(f"{type(exc).__name__}: {exc}") from exc
    try:
        return {"result": _plain(result)}
    except KeyError as exc:
        exc.details = _plain(exc.args)
        raise


def _report_failures(call):
    @wraps(call)
    def wrapped(*args):
        try:
            return call(*args)
        except ImportError as exc:
            exc.failure_disposition = "unavailable"
            raise
        except (SystemExit, KeyboardInterrupt) as exc:
            raise RemoteInterrupt(exc) from exc

    return wrapped


@_report_failures
def _bootstrap():
    import sys
    from openvapour.install.verify import identity

    exe = Path(sys.executable)
    loaded = identity("petthermotools", exe.parents[2], exe)
    try:
        petthermotools = import_module("petthermotools")
    except ImportError:
        petthermotools = import_module("PetThermoTools")
    loader = getattr(petthermotools, "MELTSdynamic", None)
    if loader is None:
        loader = getattr(import_module("meltsdynamic"), "MELTSdynamic", None)
    if not callable(loader):
        raise ImportError("MELTSdynamic loader not found")
    used = False

    @_report_failures
    def handle(request):
        nonlocal used
        if used:
            raise ProtocolError("PetThermoTools requires a fresh process per solve")
        used = True
        return _solve(petthermotools, loader, request)

    return ready(*loaded), handle


if __name__ == "__main__":
    from openvapour.runner.process import serve

    serve(_bootstrap)
