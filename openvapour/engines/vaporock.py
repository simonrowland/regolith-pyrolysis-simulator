"""One private VapoRock System session. Only raw rows and arrays allow tags."""

import math

from openvapour.runner.messages import evidence_number, ready
from openvapour.runner.failures import MissingProgram, ProtocolError, StartupError

_PROBES = 20
_ATOL = 1e-6
_LIMIT = 1024 * 1024  # Bound runaway output well above real replies, including probe pairs.


def start(*, registry=None, reuse_system=False, startup_timeout_s=30., call_timeout_s=60.,
          deadline=None, on_launch=None, stderr_fd=None, diagnostic_log_path=None,
          watchdog_grace_s=0.):
    """Caller owns the returned runner and must close it."""
    from pathlib import Path
    from openvapour.install.find import engine_install_path, find_registered
    from openvapour.install.verify import selected_lock
    from openvapour.runner.process import Runner

    if type(reuse_system) is not bool:
        raise ProtocolError("expected boolean reuse_system")
    lock = selected_lock("vaporock")
    try:
        entry = find_registered("vaporock", lock.engines["vaporock"].pin, registry=registry)
        if entry is None or entry.kind != "python":
            raise FileNotFoundError("VapoRock private Python is not registered")
    except ValueError as exc:
        error = StartupError(str(exc))
        error.stage = "startup"
        raise error from exc
    except OSError as exc:
        error = MissingProgram(str(exc))
        error.stage = "startup"
        raise error from exc
    exe = entry.executable
    lib = engine_install_path(lock, exe.parents[2], "thermoengine") / "lib"
    # As in installer verification, run the invoking package even with an older venv.
    code = ("import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
            "runpy.run_module('openvapour.engines.vaporock',run_name='__main__')")
    argv = ["/usr/bin/env", f"DYLD_LIBRARY_PATH={lib}", f"DYLD_FALLBACK_LIBRARY_PATH={lib}",
            # ThermoEngine's sources warn whenever they are compiled, here at every start.
            exe, "-IB", "-W", "ignore::SyntaxWarning", "-c", code,
            Path(__file__).resolve().parents[2], str(int(reuse_system)), diagnostic_log_path or ""]
    return Runner(argv, engine_version=entry.version, datafile_fingerprint=entry.datafile_fingerprint,
                  startup_timeout_s=startup_timeout_s, call_timeout_s=call_timeout_s,
                  deadline=deadline, max_line_bytes=_LIMIT, on_launch=on_launch, stderr_fd=stderr_fd,
                  watchdog_grace_s=watchdog_grace_s if diagnostic_log_path else 0.)


def solve(request, *, registry=None, deadline=None):
    runner = start(registry=registry, deadline=deadline)
    try:
        return runner.call(request, deadline=deadline)
    finally:
        runner.close()


def _bootstrap():
    import sys
    from pathlib import Path
    from openvapour.install.verify import identity

    exe = Path(sys.executable)
    loaded = identity("vaporock", exe.parents[2], exe)
    import vaporock
    system = getattr(vaporock, "System", None)
    if not callable(system) or not all(callable(getattr(system, name, None))
                                       for name in ("set_melt_comp", "eval_gas_abundances")):
        raise VapoRockIncompatibleAPI("VapoRock warm worker has no System entry point")
    equil = sys.modules.get("vaporock.equil")
    vapor_cls = getattr(equil, "Vapor", None) if equil is not None else None
    return ready(*loaded), _Session(
        system, sys.argv[1] == "1",
        vapor_cls=vapor_cls if callable(vapor_cls) else None,
        module_path=getattr(equil, "__file__", None) if equil is not None else None)


class VapoRockIncompatibleAPI(Exception):
    """The installed System does not supply the expected native output."""


class EmptySpeciation(Exception):
    """A complete native observation with no usable gas pressures."""


def oxide_activities(axis, ln_activity, composition_wt_pct):
    """Skip the leading O2 fugacity and fabricated potentials for absent oxides."""
    columns = list(axis)
    if not columns or str(columns[0]) != 'O2':
        raise ValueError('reaction-coefficient axis does not start with O2')
    if len(ln_activity) != len(columns):
        raise ValueError(
            f'ln_activity axis has {len(ln_activity)} values for '
            f'{len(columns)} reaction-coefficient columns'
        )
    oxide_activity = {}
    for index, raw_oxide in enumerate(columns[1:], start=1):
        oxide = str(raw_oxide)
        if float(composition_wt_pct.get(oxide, 0.0) or 0.0) <= 0.0:
            continue
        row = ln_activity[index]
        try:
            log_activity = float(row[0])
        except (TypeError, IndexError):
            log_activity = float(row)
        activity = math.exp(log_activity)
        if not math.isfinite(activity) or activity <= 0.0:
            raise ValueError(
                f'VapoRock returned invalid {oxide} activity '
                f'{activity!r}'
            )
        oxide_activity[oxide] = activity
    return oxide_activity


def _array(values):
    values = getattr(values, "tolist", lambda: values)()
    if isinstance(values, (list, tuple)):
        return [_array(item) for item in values]
    return evidence_number(values)


def _evaluate(system, wt, temperature, oxygen, full):
    system.set_melt_comp(dict(wt))
    # P intentionally omitted even when the caller supplies diagnostic pressure.
    if full:
        result = system.eval_gas_abundances(temperature, oxygen, full_output=True)
        if not isinstance(result, tuple) or len(result) != 3:
            raise VapoRockIncompatibleAPI(
                "System.eval_gas_abundances(full_output=True) did not "
                "return (logP, lnK, ln_activity)")
        table, ln_k, activity = result
    else:
        table = system.eval_gas_abundances(temperature, oxygen)
    data = {"rows": []}
    if full:
        try:
            data["axis"] = list(map(str, system.vapor.rxn_coefs.columns))
            # Both sides must pass before a probe can advance or latch.
            oxide_activities(data["axis"], activity, wt)
        except Exception as exc:
            raise VapoRockIncompatibleAPI(
                f"could not map VapoRock full-output oxide activities: {exc}") from exc
        if ln_k is not None:  # Evidence only; the activities stand without it.
            data["lnK"] = _array(ln_k)
        data.update(activity=_array(activity),
                    oxide_activity_standard_state=(
                        "melts_endmember_transformed_oxide_component; "
                        "mu_i = mu_i0 + R*T*ln(a_i)"))
    if table is None:
        data["empty_speciation_cause"] = "payload_absent"
        return data, {}
    finite = {}
    try:
        if hasattr(table, "iloc") and hasattr(table, "index"):
            series = table.iloc[:, 0] if len(table.shape) == 2 else table
        elif isinstance(table, dict):
            series = table
        else:
            data["empty_speciation_cause"] = "table_unreadable"
            return data, {}
        for species, value in series.items():
            try:
                number = evidence_number(float(value))
            except (TypeError, ValueError):
                number = {"unparseable": str(value)}
            data["rows"].append([str(species), number])
            if not isinstance(number, dict):
                finite[str(species)] = float(number)
    except Exception as exc:
        data.update(empty_speciation_cause="table_unreadable",
                    engine_exception=type(exc).__name__, engine_exception_message=str(exc))
        return data, {}
    if not finite:
        data["empty_speciation_cause"] = "no_finite_values"
    return data, finite


def _janaf_located_rows(vapor, species):
    """Coefficient rows in table order, or None when the species is absent."""
    try:
        rows = vapor.vapor_coefs.loc[species]
    except KeyError:
        return None
    if getattr(rows, "ndim", 1) == 1:
        return [rows]
    return [rows.iloc[index] for index in range(len(rows))]


def _janaf_row_values(row):
    return row if isinstance(row, dict) else dict(row.items())


class _Session:
    def __init__(self, system_cls, reuse, vapor_cls=None, module_path=None):
        self.system_cls = system_cls
        self.reuse = reuse
        self.vapor_cls = vapor_cls
        self.module_path = module_path
        self.janaf_vapor = None
        self.system = self.mismatch = None
        self.count = self.checks = 0

    def construct(self):
        system = self.system_cls()
        self.count += 1
        return system

    def _janaf_vapor(self):
        # Built on the first JANAF request only; a solve never pays for it.
        if self.janaf_vapor is None:
            vapor_cls = self.vapor_cls
            if vapor_cls is None:
                from vaporock.equil import Vapor as vapor_cls

                if self.module_path is None:
                    import vaporock.equil as equil_module

                    self.module_path = equil_module.__file__
            self.janaf_vapor = vapor_cls(database="JANAF")
        return self.janaf_vapor

    def janaf(self, spec):
        if (
            not isinstance(spec, dict)
            or set(spec) - {"species", "row", "temperature_K", "fields"}
            or not isinstance(spec.get("species"), str)
            or not spec["species"]
        ):
            raise ProtocolError("expected janaf species with optional row and temperature_K")
        has_row = "row" in spec
        if has_row != ("temperature_K" in spec):
            raise ProtocolError("janaf row and temperature_K must come together")
        fields = spec.get("fields", ["S", "dH"])
        if (
            not has_row and "fields" in spec
            or not isinstance(fields, list)
            or not fields
            or any(field not in ("S", "dH") for field in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ProtocolError("expected janaf fields naming S, dH or both")
        if has_row and (
            type(spec["row"]) is not int
            or type(spec["temperature_K"]) not in (int, float)
            or not math.isfinite(float(spec["temperature_K"]))
        ):
            raise ProtocolError("expected janaf row number and finite temperature_K")
        vapor = self._janaf_vapor()
        rows = _janaf_located_rows(vapor, spec["species"])
        if rows is None:
            return {"status": "absent", "module": self.module_path}
        if not has_row:
            dicts = [_janaf_row_values(row) for row in rows]
            columns = list(dicts[0]) if dicts else []
            return {
                "status": "present",
                "module": self.module_path,
                "columns": columns,
                "rows": [[evidence_number(float(row[c])) for c in columns] for row in dicts],
            }
        index = spec["row"]
        if not 0 <= index < len(rows):
            raise ProtocolError("janaf row number out of range")
        temperature = float(spec["temperature_K"])
        row = rows[index]
        reply = {"status": "present"}
        if "S" in fields:
            reply["S"] = evidence_number(float(vapor._janaf_S(temperature, row)))
        if "dH" in fields:
            reply["dH"] = evidence_number(float(vapor._janaf_dH(temperature, row)))
        return reply

    def __call__(self, request):
        if isinstance(request, dict) and "janaf" in request:
            return self.janaf(request["janaf"])
        mode = "fresh_latched" if self.mismatch else "fresh_seed" if self.reuse else "fresh"
        if self.system is not None:
            mode = "reused"
        reply = dict(path="system", P="omitted", applied_bar=1e-10,
                     temperature_units="K", vapor_pressure_units="log10_bar")
        try:
            self.evaluate(request, reply, mode)
        except Exception as exc:
            exc.evidence = [*getattr(exc, "evidence", []), reply]
            raise
        finally:
            reply.update(system_construct_count=self.count,
                         reuse_equivalence_checks_done=self.checks,
                         reuse_latched_fresh=self.mismatch is not None)
            if self.mismatch:
                reply["reuse_mismatch"] = self.mismatch
        return reply

    def evaluate(self, request, reply, mode):
        reply["reuse_mode"] = mode
        wt = request["composition_wt_pct"]
        temperature = request["temperature_K"]
        oxygen = request["fO2_log"]
        full = request.get("include_oxide_activities", False)
        if type(full) is not bool or not isinstance(wt, dict) or not all(
            type(n) in (int, float)
            for n in (temperature, oxygen, request.get("requested_bar", 0), *wt.values())
        ):
            raise ProtocolError("expected numeric melt, K, log fO2 and pressure, boolean full output")
        args = wt, float(temperature), float(oxygen), full
        if "requested_bar" in request:
            reply["requested_bar"] = request["requested_bar"]
        system = self.system
        if system is None:
            system = self.construct()
            if mode == "fresh_seed":
                self.system = system
        data, left = _evaluate(system, *args)
        if mode == "reused" and self.checks < _PROBES:
            reply["reused"] = data
            fresh, right = _evaluate(self.construct(), *args)
            self.checks += 1
            if left.keys() != right.keys() or any(abs(left[k] - right[k]) > _ATOL for k in left):
                self.system = None
                self.mismatch = dict(
                    reuse_latched_fresh=True, reason="reused_vs_fresh_mismatch",
                    detail=dict(probe_index=self.checks, temperature_K=args[1], fO2_log=args[2],
                                atol_log10=_ATOL, reused_species=sorted(left),
                                fresh_species=sorted(right)))
                reply["reuse_mode"] = "fresh_latched"
                data = fresh
            else:
                reply["reuse_mode"] = "reused_probed"
                del reply["reused"]
                reply["fresh"] = fresh
        reply.update(data)
        if "empty_speciation_cause" in reply:
            error = EmptySpeciation(reply["empty_speciation_cause"])
            error.code = str(error)
            raise error


if __name__ == "__main__":
    import faulthandler
    from pathlib import Path
    import signal
    import sys
    from openvapour.runner.process import serve

    faulthandler.enable()
    if sys.argv[2]:
        path = Path(sys.argv[2])
        path.parent.mkdir(parents=True, exist_ok=True)
        diagnostic = path.open("a", encoding="utf-8")
        faulthandler.register(signal.SIGUSR1, file=diagnostic, all_threads=True)
    serve(_bootstrap, max_line_bytes=_LIMIT)
