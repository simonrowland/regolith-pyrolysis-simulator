"""Run the PetThermoTools program over real pipes without a native installation."""

import math
import signal
from unittest.mock import patch

import pytest

from openvapour.engines import petthermotools as pet
from openvapour.runner.failures import NativeError, ProtocolError, StartupError
from simulator.backends import BackendSelectionPolicy, BackendUnavailableError, resolve_backend
from simulator.diagnostic_helpers.binary_pot_battery import _open_battery_engine_with_settings
from simulator.engine_pool import EngineWorkerRemoteError
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.melt_backend import alphamelts as am
from tests.petthermotools_double import install_child, preload
from tests.thermoengine_double import empty_registry

pytestmark = pytest.mark.engine_cache_off


@pytest.fixture
def backend():
    instance = am.AlphaMELTSBackend()
    instance._preload_petthermotools_payload = preload
    instance._initialize_petthermotools(require_petthermotools=True)
    return instance


def test_fresh_process_and_plain_tables(monkeypatch, registered):
    processes = install_child(monkeypatch, "tables")
    backend = am.AlphaMELTSBackend()
    backend._initialize_petthermotools(require_petthermotools=True)
    assert backend.get_engine_version() == "petthermotools 0.test"
    for _ in range(2):
        result, evidence = backend._run_petthermotools_isolated("equilibrate_MELTS")
        assert evidence == {"model": backend._melts_model_code(), "pid": processes[-1].pid}
        t = result["Conditions"]
        assert t.columns == ["z", "x", "z"] and t.index == [7, 7]
        assert t.rows[0] == [1, -0., 3] and math.copysign(1., t.rows[0][1]) < 0
        assert math.isnan(t.rows[1][0]) and t.rows[1][1:] == [math.inf, -math.inf]
        assert backend._first_row_mapping(t) == {"z": 3, "x": -0.}
        assert result["empty"] == pet.Table(["z"], [], [])
        assert not backend._is_petthermotools_phase_key("phase", result["empty"])
    assert len(processes) == 3 and all(p.returncode is not None for p in processes)
    assert backend._find_petthermotools_liquidus_C(
        {"SiO2": 50.}, pressure_bar=1., seed_T_C=1400.) == (1300., ())
    assert backend._run_petthermotools_isolated(
        "isothermal_decompression", kwargs={"multi_processing": False}) is False


@pytest.mark.parametrize("case", ["startup", "call"])
def test_deadline_reaps_native_hang(monkeypatch, backend, case):
    processes = install_child(monkeypatch, case)
    backend._timeout_s = 1.
    with pytest.raises(am.AlphaMELTSSubprocessContractError,
                       match="PetThermoTools equilibrate_MELTS exceeded hard timeout of 1s") as caught:
        backend._equilibrate_python(1400., {"SiO2": 50.}, -9., 1.)
    assert caught.value.backend_failure_reason_code == am.ALPHAMELTS_REASON_TIMEOUT
    assert caught.value.backend_failure_category == "not_converged"
    assert not backend.is_available()
    assert [p.returncode for p in processes] == [-signal.SIGKILL]


def test_one_absolute_deadline(backend):
    with patch.object(pet, "start", autospec=True) as start:
        start.return_value.call.return_value = {"result": {"mapping": []}}
        backend._run_petthermotools_isolated("equilibrate_MELTS")
        assert start.call_args.args[2] == start.return_value.call.call_args.kwargs["deadline"]


@pytest.mark.parametrize("case,kind,text", [
    ("external", am._PetThermoToolsExternalCallFailure, "TypeError: bad: input"),
    ("empty", am._PetThermoToolsExternalCallFailure, "TypeError: TypeError: "),
    ("key", KeyError, "bad column"),
    ("exit", EngineWorkerRemoteError, "7"),
    ("import_exit", am.AlphaMELTSSubprocessContractError, "worker failed to start: 9"),
    ("early_death", am.AlphaMELTSSubprocessContractError, "worker failed to start: RunnerDied"),
    ("record", am.AlphaMELTSSubprocessContractError, "worker failed to start: .openvapour-build.json"),
    ("identity", am.AlphaMELTSSubprocessContractError, "worker failed to start: wrong engine identity"),
    ("dependency", am._PetThermoToolsUnavailable, "tinynumpy"),
    ("interrupt", EngineWorkerRemoteError, "stop"),
    ("remote", EngineWorkerRemoteError, "expected a number"),
    ("missing", am._PetThermoToolsUnavailable, "MELTSdynamic loader not found"),
    ("death", am.AlphaMELTSSubprocessContractError, "worker exited without a result"),
])
def test_failure(monkeypatch, backend, case, kind, text):
    processes = install_child(monkeypatch, case)
    with pytest.raises(kind, match=text) as caught:
        backend._run_petthermotools_isolated("equilibrate_MELTS")
    if case == "external":
        assert (caught.value.exception_class, caught.value.message) == ("TypeError", "bad: input")
    if case in ("exit", "interrupt"):
        assert caught.value.exc_name == ("SystemExit" if case == "exit" else "KeyboardInterrupt")
        assert "equilibrium" in caught.value.remote_traceback
    if case == "record":
        assert caught.value.__cause__.__cause__.native_type == "FileNotFoundError"
    if case == "key":
        assert caught.value.args == ("bad column",)
    if case == "remote":
        assert caught.value.exc_name == "ProtocolError" and "_plain" in caught.value.remote_traceback
    if kind is am.AlphaMELTSSubprocessContractError:
        assert caught.value.backend_failure_reason_code == am.ALPHAMELTS_REASON_SUBPROCESS_DIED
        assert caught.value.backend_failure_category == "engine_crash"
    assert processes[0].returncode is not None


def test_mapping_keys_and_tag_names(monkeypatch, backend):
    install_child(monkeypatch, "mapping")
    result = backend._run_petthermotools_isolated("equilibrate_MELTS")
    assert list(result.items()) == [
        (1, {"tuple": [1300.]}), (0, {"table": 1300.}),
        ((2, 3), {"nonfinite": "inf"}), ("nested", {"mapping": []}),
    ]


def test_call_protocol_failure(backend):
    error = ProtocolError("wrong reply number")
    error.stage = "call"
    with patch.object(pet, "start", autospec=True) as start:
        start.return_value.call.side_effect = error
        with pytest.raises(am.AlphaMELTSSubprocessContractError, match="worker exited without a result"):
            backend._run_petthermotools_isolated("equilibrate_MELTS")


@pytest.fixture
def registered(monkeypatch, tmp_path):
    from openvapour.install import find, verify

    empty_registry(monkeypatch, tmp_path)
    key = "petthermotools"
    pin = verify.selected_lock(key).engines[key].pin
    exe = tmp_path / "venv/bin/python"
    exe.parent.mkdir(parents=True)
    exe.touch(mode=0o755)
    entry = find.Registration(key, pin, "python", exe, preload().registration.version, (), "fixture")
    find.register(entry)
    return entry


def test_missing_registered_interpreter(registered):
    registered.executable.unlink()
    with pytest.raises(ImportError, match="missing petthermotools python") as caught:
        am.AlphaMELTSBackend().initialize({"mode": "python_api"})
    assert "openvapour install" not in str(caught.value)


def test_kept_registration(registered):
    from openvapour.install import find

    instance = am.AlphaMELTSBackend()
    with patch("openvapour.runner.process.Runner", autospec=True) as launch:
        instance._initialize_petthermotools(require_petthermotools=True)
        launch.assert_called_once()
        launch.return_value.close.assert_called_once()
        find.registry_path().unlink()
        launch.return_value.call.return_value = {"result": None}
        instance._run_petthermotools_isolated("equilibrate_MELTS")
        assert launch.call_count == 2
        for call in launch.call_args_list:
            assert registered.executable in call.args[0]
            assert call.kwargs["engine_version"] == registered.version


@pytest.mark.parametrize("case,detail", [
    ("record", ".openvapour-build.json"),
    ("missing", "MELTSdynamic loader not found"),
    ("dependency", "tinynumpy"),
    ("identity", "wrong engine identity"),
    ("startup", "deadline expired"),
    ("early_death", "RunnerDied"),
])
def test_initialize_rejects_broken_install(monkeypatch, registered, case, detail):
    processes = install_child(monkeypatch, case)
    instance = am.AlphaMELTSBackend()
    with pytest.raises(ImportError, match=detail) as caught:
        instance.initialize({"mode": "python_api", "timeout_s": 1. if case == "startup" else 10.})
    assert not instance.is_available() and instance._pet_runtime is None
    assert "openvapour install" not in str(caught.value)
    assert caught.value.__cause__.__traceback__ is not None
    if case == "dependency":
        assert "identity" in caught.value.__cause__.__cause__.traceback
    assert len(processes) == 1 and processes[0].returncode is not None


def test_initialize_passes_interrupt(registered):
    with patch.object(pet, "start", autospec=True, side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            am.AlphaMELTSBackend().initialize({"mode": "python_api"})


def test_broken_registration_selection(monkeypatch, registered):
    processes = install_child(monkeypatch, "dependency")
    with patch.object(am.AlphaMELTSBackend, "_discover_subprocess_transport",
                      autospec=True, return_value=(None, None)):
        assert not am.AlphaMELTSBackend().initialize({})
        web = resolve_backend("auto", BackendSelectionPolicy.WEB_AUTODETECT)
        assert isinstance(web, InternalAnalyticalBackend)
    with pytest.raises(BackendUnavailableError, match="tinynumpy"):
        resolve_backend("alphamelts", BackendSelectionPolicy.RUNNER_STRICT,
                        backend_config={"mode": "python_api"})
    handle = _open_battery_engine_with_settings("alphamelts", {"transport": "python_api"})
    assert not handle.available and "tinynumpy" in handle.unavailable_reason
    assert len(processes) == 4 and all(p.returncode is not None for p in processes)


def test_start_failure(backend):
    with patch.object(pet, "start", autospec=True, side_effect=StartupError("exec failed")):
        with pytest.raises(am.AlphaMELTSSubprocessContractError,
                           match="worker failed to start: exec failed") as caught:
            backend._run_petthermotools_isolated("equilibrate_MELTS")
    assert caught.value.backend_failure_reason_code == am.ALPHAMELTS_REASON_SUBPROCESS_DIED


def test_single_use(monkeypatch):
    install_child(monkeypatch, "tables")
    runner = pet.start(preload().registration, 5., None)
    try:
        request = dict(operation="equilibrate_MELTS", args=[], kwargs={}, model_code=1)
        runner.call(request)
        with pytest.raises(NativeError, match="fresh process"):
            runner.call(request)
    finally:
        runner.close()


@pytest.mark.parametrize("kwargs", [{"T_C": True}, {"comp": {"SiO2": False}},
                                    {"P_bar": {"nonfinite": "inf"}}, {"multi_processing": 0}])
def test_invalid_request_numbers(monkeypatch, kwargs):
    install_child(monkeypatch, "tables")
    runner = pet.start(preload().registration, 5., None)
    try:
        with pytest.raises(NativeError, match="invalid PetThermoTools"):
            runner.call(dict(operation="equilibrate_MELTS", args=[], kwargs=kwargs, model_code=1))
    finally:
        runner.close()


def test_unregistered(monkeypatch, tmp_path):
    empty_registry(monkeypatch, tmp_path)
    command = "python -m openvapour install petthermotools"
    with pytest.raises(ImportError, match=command):
        am.AlphaMELTSBackend().initialize({"mode": "python_api"})
    for policy in BackendSelectionPolicy:
        with pytest.raises(BackendUnavailableError, match=command):
            resolve_backend("alphamelts", policy, backend_config={"mode": "python_api"})
    handle = _open_battery_engine_with_settings("alphamelts", {"transport": "python_api"})
    assert not handle.available and command in handle.unavailable_reason
