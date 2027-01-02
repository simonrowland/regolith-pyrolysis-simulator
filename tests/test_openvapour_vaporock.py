"""Replay the captured native outputs on both sides of an actual runner pipe."""

from contextlib import closing
import subprocess
import sys

import pytest

from openvapour.engines import vaporock
from openvapour.runner.failures import MissingProgram, NativeError, ProtocolError, StartupError
from openvapour.runner.process import Runner
from scripts.compare_engine_routes import exact
from scripts.compare_vaporock import VAPOROCK_POINTS, replay_system, vaporock_fixture
from simulator.melt_backend import vaporock as adapter
from tests.vaporock_double import project


CHILD = """
import sys
from openvapour.runner.process import serve
from openvapour.engines import vaporock

class _Row(dict):
    ndim = 1

class _ILoc:
    def __init__(self, rows):
        self.rows = rows
    def __getitem__(self, index):
        return self.rows[index]

class _Frame:
    ndim = 2
    def __init__(self, rows):
        self.rows = rows
        self.columns = list(rows[0])
        self.iloc = _ILoc(rows)
    def __len__(self):
        return len(self.rows)

class _Loc:
    def __init__(self, table):
        self.table = table
    def __getitem__(self, species):
        rows = self.table[species]
        return rows[0] if len(rows) == 1 else _Frame(rows)

class _Coefs:
    def __init__(self, table):
        self.loc = _Loc(table)

class _JanafVapor:
    def __init__(self, database=None):
        assert database == 'JANAF'
        self.vapor_coefs = _Coefs({
            'K(g)': [_Row(T_min=100.0, T_max=1800.0, A=20.5, B=0.0, C=0.0, D=0.0, E=0.0, F=1.5, G=float('nan'), H=2.0)],
            'Fe(g)': [
                _Row(T_min=100.0, T_max=1800.0, A=20.5, B=0.0, C=0.0, D=0.0, E=0.0, F=1.5, G=99.0, H=2.0),
                _Row(T_min=1800.0, T_max=6000.0, A=21.5, B=0.0, C=0.0, D=0.0, E=0.0, F=5.0, G=98.0, H=2.0),
            ],
        })
    def _janaf_S(self, temperature, row):
        return row['A'] + 100.0
    def _janaf_dH(self, temperature, row):
        return row['F'] + row['H']

class _DummySystem:
    def set_melt_comp(self, composition):
        pass
    def eval_gas_abundances(self, temperature, oxygen, **kwargs):
        return {'Na(g)': -0.5}

def bootstrap():
    from pathlib import Path
    from types import SimpleNamespace
    from openvapour.install import verify
    from scripts.compare_vaporock import replay_system

    def identity(key, target, exe, *, solve=False):
        assert key == 'vaporock' and not solve
        assert target == exe.parents[2]
        case = sys.argv[2]
        if case == 'janaf':
            sys.modules['vaporock'] = SimpleNamespace(System=_DummySystem)
            sys.modules['vaporock.equil'] = SimpleNamespace(
                Vapor=_JanafVapor, __file__='/test/vaporock/equil.py')
            return 'test', 'fixture'
        System = replay_system(case, Path(sys.argv[3]))
        if case == 'golden':
            System.set_melt_comp = lambda self, composition: None
            System.eval_gas_abundances = lambda self, T, logfO2: {"Na(g)": -0.5, "SiO(g)": -1.25}
        if case == 'missing_method':
            del System.set_melt_comp
        if case in ('bad_reused', 'bad_fresh', 'flat', 'plain_list', 'bad_cell'):
            class Modified(System):
                def eval_gas_abundances(self, T, logfO2, P=1e-10, full_output=False, method='activity'):
                    reused = self.last is not None
                    result = super().eval_gas_abundances(T, logfO2, P, full_output, method)
                    if case == 'bad_cell':
                        del self.vapor
                        rows = dict(result.iloc[:, 0].items())
                        rows['Na(g)'] = None
                        return rows
                    table, ln_k, activity = result
                    if case == 'flat':
                        activity = activity.ravel()
                    elif case == 'plain_list':
                        ln_k, activity = None, activity.tolist()
                    elif (case == 'bad_reused' and reused) or (case == 'bad_fresh' and self.number == 2):
                        activity[1, 0] = float('nan')
                        if reused:
                            table.iloc[0, 0] += 1
                    return table, ln_k, activity
            System = Modified
        sys.modules['vaporock'] = SimpleNamespace(System=System)
        return 'test', 'fixture'

    verify.identity = identity
    return vaporock._bootstrap()

serve(bootstrap, max_line_bytes=vaporock._LIMIT)
"""


def child(tmp_path, case, reuse=False, fingerprint="fixture", on_launch=None):
    return Runner([sys.executable, "-c", CHILD, str(int(reuse)), case, tmp_path / "child"],
                  engine_version="test", datafile_fingerprint=fingerprint, on_launch=on_launch)


def request(point, full=True):
    data = vaporock_fixture(*point)
    return dict(composition_wt_pct=data["composition"], temperature_K=data["T"],
                fO2_log=data["logfO2"], include_oxide_activities=full, requested_bar=0.25)


@pytest.mark.parametrize("case", ["pool.success", "pool.nonfinite", "pool.mixed"])
@pytest.mark.parametrize("full", [False, True])
def test_exact_native_and_projected_values(tmp_path, case, full):
    resource = vaporock._Session(replay_system(case, tmp_path / "old"), False)
    with closing(child(tmp_path, case)) as runner:
        for point in VAPOROCK_POINTS:
            req = request(point, full)
            expected = project(resource, req)
            if case == "pool.nonfinite":
                with pytest.raises(NativeError) as refusal:
                    runner.call(req)
                assert refusal.value.code == "no_finite_values"
                reply = refusal.value.evidence[-1]
            else:
                reply = runner.call(req)
            assert reply["P"] == "omitted" and reply["applied_bar"] == 1e-10
            assert reply["requested_bar"] == req["requested_bar"]
            data = vaporock_fixture(*point)
            if full:
                assert reply["axis"] == data["axis"]
            else:
                assert "axis" not in reply
            if case == "pool.success":
                assert exact(reply["rows"]) == exact(data["rows"])
            if full:
                for key in ("lnK", "activity"):
                    assert exact(reply[key]) == exact(data[key])
            actual = adapter._vaporock_worker_payload(reply, composition_wt_pct=req["composition_wt_pct"])
            assert exact(actual) == exact(expected)
    assert (tmp_path / "child").read_bytes() == (tmp_path / "old").read_bytes()


@pytest.mark.parametrize("case", ["pool.success", "pool.mismatch"])
def test_probe_and_persistent_latch(tmp_path, case):
    resource = vaporock._Session(replay_system(case, tmp_path / "old"), True)
    with closing(child(tmp_path, case, True)) as runner:
        for index in range(22):
            req = request(VAPOROCK_POINTS[index % len(VAPOROCK_POINTS)])
            expected = project(resource, req)
            reply = runner.call(req)
            if index == 1 and case == "pool.mismatch":
                assert reply["reused"]["rows"] == vaporock_fixture(*VAPOROCK_POINTS[0])["rows"]
                assert reply["rows"] == vaporock_fixture(*VAPOROCK_POINTS[1])["rows"]
            latched = case == "pool.mismatch" and index > 0
            assert reply["reuse_equivalence_checks_done"] == (1 if latched else min(index, 20))
            assert reply["reuse_latched_fresh"] is latched
            assert reply["system_construct_count"] == (index + 1 if latched else min(index + 1, 21))
            assert reply["reuse_mode"] == (
                "fresh_seed" if not index else "fresh_latched" if latched else
                "reused_probed" if index <= 20 else "reused")
            assert ("fresh" in reply) == (0 < index <= 20 and not latched)
            if latched:
                assert reply["reuse_mismatch"]["detail"]["probe_index"] == 1
            actual = adapter._vaporock_worker_payload(reply, composition_wt_pct=req["composition_wt_pct"])
            assert exact(actual) == exact(expected)


def test_startup_failures(tmp_path):
    with pytest.raises(MissingProgram):
        vaporock.solve({}, registry=tmp_path / "missing")
    with pytest.raises(ProtocolError, match="identity"):
        child(tmp_path, "pool.success", fingerprint="wrong")


def test_invalid_registry(tmp_path):
    registry = tmp_path / "engines.toml"
    registry.write_text("[invalid")
    with pytest.raises(StartupError) as error:
        vaporock.start(registry=registry)
    assert isinstance(error.value.__cause__, ValueError)


def test_missing_system_method(tmp_path):
    with pytest.raises(StartupError) as error:
        child(tmp_path, "missing_method")
    assert error.value.__cause__.native_type == "VapoRockIncompatibleAPI"


@pytest.mark.parametrize("case, count", [("bad_reused", 1), ("bad_fresh", 2)])
def test_failed_activity_does_not_advance_probe_or_latch(tmp_path, case, count):
    with closing(child(tmp_path, case, True)) as runner:
        runner.call(request(VAPOROCK_POINTS[0]))
        with pytest.raises(NativeError) as error:
            runner.call(request(VAPOROCK_POINTS[1]))
        assert error.value.native_type == "VapoRockIncompatibleAPI"
        assert "invalid MgO activity nan" in error.value.message
        state = error.value.evidence[-1]
        assert state["system_construct_count"] == count
        assert state["reuse_equivalence_checks_done"] == 0
        assert state["reuse_latched_fresh"] is False


@pytest.mark.parametrize("case", ["flat", "plain_list"])
def test_other_activity_shapes(tmp_path, case):
    req = request(VAPOROCK_POINTS[0])
    resource = vaporock._Session(replay_system("pool.success", tmp_path / "old"), False)
    expected = project(resource, req)
    with closing(child(tmp_path, case)) as runner:
        reply = runner.call(req)
    assert isinstance(reply["activity"][0], float) == (case == "flat")
    assert ("lnK" in reply) == (case == "flat")
    actual = adapter._vaporock_worker_payload(reply, composition_wt_pct=req["composition_wt_pct"])
    assert exact(actual) == exact(expected)


def test_unparseable_cell_without_pressure_axis(tmp_path):
    point = VAPOROCK_POINTS[0]
    req = request(point, False)
    with closing(child(tmp_path, "bad_cell")) as runner:
        reply = runner.call(req)
    assert "axis" not in reply
    table = {k: float(v["nonfinite"]) if isinstance(v, dict) else v
             for k, v in vaporock_fixture(*point)["rows"]}
    table["Na(g)"] = None
    assert [k for k, _ in reply["rows"]] == list(table)
    log_p, stats = adapter._serialize_log10_bar_items(list(table.items()))
    payload = adapter._vaporock_worker_payload(reply, composition_wt_pct=req["composition_wt_pct"])
    assert exact(payload["log10_bar"]) == exact(log_p)
    assert all(payload[k] == v for k, v in stats.items())


def test_absent_table(tmp_path):
    with closing(child(tmp_path, "pool.absent")) as runner:
        with pytest.raises(NativeError) as absent:
            runner.call(request(VAPOROCK_POINTS[0], False))
        assert absent.value.code == "payload_absent"


def test_bad_request_and_native_exception_leave_the_runner_usable(tmp_path):
    req = request(VAPOROCK_POINTS[0], False)
    with closing(child(tmp_path, "pool.exception")) as runner:
        with pytest.raises(NativeError) as bad:
            runner.call(dict(req, temperature_K=True))
        assert bad.value.native_type == "ProtocolError"
        with pytest.raises(NativeError) as error:
            runner.call(req)
        assert error.value.native_type == "ValueError"
        assert error.value.evidence[-1]["system_construct_count"] == 1
        assert runner.call(req)["system_construct_count"] == 2


class _CountingLoc:
    def __init__(self, table):
        self.table = table

    def __getitem__(self, species):
        return self.table[species][0]


class _CountingCoefs:
    def __init__(self, table):
        self.loc = _CountingLoc(table)


class _CountingVapor:
    built = 0
    s_calls = 0
    d_calls = 0

    def __init__(self, database=None):
        assert database == "JANAF"
        type(self).built += 1
        self.vapor_coefs = _CountingCoefs({
            "K(g)": [
                {"T_min": 100.0, "T_max": 1800.0, "A": 20.5, "B": 0.0, "C": 0.0,
                 "D": 0.0, "E": 0.0, "F": 1.5, "G": float("nan"), "H": 2.0},
            ]
        })

    def _janaf_S(self, temperature, row):
        type(self).s_calls += 1
        return row["A"] + 100.0

    def _janaf_dH(self, temperature, row):
        type(self).d_calls += 1
        return row["F"] + row["H"]


class _CountingSystem:
    def set_melt_comp(self, composition):
        pass

    def eval_gas_abundances(self, temperature, oxygen, **kwargs):
        return {"Na(g)": -0.5}


def test_janaf_requests_through_runner(tmp_path):
    columns = ["T_min", "T_max", "A", "B", "C", "D", "E", "F", "G", "H"]
    with closing(child(tmp_path, "janaf")) as runner:
        assert runner.call({"janaf": {"species": "K(g)"}}) == {
            "status": "present",
            "module": "/test/vaporock/equil.py",
            "columns": columns,
            "rows": [[100.0, 1800.0, 20.5, 0.0, 0.0, 0.0, 0.0, 1.5,
                      {"nonfinite": "nan"}, 2.0]],
        }
        assert runner.call({"janaf": {"species": "Fe(g)"}}) == {
            "status": "present",
            "module": "/test/vaporock/equil.py",
            "columns": columns,
            "rows": [
                [100.0, 1800.0, 20.5, 0.0, 0.0, 0.0, 0.0, 1.5, 99.0, 2.0],
                [1800.0, 6000.0, 21.5, 0.0, 0.0, 0.0, 0.0, 5.0, 98.0, 2.0],
            ],
        }
        assert runner.call({"janaf": {"species": "Xx(g)"}}) == {
            "status": "absent", "module": "/test/vaporock/equil.py",
        }
        assert runner.call(
            {"janaf": {"species": "Fe(g)", "row": 1, "temperature_K": 2000.0}}
        ) == {"status": "present", "S": 121.5, "dH": 7.0}
        assert runner.call(
            {"janaf": {"species": "Fe(g)", "row": 1, "temperature_K": 2000.0,
                       "fields": ["dH"]}}
        ) == {"status": "present", "dH": 7.0}
        with pytest.raises(NativeError) as bad:
            runner.call({"janaf": {"species": "Fe(g)", "row": 9, "temperature_K": 2000.0}})
        assert bad.value.native_type == "ProtocolError"
        assert runner.call({"janaf": {"species": "K(g)"}})["status"] == "present"


def test_janaf_vapor_built_once_and_not_by_solve():
    _CountingVapor.built = _CountingVapor.s_calls = _CountingVapor.d_calls = 0
    session = vaporock._Session(
        _CountingSystem, False, vapor_cls=_CountingVapor,
        module_path="/test/vaporock/equil.py")
    session({
        "composition_wt_pct": {"SiO2": 50.0},
        "temperature_K": 1750.0,
        "fO2_log": -8.0,
    })
    assert _CountingVapor.built == 0
    rows_reply = session({"janaf": {"species": "K(g)"}})
    assert rows_reply["status"] == "present"
    assert rows_reply["module"] == "/test/vaporock/equil.py"
    assert session({"janaf": {"species": "Xx(g)"}}) == {
        "status": "absent", "module": "/test/vaporock/equil.py",
    }
    assert session(
        {"janaf": {"species": "K(g)", "row": 0, "temperature_K": 1200.0}}
    ) == {"status": "present", "S": 120.5, "dH": 3.5}
    assert _CountingVapor.built == 1
    assert (_CountingVapor.s_calls, _CountingVapor.d_calls) == (1, 1)
    assert session(
        {"janaf": {"species": "K(g)", "row": 0, "temperature_K": 1200.0,
                   "fields": ["dH"]}}
    ) == {"status": "present", "dH": 3.5}
    assert (_CountingVapor.s_calls, _CountingVapor.d_calls) == (1, 2)
    assert session(
        {"janaf": {"species": "K(g)", "row": 0, "temperature_K": 1200.0,
                   "fields": ["S"]}}
    ) == {"status": "present", "S": 120.5}
    assert (_CountingVapor.s_calls, _CountingVapor.d_calls) == (2, 2)


def test_import_is_dormant():
    subprocess.run([sys.executable, "-c", """
import sys
def guard(event, args):
    assert event not in ('subprocess.Popen', 'os.fork', 'os.posix_spawn')
sys.addaudithook(guard)
import openvapour
import openvapour.engines.vaporock
assert 'openvapour.runner.process' not in sys.modules
assert not {'simulator', 'engines', 'vaporock', 'thermoengine', 'pandas', 'numpy'} & sys.modules.keys()
"""], check=True)
