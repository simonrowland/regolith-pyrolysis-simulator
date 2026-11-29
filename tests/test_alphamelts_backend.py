import contextlib
import dataclasses
import io
import math
import inspect
import os
import resource
import signal
import subprocess
import sys
import time
import types
import warnings
from pathlib import Path

import pytest
import yaml
from tests._plugins.time_isolation import patch_module_time
import simulator.melt_backend.alphamelts as alphamelts_module

from simulator.engine_pool import EngineWorkerTimeout
from engines.builtin.vapor_pressure import (
    HighUncertaintyVaporPressureFallbackWarning,
)
from engines.domain_reason import OutOfDomainReason
from engines.alphamelts import AlphaMELTSProvider
from engines.alphamelts.domain import AlphaMELTSDomainGate
import engines.alphamelts.provider as alphamelts_provider_module
import engines.alphamelts.thermoengine as thermoengine_module
import simulator.config as simulator_config
import simulator.engine_pool as engine_worker_module
from engines.alphamelts.parser import diagnostics_to_equilibrium
from engines.alphamelts.result import LiquidusDiagnostics
from simulator.chemistry.kernel import ChemistryIntent
from simulator.accounting.formulas import resolve_species_formula
from simulator.core import CampaignPhase, PyrolysisSimulator
from simulator.backends import BackendSelectionPolicy, resolve_backend
from simulator.fe_redox import (
    FE_FEO_BUFFER_STANDARD,
    REDOX_STATE_REFERENCE_T_K,
    RedoxState,
)
from simulator.melt_backend.alphamelts import (
    ALPHAMELTS_DESCENDANT_CONTAINMENT,
    ALPHAMELTS_EXECUTED_T_TOLERANCE_C,
    ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS,
    ALPHAMELTS_REASON_CALC_MODE_MISMATCH,
    ALPHAMELTS_REASON_EXECUTED_T_MISMATCH,
    ALPHAMELTS_REASON_MISSING_BINARY,
    ALPHAMELTS_REASON_MODEL_UNVERIFIED,
    ALPHAMELTS_REASON_NONZERO_EXIT,
    ALPHAMELTS_REASON_NO_CONVERGENCE,
    ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT,
    ALPHAMELTS_REASON_PRESSURE_UNSUPPORTED,
    ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING,
    ALPHAMELTS_REASON_SUBPROCESS_DIED,
    ALPHAMELTS_REASON_TIMEOUT,
    ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY,
    AlphaMELTSBackend,
    VaporPressureActivityRefusal,
    _cleanup_alphamelts_subprocess,
    _run_alphamelts_subprocess,
    AlphaMELTSConfigurationError,
    AlphaMELTSSubprocessContractError,
    AlphaMELTSSubprocessRunMode,
    _bootstrap_petthermotools_worker,
    _handle_petthermotools_request,
    activity_from_chem_potential,
    serialize_melts_file_temperature_C,
)
from simulator.melt_backend.base import (
    EquilibriumResult,
    LiquidFractionInvalidError,
    MeltBackend,
)
from simulator.melt_backend.thermoengine import ThermoEngineBackend
from simulator.vapour_rail.batch import (
    FluxEligible,
    PressureValue,
    VapourAnswer,
    VapourBatch,
)
from engines.alphamelts.thermoengine import (
    STATUS_BY_TIMEOUT_CAUSE,
    THERMOENGINE_HEALTH_TIMEOUT_S,
    ThermoEngineFO2OmittedError,
    ThermoEngineFO2UndefinedError,
    ThermoEngineIsolationError,
    ThermoEngineNonFiniteField,
    ThermoEnginePayload,
    ThermoEngineTimeoutCause,
    ThermoEngineTimeoutError,
    ThermoEngineTransport,
    classify_thermoengine_timeout_message,
    thermoengine_timeout_cause_from_exception,
    thermoengine_timeout_cause_from_text,
)
from engines.magemin.parity import MAGEMinParityComparator
from simulator.config import (
    DEFAULT_ALPHAMELTS_MODEL,
    resolve_alphamelts_subprocess_model,
)


DATA_DIR = Path(__file__).resolve().parents[1] / "data"


class _StringifiableModel:
    def __str__(self):
        return 'pMELTS'

    def __hash__(self):
        return hash('pMELTS')

    def __eq__(self, other):
        return other == 'pMELTS'


def _load_data(filename):
    with open(DATA_DIR / filename) as f:
        return yaml.safe_load(f) or {}


def _process_and_reaped_child_cpu_seconds():
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time() + children.ru_utime + children.ru_stime


def _select_python_api_for_test(backend: AlphaMELTSBackend) -> None:
    backend._mode = 'python_api'
    backend._python_api_model = simulator_config.resolve_alphamelts_python_api_model(
        backend._raw_model_name
    )


def _petthermotools_call_arguments(model_name: str | None):
    backend = AlphaMELTSBackend(model_name=model_name)
    _select_python_api_for_test(backend)
    calls = []
    backend._require_petthermotools_runtime = lambda: object()
    backend._run_petthermotools_isolated = (
        lambda operation, **kwargs: calls.append((operation, kwargs)) or {}
    )
    backend._parse_petthermotools_result = lambda _raw, **kwargs: EquilibriumResult(
        status='ok',
        temperature_C=kwargs['temperature_C'],
        pressure_bar=kwargs['pressure_bar'],
        fO2_log=kwargs['fO2_log'],
        liquid_fraction=1.0,
    )
    backend._equilibrate_python(
        1400.0,
        {'SiO2': 100.0},
        -9.0,
        1.0,
    )
    return backend, calls[0]


# Code selections pinned from base 05b6309d30cfed84d5e2ecd0467106d5702ce628.
@pytest.mark.parametrize(
    ('model_name', 'expected_code'),
    [
        ('', 1),
        (None, 1),
        ('MELTSv1.0.2', 1),
        ('pMELTS', 2),
        ('MELTSv1.1.0', 3),
        ('MELTSv1.2.0', 4),
    ],
)
def test_petthermotools_model_code_pins_current_selection(
    model_name: str,
    expected_code: int,
) -> None:
    backend = AlphaMELTSBackend(model_name=model_name)
    _select_python_api_for_test(backend)

    assert backend._melts_model_code() == expected_code


def test_petthermotools_blank_and_none_preserve_base_model_keywords() -> None:
    blank_backend, blank_call = _petthermotools_call_arguments('')
    none_backend, none_call = _petthermotools_call_arguments(None)
    _default_backend, default_call = _petthermotools_call_arguments(
        DEFAULT_ALPHAMELTS_MODEL
    )

    # Base 05b6309d30cfed84d5e2ecd0467106d5702ce628 passed _model unchanged.
    assert blank_call[1]['kwargs']['Model'] == ''
    assert none_call[1]['kwargs']['Model'] == 'None'
    assert default_call[1]['kwargs']['Model'] == DEFAULT_ALPHAMELTS_MODEL
    assert blank_backend._melts_model_code() == none_backend._melts_model_code()
    assert blank_backend._melts_model_code() == 1


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('model_name', ['not-a-model', 'MELTSv1.O.2'])
def test_petthermotools_unknown_model_refuses_before_worker_start(
    monkeypatch,
    tmp_path: Path,
    model_name: str,
) -> None:
    backend = AlphaMELTSBackend(model_name=model_name)

    class Context:
        def Pipe(self, *, duplex: bool):
            assert duplex
            return Endpoint(), Endpoint()

        def Process(self, **_kwargs):
            return Process()

    class Endpoint:
        def close(self):
            pass

        def poll(self, _timeout):
            return True

        def recv(self):
            return ('ok', {})

    starts = []

    class Process:
        def start(self):
            starts.append(True)

        def join(self, timeout=None):
            assert timeout == 0.25
            pass

        def is_alive(self):
            return False

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.multiprocessing.get_context',
        lambda _name: Context(),
    )
    with pytest.raises(AlphaMELTSConfigurationError):
        backend._run_petthermotools_cold(
            'equilibrate_MELTS',
            args=(),
            kwargs={},
            timeout_s=1.0,
        )
    assert starts == []
    assert list(tmp_path.iterdir()) == []


def test_petthermotools_resolver_is_the_model_code_owner() -> None:
    resolver = getattr(simulator_config, 'resolve_alphamelts_python_api_model', None)
    assert callable(resolver), 'Python API model resolver is not implemented yet'

    cases = (
        ('', 1),
        (None, 1),
        ('MELTSv1.0.2', 1),
        ('pMELTS', 2),
        ('MELTSv1.1.0', 3),
        ('MELTSv1.2.0', 4),
    )
    assert resolver("") == (DEFAULT_ALPHAMELTS_MODEL, 1)
    assert resolver(None) == resolver("")
    for model_name, expected_code in cases:
        resolved_model, code = resolver(model_name)
        backend = AlphaMELTSBackend(model_name=model_name)
        _select_python_api_for_test(backend)
        assert code == expected_code
        assert backend._melts_model_code() == code
        assert resolved_model == (model_name or DEFAULT_ALPHAMELTS_MODEL)


@pytest.mark.parametrize(
    'model_name',
    [
        Path('pMELTS'),
        pytest.param(object(), id='object'),
        pytest.param(_StringifiableModel(), id='stringifiable'),
    ],
)
def test_petthermotools_resolver_rejects_non_string_models(model_name) -> None:
    resolver = simulator_config.resolve_alphamelts_python_api_model

    with pytest.raises(ValueError, match='not verified'):
        resolver(model_name)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_petthermotools_backend_uses_the_owner_resolved_code(monkeypatch) -> None:
    backend = AlphaMELTSBackend(model_name='pMELTS')
    backend._import_petthermotools = lambda: object()
    backend._preload_petthermotools_payload = lambda _module: None

    class VaporHelper:
        def initialize(self, _config):
            pass

        def is_available(self):
            return True

    backend._vaporock_helper = VaporHelper()
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.resolve_alphamelts_python_api_model',
        lambda model: (model, 73),
    )

    worker_args = []

    class Worker:
        def __init__(self, **kwargs):
            worker_args.append(kwargs)

        def start(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.WarmEngineWorker',
        lambda **kwargs: Worker(**kwargs),
    )

    assert backend.initialize({'mode': 'python_api', 'warm_worker': True})
    assert worker_args[0]['bootstrap_args'] == (73,)
    assert backend._melts_model_code() == 73


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    'model_name',
    [
        ' pMELTS ',
        ' \t ',
        'not-a-model',
        Path('pMELTS'),
        pytest.param(_StringifiableModel(), id='stringifiable'),
    ],
)
@pytest.mark.parametrize(
    'mode',
    ['python_api', None, 'auto'],
    ids=['requested-api', 'discovered-api', 'explicit-auto'],
)
@pytest.mark.parametrize('warm_worker', [False, True], ids=['cold', 'warm'])
def test_python_api_initialization_refuses_raw_model_before_worker_creation(
    monkeypatch,
    model_name,
    mode,
    warm_worker,
) -> None:
    backend = AlphaMELTSBackend(model_name=model_name)
    imports = []
    workers = []
    backend._import_petthermotools = lambda: imports.append(True) or object()
    backend._preload_petthermotools_payload = lambda _module: None

    class VaporHelper:
        def initialize(self, _config):
            pass

        def is_available(self):
            return True

    backend._vaporock_helper = VaporHelper()
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.WarmEngineWorker',
        lambda **kwargs: workers.append(kwargs),
    )
    monkeypatch.setattr(
        'simulator.engine_local_config.find_alphamelts_binary',
        lambda _root: None,
    )
    backend._find_project_binary = lambda _root: None
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError()),
    )

    with pytest.raises(AlphaMELTSConfigurationError):
        backend.initialize({'mode': mode, 'warm_worker': warm_worker})

    assert imports == []
    assert workers == []
    assert backend._mode is None
    assert backend._pet_available is False
    assert backend._pet_worker is None


@pytest.mark.parametrize(
    ('model_name', 'base_model_keyword'),
    [
        ('', ''),
        (None, 'None'),
        (DEFAULT_ALPHAMELTS_MODEL, DEFAULT_ALPHAMELTS_MODEL),
        ('pMELTS', 'pMELTS'),
        ('MELTSv1.1.0', 'MELTSv1.1.0'),
        ('MELTSv1.2.0', 'MELTSv1.2.0'),
    ],
)
@pytest.mark.parametrize(
    ('operation', 'api_name'),
    [
        ('equilibrium', 'equilibrate_MELTS'),
        ('liquidus_melts', 'findLiq_MELTS'),
        ('liquidus_legacy', 'findLiq'),
        ('decompression', 'isothermal_decompression'),
    ],
)
def test_petthermotools_model_keyword_preserves_base_payload_bytes(
    monkeypatch,
    model_name,
    base_model_keyword,
    operation,
    api_name,
) -> None:
    # Base 05b6309d30cfed84d5e2ecd0467106d5702ce628
    # passed _model directly:
    # blank was "", None was "None", and exact names were passed unchanged
    # on every PetThermoTools API path.
    backend = AlphaMELTSBackend(model_name=model_name)
    _select_python_api_for_test(backend)
    calls = []
    backend._require_petthermotools_runtime = lambda: types.SimpleNamespace(
        **{api_name: lambda **kwargs: None}
    )
    backend._to_petthermotools_liq_comp = lambda comp: comp
    backend._run_petthermotools_isolated = (
        lambda name, **kwargs: calls.append((name, kwargs)) or {}
    )
    backend._parse_petthermotools_result = lambda *_args, **_kwargs: EquilibriumResult(
        status='ok', temperature_C=1400.0, pressure_bar=1.0, fO2_log=-9.0,
        liquid_fraction=1.0,
    )

    if operation == 'equilibrium':
        backend._equilibrate_python(1400.0, {'SiO2': 100.0}, -9.0, 1.0)
    elif operation.startswith('liquidus'):
        backend._find_petthermotools_liquidus_C(
            {'SiO2': 100.0}, pressure_bar=1.0, seed_T_C=1400.0
        )
    else:
        backend._composition_kg_to_wt_pct = lambda _comp: {'SiO2': 100.0}
        backend._domain_gate = lambda *_args, **_kwargs: None
        backend._apply_engine_commissioning = lambda *_args, **_kwargs: {}
        backend._normalize_composition_to_melts_basis = lambda comp: comp
        backend.decompression_path(
            1400.0, 1.0, 0.1, 0.1, composition_kg={'SiO2': 1.0}
        )

    assert calls[0][0] == api_name
    assert calls[0][1]['kwargs']['Model'] == base_model_keyword


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    ('model_name', 'expected_code', 'base_model_keyword'),
    [
        ('', 1, ''),
        (None, 1, 'None'),
        (DEFAULT_ALPHAMELTS_MODEL, 1, DEFAULT_ALPHAMELTS_MODEL),
        ('pMELTS', 2, 'pMELTS'),
        ('MELTSv1.1.0', 3, 'MELTSv1.1.0'),
        ('MELTSv1.2.0', 4, 'MELTSv1.2.0'),
    ],
)
def test_petthermotools_cold_worker_keeps_base_model_payload_and_code(
    monkeypatch,
    model_name,
    expected_code,
    base_model_keyword,
) -> None:
    backend = AlphaMELTSBackend(model_name=model_name)
    _select_python_api_for_test(backend)
    process_calls = []

    class Endpoint:
        def close(self):
            pass

        def poll(self, _timeout):
            return True

        def recv(self):
            return ('ok', {})

    class Process:
        def __init__(self, **kwargs):
            process_calls.append(kwargs)

        def start(self):
            pass

        def join(self, timeout=None):
            pass

        def is_alive(self):
            return False

    class Context:
        def Pipe(self, *, duplex):
            assert duplex
            return Endpoint(), Endpoint()

        def Process(self, **kwargs):
            return Process(**kwargs)

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.multiprocessing.get_context',
        lambda _name: Context(),
    )
    backend._run_petthermotools_cold(
        'findLiq_MELTS', args=(), kwargs={'Model': backend._model}, timeout_s=1.0
    )

    assert process_calls[0]['args'][2] == expected_code
    assert process_calls[0]['args'][4]['Model'] == base_model_keyword


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    ('model_name', 'expected_code'),
    [
        ('pMELTS', 2),
        ('MELTSv1.1.0', 3),
        ('MELTSv1.2.0', 4),
    ],
)
@pytest.mark.parametrize('warm_worker', [False, True], ids=['cold', 'warm'])
def test_decompression_worker_receives_owner_model_code(
    monkeypatch,
    model_name,
    expected_code,
    warm_worker,
) -> None:
    backend = AlphaMELTSBackend(model_name=model_name)
    backend._pet_warm_enabled = warm_worker
    backend._import_petthermotools = lambda: types.SimpleNamespace(
        isothermal_decompression=object()
    )

    def preload(_module):
        backend._pet_melts = object()
        backend._pet_payload_preloaded = True

    backend._preload_petthermotools_payload = preload
    warm_workers = []

    class WarmWorker:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.calls = []
            warm_workers.append(self)

        def start(self):
            pass

        def call(self, request, *, timeout_s):
            self.calls.append((request, timeout_s))
            return {}

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.WarmEngineWorker', WarmWorker
    )
    backend._initialize_petthermotools(require_petthermotools=True)
    backend._domain_gate = lambda *_args, **_kwargs: None
    backend._apply_engine_commissioning = lambda *_args, **_kwargs: {}
    backend._normalize_composition_to_melts_basis = lambda comp: comp
    backend._to_petthermotools_liq_comp = lambda comp: comp
    backend._parse_petthermotools_result = lambda *_args, **_kwargs: EquilibriumResult(
        status='ok', temperature_C=1400.0, pressure_bar=1.0,
        fO2_log=-9.0, liquid_fraction=1.0,
    )

    process_calls = []

    class Endpoint:
        def close(self):
            pass

        def poll(self, _timeout):
            return True

        def recv(self):
            return ('ok', {})

    class Process:
        def __init__(self, **kwargs):
            process_calls.append(kwargs)

        def start(self):
            pass

        def join(self, timeout=None):
            pass

        def is_alive(self):
            return False

    class Context:
        def Pipe(self, *, duplex):
            assert duplex
            return Endpoint(), Endpoint()

        def Process(self, **kwargs):
            return Process(**kwargs)

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.multiprocessing.get_context',
        lambda _name: Context(),
    )

    backend.decompression_path(
        1400.0, 1.0, 0.1, 0.1, composition_kg={'SiO2': 1.0}
    )

    if warm_worker:
        assert warm_workers[0].kwargs['bootstrap_args'] == (expected_code,)
        request = warm_workers[0].calls[0][0]
        assert request['operation'] == 'isothermal_decompression'
    else:
        launch = process_calls[0]['args']
        assert launch[1] == 'isothermal_decompression'
        assert launch[2] == expected_code


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    ('model_name', 'expected_code'),
    [
        ('pMELTS', 2),
        ('MELTSv1.1.0', 3),
        ('MELTSv1.2.0', 4),
    ],
)
def test_warm_petthermotools_bootstrap_preserves_model_code(
    monkeypatch,
    model_name: str,
    expected_code: int,
) -> None:
    loader_calls = []
    module = types.SimpleNamespace(
        MELTSdynamic=lambda code: loader_calls.append(code) or {'code': code},
        equilibrate_MELTS=lambda **kwargs: kwargs,
        __version__='test-stub',
    )
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.importlib.import_module',
        lambda _module_name: module,
    )
    backend = AlphaMELTSBackend(model_name=model_name)
    _select_python_api_for_test(backend)

    resource, _version = _bootstrap_petthermotools_worker(
        backend._melts_model_code()
    )
    result = _handle_petthermotools_request(
        resource,
        {'operation': 'equilibrate_MELTS'},
        None,
    )

    assert resource['model_code'] == expected_code
    assert loader_calls == [expected_code]
    assert result['melts'] == {'code': expected_code}


def test_petthermotools_warm_bootstrap_import_failure_is_typed(monkeypatch):
    from simulator.engine_pool import EngineWorkerRemoteError

    def fail_library_import(module_name):
        if module_name in {'petthermotools', 'PetThermoTools'}:
            raise ModuleNotFoundError('external dependency absent')
        raise AssertionError(f'unexpected import: {module_name}')

    monkeypatch.setattr(
        alphamelts_module.importlib,
        'import_module',
        fail_library_import,
    )

    class BootstrapWorker:
        def call(self, *_args, **_kwargs):
            try:
                _bootstrap_petthermotools_worker(1)
            except Exception as exc:
                raise EngineWorkerRemoteError(
                    type(exc).__name__,
                    str(exc),
                    'bootstrap traceback',
                ) from exc
            raise AssertionError('bootstrap unexpectedly succeeded')

    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._pet_worker = BootstrapWorker()
    backend._require_petthermotools_runtime = lambda: types.SimpleNamespace(
        findLiq_MELTS=lambda **_kwargs: None
    )
    backend._to_petthermotools_liq_comp = lambda comp: comp
    backend._composition_for_liquidus_finder = (
        lambda **_kwargs: {'SiO2': 100.0}
    )

    result = backend.find_liquidus_solidus(composition_kg={'SiO2': 100.0})

    assert result.status == 'unavailable'
    assert result.warnings[0] == (
        'PetThermoTools findLiq failed '
        '(ModuleNotFoundError): external dependency absent'
    )
    assert 'did not return a temperature' in result.warnings[1]


@pytest.mark.parametrize(
    'failure',
    [ImportError, ModuleNotFoundError, KeyError],
)
def test_petthermotools_initial_start_decodes_bootstrap_origin(
    monkeypatch,
    failure,
):
    from simulator.engine_pool import EngineWorkerRemoteError
    from unittest.mock import patch

    def failed_import(_name):
        raise failure('external-init')

    class InitWorker:
        def __init__(self, **kwargs):
            self.bootstrap = kwargs['bootstrap']

        def start(self):
            try:
                with patch.object(
                    alphamelts_module.importlib,
                    'import_module',
                    failed_import,
                ):
                    self.bootstrap(1)
            except Exception as exc:
                raise EngineWorkerRemoteError(
                    type(exc).__name__,
                    str(exc),
                    'review bootstrap traceback',
                ) from exc

        def close(self):
            return None

    backend = AlphaMELTSBackend()
    backend._pet_warm_enabled = True
    backend._import_petthermotools = lambda: types.SimpleNamespace()
    backend._preload_petthermotools_payload = lambda _module: None
    monkeypatch.setattr(
        alphamelts_module,
        'WarmEngineWorker',
        InitWorker,
    )
    if issubclass(failure, ImportError):
        backend._initialize_petthermotools(require_petthermotools=False)
        assert backend._pet_available is False
        assert backend._mode is None
        return
    with pytest.raises(
        alphamelts_module._PetThermoToolsExternalCallFailure
    ) as raised:
        backend._initialize_petthermotools(require_petthermotools=False)
    assert raised.value.exception_class == failure.__name__
    assert 'external-init' in raised.value.message
    assert 'worker initialization failed' not in str(raised.value)


def test_petthermotools_initial_start_propagates_untagged_local_error(
    monkeypatch,
):
    from simulator.engine_pool import EngineWorkerRemoteError

    class InitWorker:
        def __init__(self, **_kwargs):
            return None

        def start(self):
            raise EngineWorkerRemoteError(
                'KeyError',
                "'loader'",
                'local bootstrap preparation',
            )

        def close(self):
            return None

    backend = AlphaMELTSBackend()
    backend._pet_warm_enabled = True
    backend._import_petthermotools = lambda: types.SimpleNamespace()
    backend._preload_petthermotools_payload = lambda _module: None
    monkeypatch.setattr(
        alphamelts_module,
        'WarmEngineWorker',
        InitWorker,
    )
    with pytest.raises(EngineWorkerRemoteError, match='loader'):
        backend._initialize_petthermotools(require_petthermotools=False)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    ('model_name', 'expected_code'),
    [
        ('', 1),
        (None, 1),
        (DEFAULT_ALPHAMELTS_MODEL, 1),
        ('pMELTS', 2),
        ('MELTSv1.1.0', 3),
        ('MELTSv1.2.0', 4),
    ],
)
def test_petthermotools_warm_worker_keeps_base_model_payload_and_code(
    monkeypatch,
    model_name,
    expected_code,
) -> None:
    from simulator.melt_backend.alphamelts import _handle_petthermotools_request

    backend = AlphaMELTSBackend(model_name=model_name)
    backend._pet_warm_enabled = True
    backend._import_petthermotools = lambda: object()
    backend._preload_petthermotools_payload = lambda _module: None
    worker_args = []

    class Worker:
        def __init__(self, **kwargs):
            worker_args.append(kwargs)

        def start(self):
            pass

    monkeypatch.setattr('simulator.melt_backend.alphamelts.WarmEngineWorker', Worker)
    backend._initialize_petthermotools(require_petthermotools=True)
    assert worker_args[0]['bootstrap_args'] == (expected_code,)

    calls = []
    resource = {
        'module': types.SimpleNamespace(
            equilibrate_MELTS=lambda **kwargs: calls.append(kwargs) or {}
        ),
        'loader': lambda code: calls.append(code) or code,
        'model_code': worker_args[0]['bootstrap_args'][0],
    }
    _handle_petthermotools_request(
        resource,
        {
            'operation': 'equilibrate_MELTS',
            'kwargs': {'Model': backend._model},
        },
        None,
    )

    assert calls == [expected_code, {'Model': str(model_name), 'melts': expected_code}]


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('warm', [False, True])
def test_petthermotools_refuses_padded_model_before_worker_construction(
    monkeypatch,
    warm: bool,
) -> None:
    backend = AlphaMELTSBackend(model_name=' pMELTS ')
    workers = []
    if warm:
        backend._pet_warm_enabled = True
        backend._import_petthermotools = lambda: object()
        backend._preload_petthermotools_payload = lambda _module: None
        class Worker:
            def __init__(self, **kwargs):
                workers.append(kwargs)

            def start(self):
                pass

        monkeypatch.setattr(
            'simulator.melt_backend.alphamelts.WarmEngineWorker', Worker
        )
        call = lambda: backend._initialize_petthermotools(
            require_petthermotools=True
        )
    else:
        monkeypatch.setattr(
            'simulator.melt_backend.alphamelts.multiprocessing.get_context',
            lambda _name: pytest.fail('cold worker context created before refusal'),
        )
        call = lambda: backend._run_petthermotools_cold(
            'equilibrate_MELTS', args=(), kwargs={'Model': backend._model},
            timeout_s=1.0,
        )

    with pytest.raises(AlphaMELTSConfigurationError):
        call()

    assert workers == []


def test_alphamelts_python_failures_mark_backend_unavailable():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)

    with pytest.raises(ImportError, match='not preloaded'):
        backend._equilibrate_python(
            1600.0,
            {
                'SiO2': 50.0,
                'Al2O3': 15.0,
                'FeO': 10.0,
                'MgO': 10.0,
                'CaO': 10.0,
                'Na2O': 5.0,
            },
            -9.0,
            1e-6,
        )

    assert backend.is_available() is False


def test_alphamelts_python_liquidus_finder_uses_findliq_gate():
    class FakeFinderBackend(AlphaMELTSBackend):
        def __init__(self):
            super().__init__()
            self._mode = 'python_api'

        def _find_petthermotools_liquidus_C(self, comp_wt, *, pressure_bar, seed_T_C):
            return 1300.0, ()

        def equilibrate(self, temperature_C, **kwargs):
            frac = max(0.0, min(1.0, (float(temperature_C) - 1000.0) / 300.0))
            return EquilibriumResult(
                temperature_C=float(temperature_C),
                pressure_bar=float(kwargs.get('pressure_bar', 1e-6)),
                liquid_fraction=frac,
                phases_present=['liq'] if frac > 0.0 else ['ol'],
                phase_masses_kg={'liq': frac, 'ol': 1.0 - frac},
                status='ok',
            )

    backend = FakeFinderBackend()
    result = backend.find_liquidus_solidus(
        composition_kg={
            'SiO2': 49.0,
            'TiO2': 1.5,
            'Al2O3': 14.0,
            'FeO': 10.0,
            'Fe2O3': 1.0,
            'MgO': 9.0,
            'CaO': 11.0,
            'Na2O': 2.5,
            'K2O': 0.8,
            'Cr2O3': 0.2,
            'MnO': 0.2,
            'P2O5': 0.3,
        },
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == 'ok'
    assert result.solidus_T_C == pytest.approx(1000.0, abs=1.0)
    assert result.liquidus_T_C == pytest.approx(1300.0, abs=1.0)


def test_thermoengine_liquidus_scan_records_absolute_sample_targets(monkeypatch):
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    sampled_targets = []

    class FakeTransport:
        def equilibrate(
            self,
            *,
            temperature_C,
            pressure_bar,
            comp_wt,
            fO2_log,
            warnings,
        ):
            temperature_C = float(temperature_C)
            sampled_targets.append((temperature_C, float(fO2_log)))
            liquid_fraction = max(
                0.0,
                min(1.0, (temperature_C - 1000.0) / 300.0),
            )
            return ThermoEnginePayload(
                phases_present=('Liquid', 'Olivine'),
                phase_masses_kg={
                    'Liquid': liquid_fraction,
                    'Olivine': 1.0 - liquid_fraction,
                },
                liquid_fraction=liquid_fraction,
                liquid_composition_wt_pct={'SiO2': 100.0},
                solved_fO2_log=float(fO2_log),
            )

    backend._thermoengine_transport = FakeTransport()
    monkeypatch.setattr(
        backend,
        '_activities_times_antoine_or_fail',
        lambda *_args, **_kwargs: {},
    )

    result = backend.find_liquidus_solidus(
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1400.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == 'ok'
    assert len(sampled_targets) > 6
    assert all(target == -9.0 for _temperature_C, target in sampled_targets)
    assert any(
        not math.isclose(
            (temperature_C - 900.0) / 100.0,
            round((temperature_C - 900.0) / 100.0),
            rel_tol=0.0,
            abs_tol=1.0e-9,
        )
        for temperature_C, _target in sampled_targets
    ), 'the transport fake must observe bisection samples as well as the coarse scan'


def test_thermoengine_liquidus_scan_evaluates_buffer_offset_per_sample():
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    sampled_targets = []

    class FakeTransport:
        def equilibrate(
            self,
            *,
            temperature_C,
            pressure_bar,
            comp_wt,
            fO2_log,
            warnings,
        ):
            temperature_C = float(temperature_C)
            target = float(fO2_log)
            sampled_targets.append((temperature_C, target))
            liquid_fraction = max(
                0.0,
                min(1.0, (temperature_C - 1000.0) / 300.0),
            )
            return ThermoEnginePayload(
                phases_present=('Liquid', 'Olivine'),
                phase_masses_kg={
                    'Liquid': liquid_fraction,
                    'Olivine': 1.0 - liquid_fraction,
                },
                liquid_fraction=liquid_fraction,
                liquid_composition_wt_pct={'SiO2': 100.0},
                solved_fO2_log=target,
            )

    backend._thermoengine_transport = FakeTransport()
    backend._activities_times_antoine_or_fail = lambda *_args, **_kwargs: {}
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, -0.75)

    result = backend.find_liquidus_solidus(
        composition_kg=_melts_domain_composition(),
        fO2_log=state.log_fO2_at(REDOX_STATE_REFERENCE_T_K),
        redox_state=state,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1400.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == 'ok'
    assert len(sampled_targets) > 6
    for temperature_C, target in sampled_targets:
        assert target == state.log_fO2_at(temperature_C + 273.15)
    assert len({target for _temperature_C, target in sampled_targets}) > 1


def test_thermoengine_liquidus_state_receives_kelvin_for_each_sample():
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    sampled_targets = []
    absolute = RedoxState.absolute(-9.0)

    class RecordingAbsoluteState:
        kind = 'absolute'

        def __init__(self):
            self.temperatures_K = []

        def log_fO2_at(self, temperature_K):
            self.temperatures_K.append(temperature_K)
            return absolute.log_fO2_at(temperature_K)

    class FakeTransport:
        def equilibrate(
            self,
            *,
            temperature_C,
            pressure_bar,
            comp_wt,
            fO2_log,
            warnings,
        ):
            temperature_C = float(temperature_C)
            target = float(fO2_log)
            sampled_targets.append((temperature_C, target))
            liquid_fraction = max(
                0.0,
                min(1.0, (temperature_C - 1000.0) / 300.0),
            )
            return ThermoEnginePayload(
                phases_present=('Liquid', 'Olivine'),
                phase_masses_kg={
                    'Liquid': liquid_fraction,
                    'Olivine': 1.0 - liquid_fraction,
                },
                liquid_fraction=liquid_fraction,
                liquid_composition_wt_pct={'SiO2': 100.0},
                solved_fO2_log=target,
            )

    backend._thermoengine_transport = FakeTransport()
    backend._activities_times_antoine_or_fail = lambda *_args, **_kwargs: {}
    state = RecordingAbsoluteState()

    result = backend.find_liquidus_solidus(
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        redox_state=state,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1400.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == 'ok'
    assert all(target == -9.0 for _temperature_C, target in sampled_targets)
    sample_temperatures_K = [
        temperature_C + 273.15
        for temperature_C, _target in sampled_targets
    ]
    assert state.temperatures_K == [
        REDOX_STATE_REFERENCE_T_K,
        *sample_temperatures_K,
    ]


def test_petthermotools_liquidus_scan_checks_absolute_fo2_per_sample():
    def backend_for_echo(solved_fO2_log):
        backend = AlphaMELTSBackend()
        _select_python_api_for_test(backend)
        backend._pet_melts = object()
        backend._pet_payload_preloaded = True
        backend._pet_module = types.SimpleNamespace()
        backend._vaporock_available = True
        backend._vapor_pressures_via_vaporock_or_antoine = (
            lambda *_args, **_kwargs: ({'Na': 1.0}, 'fake_vaporock')
        )
        backend._find_petthermotools_liquidus_C = (
            lambda *_args, **_kwargs: (1300.0, ())
        )
        api_calls = []
        echo_targets = []

        def fake_petthermotools(operation, *, args=(), kwargs=None):
            call_kwargs = dict(kwargs or {})
            api_calls.append((operation, call_kwargs))
            temperature_C = float(call_kwargs['T_C'])
            liquid_fraction = max(
                0.0,
                min(1.0, (temperature_C - 1000.0) / 300.0),
            )
            return {
                'Conditions': {
                    'mass': 100.0,
                    'P_bar': 1.0,
                    'fO2_log': solved_fO2_log,
                },
                'liquid1': {'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
                'liquid1_prop': {'mass': 100.0 * liquid_fraction},
                'olivine1': {'SiO2': 40.0, 'MgO': 50.0},
                'olivine1_prop': {'mass': 100.0 * (1.0 - liquid_fraction)},
            }, {}

        backend._run_petthermotools_isolated = fake_petthermotools
        parse = backend._parse_petthermotools_result

        def record_echo_target(results, **kwargs):
            echo_targets.append((
                float(kwargs['temperature_C']),
                float(kwargs['fO2_log']),
            ))
            return parse(results, **kwargs)

        backend._parse_petthermotools_result = record_echo_target
        return backend, api_calls, echo_targets

    backend, api_calls, echo_targets = backend_for_echo(-9.0)
    result = backend.find_liquidus_solidus(
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1400.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == 'ok'
    assert len(echo_targets) > 6
    assert all(target == -9.0 for _temperature_C, target in echo_targets)
    assert all(
        operation == 'equilibrate_MELTS' and 'fO2_log' not in call_kwargs
        for operation, call_kwargs in api_calls
    ), 'PetThermoTools gets no requested fO2 control; this is an echo check'

    mismatched_backend, _api_calls, mismatched_targets = backend_for_echo(-8.0)
    mismatch = mismatched_backend.find_liquidus_solidus(
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=900.0,
        max_T_C=1400.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )
    assert mismatch.status == 'out_of_domain'
    assert mismatched_targets == [(900.0, -9.0)]


def test_petthermotools_liquidus_rejects_buffer_offset_before_findliq():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    findliq_calls = []
    backend._require_petthermotools_runtime = lambda: types.SimpleNamespace(
        findLiq=lambda *_args, **_kwargs: None,
    )
    backend._run_petthermotools_isolated = (
        lambda operation, **_kwargs: findliq_calls.append(operation) or None
    )
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, -0.75)

    result = backend.find_liquidus_solidus(
        composition_kg=_melts_domain_composition(),
        fO2_log=state.log_fO2_at(REDOX_STATE_REFERENCE_T_K),
        redox_state=state,
        pressure_bar=1.0,
    )

    assert result.status == 'unavailable'
    assert result.diagnostics == {
        'reason': 'redox_state_not_expressible',
    }
    assert findliq_calls == []


def test_alphamelts_liquidus_propagates_local_result_processing_error():
    class ParsedResult:
        status = 'ok'
        warnings = ()
        diagnostics = {}

        @property
        def liquid_fraction(self):
            raise KeyError('local result-field defect')

    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._composition_for_liquidus_finder = (
        lambda **_kwargs: {'SiO2': 100.0}
    )
    backend._find_petthermotools_liquidus_C = (
        lambda *_args, **_kwargs: (1000.0, ())
    )
    backend.equilibrate = lambda *_args, **_kwargs: ParsedResult()

    with pytest.raises(KeyError, match='local result-field defect'):
        backend.find_liquidus_solidus(composition_kg={'SiO2': 100.0})


def test_alphamelts_liquidus_propagates_sampler_wrapper_key_error():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._composition_for_liquidus_finder = (
        lambda **_kwargs: {'SiO2': 100.0}
    )
    backend._find_petthermotools_liquidus_C = (
        lambda *_args, **_kwargs: (1000.0, ())
    )

    def equilibrate(*_args, **_kwargs):
        raise KeyError('review-local')

    backend.equilibrate = equilibrate

    with pytest.raises(KeyError, match='review-local'):
        backend.find_liquidus_solidus(
            composition_kg={'SiO2': 1},
            min_T_C=800,
            max_T_C=1000,
        )


def test_alphamelts_liquidus_propagates_sampler_wrapper_runtime_error():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._composition_for_liquidus_finder = (
        lambda **_kwargs: {'SiO2': 100.0}
    )
    backend._find_petthermotools_liquidus_C = (
        lambda *_args, **_kwargs: (1000.0, ())
    )

    def equilibrate(*_args, **_kwargs):
        raise RuntimeError('review-local-runtime')

    backend.equilibrate = equilibrate

    with pytest.raises(RuntimeError, match='review-local-runtime'):
        backend.find_liquidus_solidus(
            composition_kg={'SiO2': 1},
            min_T_C=800,
            max_T_C=1000,
        )


def test_alphamelts_liquidus_projects_tagged_engine_runtime_failure():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._composition_for_liquidus_finder = (
        lambda **_kwargs: {'SiO2': 100.0}
    )
    backend._find_petthermotools_liquidus_C = (
        lambda *_args, **_kwargs: (1000.0, ())
    )

    def equilibrate(*_args, **_kwargs):
        raise alphamelts_module._PetThermoToolsExternalCallFailure(
            'RuntimeError',
            'solver iteration failed',
        )

    backend.equilibrate = equilibrate
    result = backend.find_liquidus_solidus(
        composition_kg={'SiO2': 1},
        min_T_C=800,
        max_T_C=1000,
    )

    assert result.status == 'not_converged'
    assert result.liquidus_T_C is None
    assert result.diagnostics['exception_class'] == (
        '_PetThermoToolsExternalCallFailure'
    )
    assert result.diagnostics['exception_message'] == (
        'RuntimeError: solver iteration failed'
    )
    assert result.diagnostics['backend_failure_category'] == 'not_converged'


def test_alphamelts_python_liquidus_finder_requires_findliq_call():
    """python_api must call findLiq. Skipping the call leaves this test red.

    The reported liquidus is still the frac-M bisection. findLiq is the
    cross-check: a result that disagrees with bisection has to warn.
    """

    class FakeFinderBackend(AlphaMELTSBackend):
        def __init__(self):
            super().__init__()
            self._mode = 'python_api'
            self.findliq_calls = 0

        def _find_petthermotools_liquidus_C(self, comp_wt, *, pressure_bar, seed_T_C):
            self.findliq_calls += 1
            return 1200.0, ()

        def equilibrate(self, temperature_C, **kwargs):
            frac = max(0.0, min(1.0, (float(temperature_C) - 1000.0) / 300.0))
            return EquilibriumResult(
                temperature_C=float(temperature_C),
                pressure_bar=float(kwargs.get('pressure_bar', 1e-6)),
                liquid_fraction=frac,
                phases_present=['liq'] if frac > 0.0 else ['ol'],
                phase_masses_kg={'liq': frac, 'ol': 1.0 - frac},
                status='ok',
            )

    backend = FakeFinderBackend()
    result = backend.find_liquidus_solidus(
        composition_kg={
            'SiO2': 49.0,
            'TiO2': 1.5,
            'Al2O3': 14.0,
            'FeO': 10.0,
            'Fe2O3': 1.0,
            'MgO': 9.0,
            'CaO': 11.0,
            'Na2O': 2.5,
            'K2O': 0.8,
            'Cr2O3': 0.2,
            'MnO': 0.2,
            'P2O5': 0.3,
        },
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert backend.findliq_calls == 1
    assert result.status == 'ok'
    assert result.liquidus_T_C == pytest.approx(1300.0, abs=1.0)
    assert any('findLiq differs' in warning for warning in result.warnings)


def test_alphamelts_python_findliq_none_is_unavailable_without_bisection():
    class FakeFinderBackend(AlphaMELTSBackend):
        def __init__(self):
            super().__init__()
            self._mode = 'python_api'
            self.findliq_calls = 0

        def _find_petthermotools_liquidus_C(self, comp_wt, *, pressure_bar, seed_T_C):
            self.findliq_calls += 1
            return None, ('PetThermoTools findLiq did not return a temperature',)

        def equilibrate(self, temperature_C, **kwargs):
            raise AssertionError('bisection must not run when findLiq returns None')

    backend = FakeFinderBackend()
    result = backend.find_liquidus_solidus(
        composition_kg={'SiO2': 50.0, 'Al2O3': 15.0, 'MgO': 15.0, 'CaO': 20.0},
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert backend.findliq_calls == 1
    assert result.status == 'unavailable'
    assert any('did not return a temperature' in warning for warning in result.warnings)


def test_alphamelts_python_liquidus_timeout_marks_backend_unavailable():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._pet_module = types.SimpleNamespace(
        findLiq_MELTS=lambda **_kwargs: None
    )
    backend._pet_payload_preloaded = True
    backend._pet_melts = object()

    def raise_timeout(*_args, **_kwargs):
        raise AlphaMELTSSubprocessContractError('timed out')

    backend._run_petthermotools_isolated = raise_timeout

    with pytest.raises(AlphaMELTSSubprocessContractError):
        backend._find_petthermotools_liquidus_C(
            _melts_domain_composition(),
            pressure_bar=1.0,
            seed_T_C=1200.0,
        )

    assert backend.is_available() is False


def test_petthermotools_liquidus_propagates_local_composition_error():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._require_petthermotools_runtime = lambda: types.SimpleNamespace(
        findLiq_MELTS=lambda **_kwargs: None
    )

    def fail_local(_comp):
        raise KeyError('local composition conversion')

    backend._to_petthermotools_liq_comp = fail_local
    with pytest.raises(KeyError, match='local composition conversion'):
        backend._find_petthermotools_liquidus_C(
            {'SiO2': 100.0}, pressure_bar=1.0, seed_T_C=1200.0
        )


@pytest.mark.parametrize('failure_type', [RuntimeError, ImportError])
def test_petthermotools_liquidus_failure_notice_keeps_exception_class(
    failure_type,
):
    from simulator.engine_pool import EngineWorkerRemoteError

    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._require_petthermotools_runtime = lambda: types.SimpleNamespace(
        findLiq_MELTS=lambda **_kwargs: None
    )
    backend._to_petthermotools_liq_comp = lambda comp: comp

    class FailedWorker:
        def call(self, *_args, **_kwargs):
            raise EngineWorkerRemoteError(
                alphamelts_module._PetThermoToolsExternalCallFailure.__name__,
                f'{failure_type.__name__}: engine failed',
                'external call traceback',
            )

    backend._pet_worker = FailedWorker()
    temperature, warnings = backend._find_petthermotools_liquidus_C(
        {'SiO2': 100.0}, pressure_bar=1.0, seed_T_C=1200.0
    )
    assert temperature is None
    assert warnings == (
        f'PetThermoTools findLiq failed ({failure_type.__name__}): engine failed',
    )


def test_petthermotools_liquidus_propagates_worker_resource_lookup_error():
    from simulator.engine_pool import EngineWorkerRemoteError

    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._require_petthermotools_runtime = lambda: types.SimpleNamespace(
        findLiq_MELTS=lambda **_kwargs: None
    )
    backend._to_petthermotools_liq_comp = lambda comp: comp

    class FailedWorker:
        def call(self, request, **_kwargs):
            resource = {
                'module': types.SimpleNamespace(
                    findLiq_MELTS=lambda **_kwargs: None
                ),
                'model_code': 1,
            }
            try:
                alphamelts_module._handle_petthermotools_request(
                    resource,
                    request,
                    None,
                )
            except Exception as exc:
                raise EngineWorkerRemoteError(
                    type(exc).__name__,
                    str(exc),
                    'request resource lookup raised KeyError',
                ) from exc
            raise AssertionError('request unexpectedly succeeded')

    backend._pet_worker = FailedWorker()
    with pytest.raises(
        EngineWorkerRemoteError,
        match='loader',
    ):
        backend._find_petthermotools_liquidus_C(
            {'SiO2': 100.0}, pressure_bar=1.0, seed_T_C=1200.0
        )


@pytest.mark.parametrize('missing_key', ['loader', 'model_code', 'module'])
def test_petthermotools_request_propagates_local_resource_lookup_error(
    missing_key,
):
    resource = {
        'module': types.SimpleNamespace(
            findLiq_MELTS=lambda **_kwargs: None
        ),
        'loader': lambda _model_code: object(),
        'model_code': 1,
    }
    del resource[missing_key]

    with pytest.raises(KeyError, match=missing_key):
        _handle_petthermotools_request(
            resource,
            {
                'operation': 'findLiq_MELTS',
                'args': (),
                'kwargs': {},
            },
            None,
        )


def test_petthermotools_liquidus_worker_timeout_is_typed_notice():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._require_petthermotools_runtime = lambda: types.SimpleNamespace(
        findLiq_MELTS=lambda **_kwargs: None
    )
    backend._to_petthermotools_liq_comp = lambda comp: comp

    class TimedOutWorker:
        def call(self, *_args, **_kwargs):
            raise EngineWorkerTimeout(
                'PetThermoTools native operation', 1.0, phase='call'
            )

    backend._pet_worker = TimedOutWorker()
    temperature, warnings = backend._find_petthermotools_liquidus_C(
        {'SiO2': 100.0}, pressure_bar=1.0, seed_T_C=1200.0
    )
    assert temperature is None
    assert warnings == (
        'PetThermoTools findLiq failed '
        '(EngineWorkerTimeout): PetThermoTools native operation '
        'call exceeded hard timeout of 1s',
    )


def test_petthermotools_liquidus_worker_exit_keeps_typed_failure():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._require_petthermotools_runtime = lambda: types.SimpleNamespace(
        findLiq_MELTS=lambda **_kwargs: None
    )
    backend._to_petthermotools_liq_comp = lambda comp: comp

    class ExitedWorker:
        def call(self, *_args, **_kwargs):
            raise RuntimeError('worker exited without a result')

    backend._pet_worker = ExitedWorker()
    with pytest.raises(AlphaMELTSSubprocessContractError) as captured:
        backend._find_petthermotools_liquidus_C(
            {'SiO2': 100.0}, pressure_bar=1.0, seed_T_C=1200.0
        )
    assert captured.value.backend_failure_category == 'engine_crash'


def test_petthermotools_request_tags_engine_call_exception():
    def fail_external(**_kwargs):
        raise KeyError('PetThermoTools engine key')

    resource = {
        'module': types.SimpleNamespace(findLiq_MELTS=fail_external),
        'loader': lambda _model_code: object(),
        'model_code': 1,
    }
    with pytest.raises(
        alphamelts_module._PetThermoToolsExternalCallFailure,
    ) as captured:
        alphamelts_module._handle_petthermotools_request(
            resource,
            {
                'operation': 'findLiq_MELTS',
                'args': (),
                'kwargs': {},
            },
            None,
        )

    assert captured.value.exception_class == 'KeyError'
    assert captured.value.message == "'PetThermoTools engine key'"


def test_first_row_mapping_propagates_table_access_key_error():
    class BrokenTable:
        @property
        def iloc(self):
            raise KeyError('table access defect')

    with pytest.raises(KeyError, match='table access defect'):
        AlphaMELTSBackend()._first_row_mapping(BrokenTable())


def test_activity_from_coefficients_pins_mixed_oxide_projection():
    activities, gammas = AlphaMELTSBackend()._activities_from_coefficients(
        {'SiO2': 1.0, 'FeO': 1.0},
        {'SiO2': 70.0, 'FeO': 30.0},
    )

    assert activities == {
        'SiO2': 0.736152890184833,
        'FeO': 0.26384710981516696,
    }
    assert gammas == {'SiO2': 1.0, 'FeO': 1.0}


def test_activity_from_suffixed_coefficients_uses_canonical_oxide_key():
    backend = AlphaMELTSBackend()
    composition = {'SiO2': 100.0}
    result = backend._parse_petthermotools_result(
        ({
            'Conditions': {'mass': 100.0},
            'liquid1': composition,
            'liquid1_prop': {'mass': 100.0},
            'activity_coefficients': {'SiO2_Liq': 0.5},
        }, {}),
        temperature_C=1600.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt=composition,
        total_input_kg=1.0,
    )

    assert result.activity_coefficients == {'SiO2': pytest.approx(0.5)}
    assert result.diagnostics['diagnostic_reported_activities'] == {
        'SiO2_Liq': pytest.approx(0.5),
    }


def test_activities_from_coefficients_propagates_formula_resolution_key_error(
    monkeypatch,
):
    def fail_resolution(*_args, **_kwargs):
        raise KeyError('formula resolution defect')

    monkeypatch.setattr(
        alphamelts_module,
        'resolve_species_formula',
        fail_resolution,
    )
    with pytest.raises(KeyError, match='formula resolution defect'):
        AlphaMELTSBackend()._activities_from_coefficients(
            {'SiO2': 1.0}, {'SiO2': 50.0}
        )


@pytest.mark.parametrize(
    ('phase_masses_kg', 'liquid_fraction', 'message'),
    [
        ({'liquid': math.inf, 'olivine': 1.0}, None, 'phase_mass_invalid'),
        ({'liquid': 0.8, 'olivine': 0.2}, math.nan, 'liquid_fraction_invalid'),
        ({}, None, 'liquid_fraction_missing'),
        ({'liquid': 0.8, 'olivine': 0.2}, 0.1, 'liquid_fraction_mismatch'),
    ],
)
def test_alphamelts_ok_result_requires_finite_phase_mass_fraction(
    phase_masses_kg,
    liquid_fraction,
    message,
):
    backend = AlphaMELTSBackend()

    with pytest.raises(LiquidFractionInvalidError, match=message):
        backend._emit_equilibrium_result(
            temperature_C=1200.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
            phases_present=list(phase_masses_kg),
            phase_masses_kg=phase_masses_kg,
            liquid_fraction=liquid_fraction,
            status='ok',
        )


def test_alphamelts_subprocess_liquidus_finder_selects_native_mode():
    class FakeFinderBackend(AlphaMELTSBackend):
        def __init__(self):
            super().__init__()
            self._mode = 'subprocess'

        def equilibrate(self, temperature_C, **kwargs):
            assert kwargs['subprocess_run_mode'] is (
                AlphaMELTSSubprocessRunMode.LIQUIDUS_FINDER
            )
            return EquilibriumResult(
                temperature_C=1300.0,
                pressure_bar=float(kwargs.get('pressure_bar', 1e-6)),
                liquid_fraction=1.0,
                phases_present=['liq'],
                phase_masses_kg={'liq': 1.0},
                liquidus_T_C=1300.0,
                status='ok',
            )

    backend = FakeFinderBackend()

    result = backend.find_liquidus_solidus(
        composition_kg={'SiO2': 50.0, 'Al2O3': 15.0, 'MgO': 15.0, 'CaO': 20.0},
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert result.status == 'ok'
    assert result.solidus_T_C is None
    assert result.liquidus_T_C == pytest.approx(1300.0, abs=1.0)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_liquidus_pins_single_absolute_melts_request(
    monkeypatch,
):
    backend, _captured_env, _unused_launches = _prepare_subprocess_launch_probe(
        monkeypatch,
        model_name='',
    )
    seen = {}
    runs = []

    def fake_run(args, **kwargs):
        runs.append(list(args))
        seen['args'] = list(args)
        seen['input_melts'] = (
            Path(kwargs['cwd']) / 'input.melts'
        ).read_text()
        seen['menu_input'] = kwargs['input']
        return types.SimpleNamespace(
            returncode=-signal.SIGABRT,
            stdout='',
            stderr='',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )

    backend.find_liquidus_solidus(
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=800.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
        tolerance_C=1.0,
    )

    assert len(runs) == 1
    assert len(seen['args']) == 2
    assert seen['args'][-1] == '1'
    assert 'input.melts' in seen['menu_input']
    lines = seen['input_melts'].splitlines()
    assert 'Log fO2 Path: Absolute' in lines
    offset_line = next(line for line in lines if line.startswith('Log fO2 Offset:'))
    assert float(offset_line.split(':', 1)[1]) == -9.0


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_liquidus_refuses_buffer_offset(monkeypatch):
    backend, _captured_env, launches = _prepare_subprocess_launch_probe(
        monkeypatch,
        model_name='',
    )
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, -0.75)

    result = backend.find_liquidus_solidus(
        composition_kg=_melts_domain_composition(),
        fO2_log=state.log_fO2_at(REDOX_STATE_REFERENCE_T_K),
        redox_state=state,
        pressure_bar=1.0,
    )

    assert result.status == 'unavailable'
    assert result.diagnostics == {
        'reason': 'redox_state_not_expressible',
    }
    assert launches == []


def _melts_domain_composition() -> dict[str, float]:
    return {
        'SiO2': 49.0,
        'Al2O3': 15.0,
        'FeO': 10.0,
        'Fe2O3': 1.0,
        'MgO': 10.0,
        'CaO': 10.0,
        'Na2O': 5.0,
    }


def _prepare_subprocess_launch_probe(
    monkeypatch,
    *,
    model_name: str,
    ambient_calc_mode: str | None = None,
):
    backend = AlphaMELTSBackend(model_name=model_name)
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    backend._engine_version = 'captured-test'
    captured = {}
    launches = []

    if ambient_calc_mode is None:
        monkeypatch.delenv('ALPHAMELTS_CALC_MODE', raising=False)
    else:
        monkeypatch.setenv('ALPHAMELTS_CALC_MODE', ambient_calc_mode)

    def fake_run(_args, **kwargs):
        launches.append(kwargs)
        captured.update(kwargs['env'])
        return types.SimpleNamespace(returncode=-signal.SIGABRT, stdout='', stderr='')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    return backend, captured, launches


def _invoke_subprocess_probe(backend):
    return backend._equilibrate_subprocess(
        1400.0,
        _melts_domain_composition(),
        -9.0,
        1.0,
        total_input_kg=100.0,
        run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
    )


def test_subprocess_model_resolver_maps_default_model_to_verified_mode():
    model, mode = resolve_alphamelts_subprocess_model("")

    assert model == DEFAULT_ALPHAMELTS_MODEL
    assert mode == "MELTS"


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_blank_and_explicit_default_launch_the_same_resolved_mode(monkeypatch):
    blank_backend, blank_env, _ = _prepare_subprocess_launch_probe(
        monkeypatch,
        model_name="",
    )
    _invoke_subprocess_probe(blank_backend)
    explicit_backend, explicit_env, _ = _prepare_subprocess_launch_probe(
        monkeypatch,
        model_name=DEFAULT_ALPHAMELTS_MODEL,
    )
    _invoke_subprocess_probe(explicit_backend)

    _resolved_model, expected_mode = resolve_alphamelts_subprocess_model("")
    assert blank_env["ALPHAMELTS_CALC_MODE"] == expected_mode
    assert explicit_env["ALPHAMELTS_CALC_MODE"] == expected_mode
    assert blank_env["ALPHAMELTS_CALC_MODE"] == explicit_env[
        "ALPHAMELTS_CALC_MODE"
    ]


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_unverified_subprocess_model_refuses_before_launch(monkeypatch):
    backend, _captured, launches = _prepare_subprocess_launch_probe(
        monkeypatch,
        model_name="pMELTS",
    )

    with pytest.raises(AlphaMELTSSubprocessContractError) as excinfo:
        _invoke_subprocess_probe(backend)

    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_MODEL_UNVERIFIED
    )
    assert launches == []


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_none_subprocess_model_keeps_its_existing_refusal(monkeypatch):
    backend, _captured, launches = _prepare_subprocess_launch_probe(
        monkeypatch,
        model_name=None,
    )

    with pytest.raises(AlphaMELTSSubprocessContractError) as excinfo:
        _invoke_subprocess_probe(backend)

    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_MODEL_UNVERIFIED
    )
    assert launches == []


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_conflicting_ambient_calc_mode_refuses_before_launch(monkeypatch):
    backend, _captured, launches = _prepare_subprocess_launch_probe(
        monkeypatch,
        model_name="",
        ambient_calc_mode="pMELTS",
    )

    with pytest.raises(AlphaMELTSSubprocessContractError) as excinfo:
        _invoke_subprocess_probe(backend)

    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_CALC_MODE_MISMATCH
    )
    assert launches == []


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_agreeing_ambient_calc_mode_passes_to_subprocess(monkeypatch):
    backend, captured, launches = _prepare_subprocess_launch_probe(
        monkeypatch,
        model_name="",
        ambient_calc_mode="MELTS",
    )

    _invoke_subprocess_probe(backend)

    _resolved_model, expected_mode = resolve_alphamelts_subprocess_model("")
    assert len(launches) == 1
    assert captured["ALPHAMELTS_CALC_MODE"] == expected_mode


def _system_main_fixture(
    *,
    temperature_C: float,
    fO2_log: float = -9.0,
    density_g_cm3: float = 2.638918,
    log10_viscosity_poise: float = 1.409,
    system_mass_g: float = 100.0,
) -> str:
    return (
        "System Thermodynamic Data:\n"
        "index Pressure Temperature mass F phi H S V Cp dVdP*10^6 "
        "dVdT*10^6 fO2(absolute) fO2-9.0) rhol rhos viscosity aH2O chisqr\n"
        f"1 1.00 {temperature_C:.6f} {system_mass_g:.9g} 1 1 -1 1 1 1 0 0 "
        f"{fO2_log:.6f} 0 {density_g_cm3:.6f} 0 "
        f"{log10_viscosity_poise:.6f} n/a n/a\n"
    )


def _assert_no_fo2_or_qfm_publication(result, *, reason: str) -> None:
    payload = dataclasses.asdict(result)

    def check(value, *, key: str = "") -> None:
        key_folded = key.casefold()
        if key in {"fO2_output_status", "fO2_output_status_reason"}:
            return
        if any(token in key_folded for token in ("fo2", "qfm", "buffer")):
            assert value is None, f"published {key}={value!r}"
            return
        if isinstance(value, dict):
            for nested_key, nested_value in value.items():
                check(nested_value, key=str(nested_key))
        elif isinstance(value, (list, tuple)):
            for nested_value in value:
                check(nested_value, key=key)

    check(payload)
    check(result.diagnostics)
    assert result.diagnostics["fO2_output_status"] == "not_reported"
    assert result.diagnostics["fO2_output_status_reason"] == reason


def _parse_subprocess_fixture(
    backend: AlphaMELTSBackend,
    output: str,
    *,
    temperature_C: float,
    pressure_bar: float = 1.0,
    total_input_kg: float = 0.1,
    system_output: str | None = None,
    table_outputs: dict[str, str] | None = None,
    fO2_log: float = -9.0,
):
    return backend._parse_single_point_stdout(
        output,
        requested_temperature_C=temperature_C,
        pressure_bar=pressure_bar,
        fO2_log=fO2_log,
        total_input_kg=total_input_kg,
        run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
        system_output=(
            _system_main_fixture(temperature_C=temperature_C)
            if system_output is None
            else system_output
        ),
        fO2_constraint={"path": "Absolute", "offset": fO2_log},
        table_outputs=table_outputs,
    )


def test_alphamelts_full_table_suite_parsers_capture_all_liquid_and_solids():
    backend = AlphaMELTSBackend()
    system = (
        "System Thermodynamic Data:\n"
        "index Pressure Temperature mass F phi H S V Cp dVdP*10^6 "
        "dVdT*10^6 fO2-(QFM) fO2(absolute) rhol rhos viscosity aH2O chisqr\n"
        "1 1.00 1317.97 100.000002 1.0 1.0 -1059377.10 268.91 "
        "34.56 143.47 -183.54 2897.97 -4.229 -11.301 2.893824 "
        "n/a 1.095 n/a n/a\n"
    )
    phase = (
        "index 1 Pressure 1.00 Temperature 1100.00 SiO2 FeO MgO\n"
        "liquid1 27.5 -298226.6 72.42 10.0 38.55 2.169 46.5 17.4 3.9\n"
        "olivine0 15.2 -181990.7 35.41 4.56 18.46 "
        "(Mg0.8Fe0.2)2SiO4 38.9 19.7 40.8\n"
    )
    solid_empty = (
        "Solid Composition:\n"
        "index Pressure Temperature mass SiO2 FeO MgO\n"
        "1 1.00 1400.00 0.000000 ---\n"
    )
    solid_partial = (
        "Solid Composition:\n"
        "index Pressure Temperature mass SiO2 FeO MgO\n"
        "1 1.00 1100.00 15.2 38.9 19.7 40.8\n"
    )
    bulk = (
        "Bulk Composition:\n"
        "index Pressure Temperature mass SiO2 FeO MgO\n"
        "1 1.00 1100.00 42.7 49.0 10.0 10.0\n"
    )
    liquid = (
        "Liquid Composition:\n"
        "index Pressure Temperature mass SiO2 FeO MgO\n"
        "1 1.00 1100.00 27.5 46.5 17.4 3.9\n"
    )

    system_values = backend._parse_system_main_output(system)
    assert system_values['fO2_value'] == pytest.approx(-11.301)
    assert system_values['system_enthalpy'] == pytest.approx(-1059377.10)
    assert system_values['system_entropy'] == pytest.approx(268.91)
    assert system_values['system_volume'] == pytest.approx(34.56)
    assert system_values['system_heat_capacity_Cp'] == pytest.approx(143.47)
    assert system_values['system_dVdP'] == pytest.approx(-183.54)
    assert system_values['system_dVdT'] == pytest.approx(2897.97)
    assert system_values['system_fO2_delta_QFM'] == pytest.approx(-4.229)
    assert system_values['system_solid_density_rhos'] is None
    assert system_values['system_phi'] == pytest.approx(1.0)
    assert system_values['system_chisqr'] is None

    phase_values = backend._parse_phase_main_output(phase)
    assert phase_values['phase_compositions']['olivine'] == pytest.approx({
        'SiO2': 38.9,
        'FeO': 19.7,
        'MgO': 40.8,
    })
    assert phase_values['phase_thermo']['liquid']['enthalpy'] == pytest.approx(
        -298226.6
    )
    assert phase_values['phase_thermo']['liquid']['density_kg_m3'] == pytest.approx(
        2750.0
    )
    assert phase_values['phase_thermo']['olivine']['density_kg_m3'] == pytest.approx(
        15.2 / 4.56 * 1000.0
    )
    assert backend._parse_composition_table(
        solid_empty, table_name='Solid_comp_tbl.txt'
    ) == {}
    assert backend._parse_composition_table(
        solid_partial, table_name='Solid_comp_tbl.txt'
    ) == pytest.approx({'SiO2': 38.9, 'FeO': 19.7, 'MgO': 40.8})
    assert backend._parse_composition_table(
        bulk, table_name='Bulk_comp_tbl.txt'
    ) == pytest.approx({'SiO2': 49.0, 'FeO': 10.0, 'MgO': 10.0})
    assert backend._parse_composition_table(
        liquid, table_name='Liquid_comp_tbl.txt'
    ) == pytest.approx({'SiO2': 46.5, 'FeO': 17.4, 'MgO': 3.9})
    with pytest.raises(ValueError, match='invalid H'):
        backend._parse_system_main_output(
            system.replace('-1059377.10', 'not-a-number')
        )
    stable_output = (
        '<> Stable liquid assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), '
        'T 1400.000000 (C)\n'
        'liquid: SiO2\n100.0 g 100.0\nMelt fraction = 1.0\n'
    )
    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='table suite missing',
    ):
        _parse_subprocess_fixture(
            backend,
            stable_output,
            temperature_C=1400.0,
            table_outputs={'Phase_main_tbl.txt': phase},
        )


def _clamped_success_diagnostics() -> LiquidusDiagnostics:
    return LiquidusDiagnostics(
        phases_present=('liq',),
        phase_masses_kg={'liq': 1.0},
        liquid_fraction=1.0,
        fO2_log=-9.0,
        backend_status='ok',
        backend_diagnostics={
            'operating_point_clamped': True,
            'operating_point_transport': 'subprocess',
            'temperature_clamped': True,
            'pressure_clamped': True,
            'requested_temperature_C': 650.0,
            'requested_pressure_bar': 1.0e-6,
            'solved_temperature_C': 800.0,
            'solved_pressure_bar': 1.0,
            'authoritative_for_requested_conditions': False,
            'authoritative_for_solved_conditions': True,
        },
    )


def test_diagnostics_to_equilibrium_clamped_success_is_requested_point_ood():
    result = diagnostics_to_equilibrium(
        _clamped_success_diagnostics(),
        {
            'temperature_C': 650.0,
            'pressure_bar': 1.0e-6,
            'fO2_log': -9.0,
        },
    )

    assert result.status == 'out_of_domain'
    assert result.temperature_C == pytest.approx(800.0)
    assert result.pressure_bar == pytest.approx(1.0)
    assert result.diagnostics['backend_status'] == 'out_of_domain'
    assert (
        result.diagnostics['backend_status_reason']
        == 'clamped_operating_point'
    )
    assert result.diagnostics['requested_temperature_C'] == pytest.approx(650.0)
    assert result.diagnostics['requested_pressure_bar'] == pytest.approx(1.0e-6)
    assert result.diagnostics['authoritative_for_requested_conditions'] is False


@pytest.mark.parametrize(
    'incoming_status',
    ['refused', 'unavailable', 'unsupported', 'not_attempted',
     'not_converged', 'non_authoritative'],
)
def test_clamped_operating_point_never_upgrades_a_degrading_status(
    incoming_status,
):
    """A status rewrite may only DEGRADE, never upgrade (b-297).

    The paired positive case is
    ``test_diagnostics_to_equilibrium_clamped_success_is_requested_point_ood``
    above: an incoming 'ok' at a clamped point DOES still become
    'out_of_domain', because that rewrite loses no information -- the clamp
    is itself the caveat.  Every status here already carries a caveat of its
    own, so overwriting it would destroy that information.

    'refused' and 'unavailable' are the load-bearing cases.  Unguarded, a
    provider refusal at a clamped operating point was rewritten to
    'out_of_domain' and became indistinguishable from a legitimate clamped
    computation, so no downstream category-1 gate could recover the fact
    that the provider had refused to supply physics at all.
    """
    diagnostics = dataclasses.replace(
        _clamped_success_diagnostics(),
        backend_status=incoming_status,
    )

    result = diagnostics_to_equilibrium(
        diagnostics,
        {
            'temperature_C': 650.0,
            'pressure_bar': 1.0e-6,
            'fO2_log': -9.0,
        },
    )

    assert result.status == incoming_status
    assert (result.diagnostics or {}).get('backend_status') != 'out_of_domain'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_subbar_pressure_refuses_before_execution(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        lambda *args, **kwargs: pytest.fail('subprocess must not run'),
    )

    with pytest.raises(AlphaMELTSSubprocessContractError) as excinfo:
        backend.equilibrate(
            temperature_C=650.0,
            composition_kg=_melts_domain_composition(),
            fO2_log=-9.0,
            pressure_bar=1e-6,
            subprocess_run_mode='isothermal',
        )

    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_PRESSURE_UNSUPPORTED
    )


@pytest.mark.parametrize('fe2o3', [None, 0.0, 1.0e-12, 0.001])
def test_production_alphamelts_fe2o3_absent_or_subthreshold_still_launches(
    fe2o3,
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    composition = _melts_domain_composition()
    if fe2o3 is None:
        del composition['Fe2O3']
    else:
        composition['Fe2O3'] = fe2o3
    monkeypatch.setattr(
        backend,
        '_equilibrate_subprocess',
        lambda *args, **kwargs: ('production-launch', args[1]),
    )

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg=composition,
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert result[0] == 'production-launch'
    if fe2o3 is None:
        assert result[1]['Fe2O3'] == 0.0
    elif fe2o3 == 0.0:
        assert result[1]['Fe2O3'] == 0.0
    else:
        assert result[1]['Fe2O3'] > 0.0


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_requires_explicit_run_mode(monkeypatch):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        lambda *args, **kwargs: pytest.fail('subprocess must not run'),
    )

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='run mode was not selected explicitly',
    ):
        backend.equilibrate(
            temperature_C=1400.0,
            composition_kg=_melts_domain_composition(),
            fO2_log=-9.0,
            pressure_bar=1.0,
        )


def test_alphamelts_phase_main_preserves_same_base_instances_and_formulas():
    backend = AlphaMELTSBackend()
    phase = (
        'index 1 Pressure 1.00 Temperature 1100.00 SiO2 FeO MgO\n'
        'olivine0 40.0 -100.0 10.0 12.0 5.0 '
        "(Mg0.8Fe''0.2)2SiO4 40.0 10.0 50.0\n"
        'olivine1 60.0 -200.0 20.0 18.0 7.0 '
        '(Mg0.6Fe0.4)2SiO4 35.0 30.0 35.0\n'
    )

    parsed = backend._parse_phase_main_output(phase)

    assert [row['instance_id'] for row in parsed['phase_instances']] == [
        'olivine0',
        'olivine1',
    ]
    assert [
        row['formula_or_endmember_token']
        for row in parsed['phase_instances']
    ] == ["(Mg0.8Fe''0.2)2SiO4", '(Mg0.6Fe0.4)2SiO4']
    assert parsed['phase_instances'][0]['composition_wt_pct'] == {
        'SiO2': 40.0,
        'FeO': 10.0,
        'MgO': 50.0,
    }
    assert parsed['phase_compositions']['olivine'] == pytest.approx({
        'SiO2': 37.0,
        'FeO': 22.0,
        'MgO': 41.0,
    })
    first_instance = dict(parsed['phase_instances'][0])
    first_instance['physical_mass_kg'] = 0.04
    species_mol, species_kg = backend._phase_species_from_instances(
        [first_instance]
    )
    assert species_kg['olivine0'] == {"(Mg0.8Fe''0.2)2SiO4": 0.04}
    assert species_mol['olivine0']["(Mg0.8Fe''0.2)2SiO4"] > 0.0


def test_builtin_subprocess_vapor_projection_populates_representative_melt():
    backend = AlphaMELTSBackend()
    result = EquilibriumResult(
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={
            'SiO2': 50.0,
            'Al2O3': 15.0,
            'FeO': 10.0,
            'MgO': 10.0,
            'CaO': 10.0,
            'Na2O': 5.0,
        },
        status='ok',
    )

    pressures, sources, diagnostics = (
        backend._builtin_vapor_projection_for_subprocess(result)
    )

    assert pressures
    assert set(pressures) == set(sources)
    assert all(value > 0.0 for value in pressures.values())
    assert diagnostics['vapor_pressures_Pa'] == pressures


def test_builtin_subprocess_vapor_projection_separates_melt_fo2_from_transport_po2(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    monkeypatch.setattr(
        backend,
        '_find_project_binary',
        lambda _engine_root: Path('/tmp/fake-alphamelts'),
    )
    assert backend.initialize({
        'mode': 'subprocess',
        'vapor_transport_pO2_bar': 2.0e-9,
    }) is True
    seen = {}

    def dispatch(request):
        seen['request'] = request
        return types.SimpleNamespace(
            status='ok',
            warnings=(),
            diagnostic={
                'vapor_pressures_Pa': {'Na': 1.0},
                'vapor_pressures_source': {'Na': 'test'},
            },
        )

    backend._subprocess_vapor_pressure_provider = types.SimpleNamespace(
        dispatch=dispatch
    )
    result = EquilibriumResult(
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-11.0,
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={'Na2O': 100.0},
        status='ok',
    )

    backend._builtin_vapor_projection_for_subprocess(result)

    request = seen['request']
    assert request.fO2_log == pytest.approx(-11.0)
    assert request.control_inputs['intrinsic_fO2_log'] == pytest.approx(-11.0)
    assert request.control_inputs['pO2_bar'] == pytest.approx(2.0e-9)


@pytest.mark.parametrize(
    'diagnostic, reason_fragment',
    [
        ({'vapor_pressures_Pa': {}, 'vapor_pressures_source': {}}, 'no vapor'),
        (
            {
                'vapor_pressures_Pa': {'Na': 1.0},
                'vapor_pressures_source': {'K': 'test'},
            },
            'keys differ',
        ),
    ],
)
def test_builtin_subprocess_vapor_projection_refuses_silent_empty_or_unsourced(
    diagnostic,
    reason_fragment,
):
    backend = AlphaMELTSBackend()
    backend._subprocess_vapor_pressure_provider = types.SimpleNamespace(
        dispatch=lambda _request: types.SimpleNamespace(
            status='ok', warnings=(), diagnostic=diagnostic
        )
    )
    result = EquilibriumResult(
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={'Na2O': 100.0},
        status='ok',
    )

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match=reason_fragment,
    ) as excinfo:
        backend._builtin_vapor_projection_for_subprocess(result)

    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY
    )


# Captured on green 16c8dabfa, lunar_mare_low_ti C2A, alphamelts subprocess.
# Stored hours 1-4 are 40/55/70/85 C. The 85 C call is a quadratic
# convergence failure and does not project vapour. The next setpoint, 100 C,
# returns this superliquidus-guess assemblage (melt fraction 0.999756) and
# the builtin provider's below-400 K empty map. That empty map must be the
# typed builtin outcome, not vapor_projection_empty.
_HOUR4_ABORT_LIQUID_WT_PCT = {
    'SiO2': 44.9571,
    'TiO2': 1.51336,
    'Al2O3': 13.6364,
    'Fe2O3': 18.5245,
    'Cr2O3': 0.353699,
    'FeO': 2.10658e-11,
    'MnO': 0.202128,
    'MgO': 9.09428,
    'CaO': 11.1132,
    'Na2O': 0.40325,
    'K2O': 0.101015,
    'P2O5': 0.101015,
}
_HOUR4_ABORT_LIQUID_FRACTION = 0.9997563764893724
_HOUR4_ABORT_TEMPERATURE_C = 100.0


def _hour4_abort_equilibrium() -> EquilibriumResult:
    return EquilibriumResult(
        temperature_C=_HOUR4_ABORT_TEMPERATURE_C,
        pressure_bar=1.0,
        fO2_log=-9.0,
        requested_fO2_log=-9.0,
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 0.101866151},
        liquid_fraction=_HOUR4_ABORT_LIQUID_FRACTION,
        liquid_composition_wt_pct=dict(_HOUR4_ABORT_LIQUID_WT_PCT),
        status='ok',
    )


def test_hour4_positive_liquid_below_400k_empty_vapor_map_is_typed():
    """Kill mutation: raise_on_builtin_below_400k_empty_vapor_map."""
    from engines.builtin.vapor_pressure import (
        BUILTIN_VAPOR_BELOW_400K_LIMIT_K,
        BUILTIN_VAPOR_BELOW_400K_ZERO_REASON,
    )

    backend = AlphaMELTSBackend()
    pressures, sources, diagnostic = (
        backend._builtin_vapor_projection_for_subprocess(
            _hour4_abort_equilibrium()
        )
    )

    assert pressures == {}
    assert sources == {}
    # Evaporation accepts this token and no other empty-map reason.
    assert BUILTIN_VAPOR_BELOW_400K_ZERO_REASON == (
        'internal_analytical_below_400K'
    )
    assert diagnostic['vapor_pressure_zero_reason'] == (
        'internal_analytical_below_400K'
    )
    notice = diagnostic['vapor_pressure_authority_notice']
    assert notice['reason'] == 'internal_analytical_below_400K'
    assert notice['authority'] == 'builtin-vapor-pressure'
    assert notice['band']['temperature_K'] == [
        0.0,
        BUILTIN_VAPOR_BELOW_400K_LIMIT_K,
    ]
    assert BUILTIN_VAPOR_BELOW_400K_LIMIT_K == 400.0


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_hour4_typed_vapor_outcome_is_visible_on_equilibrium_diagnostics(
    monkeypatch,
):
    """Kill mutation: nest_below_400k_reason_where_evaporation_cannot_read_it."""
    from engines.builtin.vapor_pressure import (
        BUILTIN_VAPOR_BELOW_400K_ZERO_REASON,
    )

    backend = AlphaMELTSBackend()
    backend._binary_path = Path('/tmp/fake-alphamelts')
    backend._mode = 'subprocess'

    def fake_run(*args, **kwargs):
        if args and args[0] and str(args[0][-1]) == '--version':
            return types.SimpleNamespace(
                returncode=0, stdout='alphaMELTS fake\n', stderr=''
            )
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    monkeypatch.setattr(
        backend,
        '_parse_single_point_stdout',
        lambda *args, **kwargs: _hour4_abort_equilibrium(),
    )

    result = backend._equilibrate_subprocess(
        _HOUR4_ABORT_TEMPERATURE_C,
        dict(_HOUR4_ABORT_LIQUID_WT_PCT),
        -9.0,
        1.0,
        total_input_kg=1.0,
        run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
    )

    assert result.status == 'ok'
    assert result.vapor_pressures_Pa == {}
    assert result.diagnostics['vapor_pressure_zero_reason'] == (
        BUILTIN_VAPOR_BELOW_400K_ZERO_REASON
    )
    notice = result.diagnostics['vapor_pressure_authority_notice']
    assert notice['reason'] == BUILTIN_VAPOR_BELOW_400K_ZERO_REASON
    assert notice['authority'] == 'builtin-vapor-pressure'
    assert 'temperature_K' in notice['band']
    nested = result.diagnostics['subprocess_vapor_projection']
    assert nested['vapor_pressure_zero_reason'] == (
        BUILTIN_VAPOR_BELOW_400K_ZERO_REASON
    )


# Captured at 160 C on the same lunar C2A superliquidus path. The assemblage
# is stable and fO2, mass, V, and Cp are finite. H and S are the token nan.
_NONFINITE_SYSTEM_ROW = (
    "Title:regolith_pyrolysis_simulator\n"
    "\n"
    "System Thermodynamic Data:\n"
    "index Pressure Temperature mass F phi H S V Cp dVdP*10^6 "
    "dVdT*10^6 fO2(absolute) fO2-9.0) rhol rhos viscosity aH2O chisqr\n"
    "1 1.00 160.00 101.890973 0.9996783730972626 0.999699 nan nan "
    "33.862292 145.986649 -297.163069 2848.404292 -9.000 0.000 "
    "3.008919 3.211769 15.942 n/a n/a\n"
)


def test_nonfinite_system_enthalpy_is_omitted_and_flagged():
    """Kill mutation: abort_run_on_nonfinite_system_enthalpy."""
    backend = AlphaMELTSBackend()
    # Stdout liquid is 101.858164 g and the trace solid is 0.032809 g.
    # Those sum to the system-table mass, and the printed melt fraction
    # matches liquid mass / phase mass. A liquid-only row at the system
    # mass would fail liquid_fraction_mismatch before the enthalpy check.
    output = (
        "<> Stable liquid solid assemblage achieved.\n"
        "Initial alphaMELTS calculation at: P 1.000000 (bars), "
        "T 160.000000 (C)\n"
        "liquid: SiO2\n"
        "101.858164 g 44.9571\n"
        "clinopyroxene1: 0.032809 g\n"
        "Melt fraction = 0.999678\n"
    )
    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=160.0,
        total_input_kg=0.101890973,
        system_output=_NONFINITE_SYSTEM_ROW,
    )

    assert result.status == 'ok'
    assert result.system_enthalpy is None
    assert result.system_entropy is None
    assert result.system_volume == pytest.approx(33.862292e-6)
    assert result.system_heat_capacity_Cp == pytest.approx(145.986649)
    notice = result.diagnostics['alphamelts_system_property_notice']
    assert notice['reason'] == 'non_finite_system_property'
    assert notice['authority'] == 'alphamelts'
    assert notice['band']['columns'] == ['H', 'S']
    assert any('non-finite columns: H, S' in warning for warning in result.warnings)


def test_nonfinite_system_fo2_still_refuses():
    """A nan fO2 echo is not the optional-thermo omission."""
    backend = AlphaMELTSBackend()
    system = _NONFINITE_SYSTEM_ROW.replace('-9.000', 'nan', 1)
    output = (
        "<> Stable liquid solid assemblage achieved.\n"
        "Initial alphaMELTS calculation at: P 1.000000 (bars), "
        "T 160.000000 (C)\n"
        "liquid: SiO2\n"
        "101.890973 g 44.9571\n"
        "Melt fraction = 0.999678\n"
    )
    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='absolute engine fO2',
    ):
        _parse_subprocess_fixture(
            backend,
            output,
            temperature_C=160.0,
            total_input_kg=0.101890973,
            system_output=system,
        )


def _assert_no_nonfinite(value: object, path: str = 'result') -> None:
    if isinstance(value, float):
        assert math.isfinite(value), path
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_nonfinite(item, f'{path}.{key}')
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _assert_no_nonfinite(item, f'{path}[{index}]')
        return
    if hasattr(value, '__dict__'):
        for key, item in vars(value).items():
            _assert_no_nonfinite(item, f'{path}.{key}')


def test_nonfinite_phase_enthalpy_is_omitted_and_flagged():
    """Kill mutation: publish_nan_phase_enthalpy."""
    backend = AlphaMELTSBackend()
    # Same 160 C system row as the system-enthalpy fixture. Liquid H and S
    # are nan. One clinopyroxene instance is nan and one is finite, so the
    # phase sum must keep the finite enthalpy and must not become 0.
    output = (
        "<> Stable liquid solid assemblage achieved.\n"
        "Initial alphaMELTS calculation at: P 1.000000 (bars), "
        "T 160.000000 (C)\n"
        "liquid: SiO2\n"
        "101.858164 g 44.9571\n"
        "clinopyroxene1: 0.032809 g\n"
        "Melt fraction = 0.999678\n"
    )
    phase = (
        "index 1 Pressure 1.00 Temperature 160.00 SiO2\n"
        "liquid1 101.858164 nan nan 33.852089 145.956791 15.942 44.9571\n"
        "clinopyroxene1 0.016000 nan 0.010000 0.005000 0.004000 CaSiO3 50.0\n"
        "clinopyroxene2 0.016809 -40.0 0.020000 0.005000 0.004000 CaSiO3 50.0\n"
    )
    composition = (
        "index Pressure Temperature mass SiO2\n"
        "1 1.00 160.00 101.890973 44.9571\n"
    )
    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=160.0,
        total_input_kg=0.101890973,
        system_output=_NONFINITE_SYSTEM_ROW,
        table_outputs={
            'System_main_tbl.txt': _NONFINITE_SYSTEM_ROW,
            'Phase_main_tbl.txt': phase,
            'Solid_comp_tbl.txt': composition,
            'Bulk_comp_tbl.txt': composition,
            'Liquid_comp_tbl.txt': composition,
        },
    )

    assert result.status == 'ok'
    liquid = result.phase_thermo['liquid']
    clinopyroxene = result.phase_thermo['clinopyroxene']
    assert liquid['enthalpy_J'] is None
    assert liquid['entropy_J_K'] is None
    assert liquid['volume_m3'] == pytest.approx(33.852089e-6)
    assert liquid['heat_capacity_J_K'] == pytest.approx(145.956791)
    assert clinopyroxene['enthalpy_J'] == pytest.approx(-40.0)
    assert clinopyroxene['entropy_J_K'] == pytest.approx(0.03)
    notice = result.diagnostics['alphamelts_system_property_notice']
    assert notice['reason'] == 'non_finite_system_property'
    assert notice['authority'] == 'alphamelts'
    columns = notice['band']['columns']
    assert columns[:2] == ['H', 'S']
    assert 'liquid.enthalpy_J' in columns
    assert 'liquid.entropy_J_K' in columns
    assert 'clinopyroxene.enthalpy_J' in columns
    assert 'clinopyroxene.entropy_J_K' not in columns
    _assert_no_nonfinite(result)


@pytest.mark.parametrize(
    'composition, provider_status, reason_fragment',
    [
        ({}, 'ok', 'missing solved liquid composition'),
        ({'Na2O': 100.0}, 'unavailable', 'provider refused vapor projection'),
    ],
)
def test_builtin_subprocess_vapor_projection_unavailable_paths_are_typed(
    composition,
    provider_status,
    reason_fragment,
):
    backend = AlphaMELTSBackend()
    backend._subprocess_vapor_pressure_provider = types.SimpleNamespace(
        dispatch=lambda _request: types.SimpleNamespace(
            status=provider_status,
            warnings=('test-unavailable',),
            diagnostic={},
        )
    )
    result = EquilibriumResult(
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct=composition,
        status='ok',
    )

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match=reason_fragment,
    ) as excinfo:
        backend._builtin_vapor_projection_for_subprocess(result)

    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_VAPOR_PROJECTION_EMPTY
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_isothermal_emits_and_parses_system_properties(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    seen = {}

    def fake_run(*args, **kwargs):
        if args[0][-1] == '--version':
            return types.SimpleNamespace(
                returncode=0,
                stdout='alphaMELTS fake\n',
                stderr='',
            )
        seen['stdin'] = kwargs['input']
        seen['env'] = dict(kwargs['env'])
        seen['input_melts'] = (
            Path(kwargs['cwd']) / 'input.melts'
        ).read_text()
        (Path(kwargs['cwd']) / 'System_main_tbl.txt').write_text(
            _system_main_fixture(temperature_C=1400.0, fO2_log=-9.0)
        )
        (Path(kwargs['cwd']) / 'Phase_main_tbl.txt').write_text(
            'index 1 Pressure 1.00 Temperature 1400.00 SiO2 Al2O3 FeO '
            'MgO CaO Na2O\n'
            'liquid1 100.0 -1059377.1 268.91 34.56 143.47 1.409 '
            '50 15 10 10 10 5\n'
        )
        (Path(kwargs['cwd']) / 'Solid_comp_tbl.txt').write_text(
            'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            '1 1.00 1400.00 0.0 ---\n'
        )
        (Path(kwargs['cwd']) / 'Bulk_comp_tbl.txt').write_text(
            'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            '1 1.00 1400.00 100.0 50 15 10 10 10 5\n'
        )
        (Path(kwargs['cwd']) / 'Liquid_comp_tbl.txt').write_text(
            'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            '1 1.00 1400.00 100.0 50 15 10 10 10 5\n'
        )
        return types.SimpleNamespace(
            returncode=0,
            stdout=(
                '<> Stable liquid assemblage achieved.\n'
                'Initial alphaMELTS calculation at: P 1.000000 (bars), '
                'T 1400.000000 (C)\n'
                'liquid: SiO2 Al2O3 FeO MgO CaO Na2O\n'
                '100.0 g 50 15 10 10 10 5\n'
                'activity Na2O = 0.25\n'
                'Melt fraction = 1.0\n'
            ),
            stderr='',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    monkeypatch.setattr(
        backend,
        '_builtin_vapor_projection_for_subprocess',
        lambda _eq: (
            {'Na': 12.5},
            {'Na': 'builtin_authoritative:test'},
            {'vapor_pressures_Pa': {'Na': 12.5}},
        ),
    )

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert seen['stdin'] == '1\ninput.melts\n4\n1\n1\nx\n'
    assert seen['env']['ALPHAMELTS_RUN_MODE'] == 'isobaric'
    assert 'Log fO2 Path: Absolute' in seen['input_melts']
    # Shipped alphaMELTS 2.3.1 accepts and echoes "log fo2 offset"; replacing
    # Offset with Delta is rejected as an offending MELTS-file record.
    assert 'Log fO2 Offset: -9' in seen['input_melts']
    assert 'Log fO2 Delta:' not in seen['input_melts']
    assert result.temperature_C == pytest.approx(1400.0)
    assert result.requested_temperature_C == pytest.approx(1400.0)
    assert result.fO2_log == pytest.approx(-9.0)
    assert result.liquid_density_kg_m3 == pytest.approx(2638.918)
    assert result.liquid_viscosity_Pa_s == pytest.approx(0.1 * 10**1.409)
    assert result.system_enthalpy == pytest.approx(-1.0)
    assert result.system_volume == pytest.approx(1.0e-6)
    assert result.system_phi == pytest.approx(1.0)
    assert result.system_chisqr is None
    assert result.phase_thermo['liquid']['enthalpy_J'] == pytest.approx(-1059377.1)
    assert result.phase_thermo['liquid']['volume_m3'] == pytest.approx(34.56e-6)
    assert result.phase_thermo['liquid']['reference_mass_kg'] == pytest.approx(0.1)
    assert result.phase_thermo['liquid']['density_kg_m3'] == pytest.approx(
        100.0 / 34.56 * 1000.0
    )
    assert result.phase_compositions['liquid']['SiO2'] == pytest.approx(50.0)
    assert result.solid_composition_wt_pct == {}
    assert result.bulk_composition_wt_pct['SiO2'] == pytest.approx(50.0)
    assert result.phase_species_kg['liquid1']['Na2O'] == pytest.approx(5.0)
    assert result.phase_species_mol['liquid1']['Na2O'] > 0.0
    assert result.vapor_pressures_Pa == {'Na': pytest.approx(12.5)}
    assert result.vapor_pressures_source['Na'].startswith('builtin_authoritative')
    assert result.diagnostics['intrinsic_fO2_log'] == pytest.approx(-9.0)
    assert result.diagnostics['thermodynamic_basis'] == {
        'reference_basis': 'alphamelts_solver_system_amount',
        'reference_mass_kg': pytest.approx(0.1),
        'system_enthalpy': {'units': 'J'},
        'system_entropy': {'units': 'J/K'},
        'system_volume': {'units': 'm3', 'source_units': 'cm3'},
        'system_heat_capacity_Cp': {'units': 'J/K'},
    }


@pytest.mark.parametrize(
    'system_output',
    [
        (
            'index Pressure Temperature mass fO2(absolute)\n'
            '1 1.0 1400.0 100.0 -9.0\n'
        ),
        (
            'index Pressure Temperature mass fO2(absolute) rhol viscosity\n'
            '1 1.0 1400.0 100.0 -9.0 n/a n/a\n'
        ),
    ],
    ids=['properties-absent', 'properties-nonnumeric'],
)
def test_alphamelts_system_table_optional_properties_stay_none(system_output):
    backend = AlphaMELTSBackend()
    output = (
        '<> Stable liquid assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), '
        'T 1400.000000 (C)\n'
        'liquid: SiO2\n100.0 g 100.0\nMelt fraction = 1.0\n'
    )

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1400.0,
        system_output=system_output,
    )

    assert result.liquid_density_kg_m3 is None
    assert result.liquid_viscosity_Pa_s is None


def test_alphamelts_subprocess_isothermal_rejects_executed_temperature_mismatch():
    backend = AlphaMELTSBackend()
    output = (
        '<> Stable liquid assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), '
        'T 1300.000000 (C)\n'
        'liquid: SiO2\n100.0 g 100.0\nMelt fraction = 1.0\n'
    )

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='other than the isothermal request',
    ):
        backend._parse_single_point_stdout(
            output,
            requested_temperature_C=1400.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
            total_input_kg=100.0,
            run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
            system_output=_system_main_fixture(temperature_C=1300.0),
            fO2_constraint={'path': 'Absolute', 'offset': -9.0},
        )


def test_alphamelts_isothermal_guard_rejects_half_degree_genuine_mismatch():
    """Guard still catches engine disobedience (0.5 C off contract)."""
    backend = AlphaMELTSBackend()
    contract_T = serialize_melts_file_temperature_C(952.377371)
    executed_T = contract_T + 0.5
    output = (
        '<> Stable liquid assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), '
        f'T {executed_T:.6f} (C)\n'
        'liquid: SiO2\n100.0 g 100.0\nMelt fraction = 1.0\n'
    )

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='other than the isothermal request',
    ) as excinfo:
        backend._parse_single_point_stdout(
            output,
            requested_temperature_C=contract_T,
            pressure_bar=1.0,
            fO2_log=-9.0,
            total_input_kg=100.0,
            run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
            system_output=_system_main_fixture(temperature_C=executed_T),
            fO2_constraint={'path': 'Absolute', 'offset': -9.0},
        )

    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_EXECUTED_T_MISMATCH
    )


def test_alphamelts_isothermal_guard_accepts_float32_residual_of_contract_T():
    """Executed binary32(contract T) matches the contract (not a mismatch).

    After binary32 quantization the contract IS the engine storage form, so a
    faithful execution has residual 0. The raw pre-contract request still
    differs from that binary32 value by one ULP — that is channel noise the
    guard must not refuse once the boundary has quantized.
    """
    import struct

    backend = AlphaMELTSBackend()
    raw_T = 952.377371
    contract_T = serialize_melts_file_temperature_C(raw_T)
    executed_T = struct.unpack('f', struct.pack('f', contract_T))[0]
    assert executed_T == contract_T  # contract is already binary32
    assert abs(contract_T - raw_T) > 0.0  # quantize moved the raw request
    assert abs(contract_T - raw_T) <= ALPHAMELTS_EXECUTED_T_TOLERANCE_C
    output = (
        '<> Stable liquid assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), '
        f'T {executed_T:.9f} (C)\n'
        'liquid: SiO2\n100.0 g 100.0\nMelt fraction = 1.0\n'
    )

    result = backend._parse_single_point_stdout(
        output,
        requested_temperature_C=contract_T,
        pressure_bar=1.0,
        fO2_log=-9.0,
        total_input_kg=0.1,
        run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
        system_output=_system_main_fixture(temperature_C=executed_T),
        fO2_constraint={'path': 'Absolute', 'offset': -9.0},
    )

    assert result.status == 'ok'
    assert result.temperature_C == pytest.approx(executed_T)
    assert result.diagnostics['executed_temperature_C'] == pytest.approx(
        executed_T
    )
    assert result.diagnostics['requested_temperature_C'] == pytest.approx(
        contract_T
    )


def test_alphamelts_melts_file_serializes_binary32_contract_T(tmp_path):
    """Channel writes .6f of the binary32 contract (not legacy 0.1 C)."""
    import struct

    backend = AlphaMELTSBackend()
    raw_T = 952.377371
    contract_T = serialize_melts_file_temperature_C(raw_T)
    assert ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS == 6
    # Binary32 of the audit raw input (milestone quality-cx P1 table).
    assert contract_T == pytest.approx(952.3773803710938)
    assert contract_T == struct.unpack('f', struct.pack('f', raw_T))[0]
    path = tmp_path / 'input.melts'
    backend._write_melts_file(
        path,
        _melts_domain_composition(),
        raw_T,
        1.0,
        fO2_path='Absolute',
        fO2_offset=-9.0,
    )
    text = path.read_text()
    assert f'Initial Temperature: {contract_T:.6f}' in text
    assert 'Initial Temperature: 952.4' not in text
    # .6f rendering of binary32(952.377371) is 952.377380, not the raw six
    # decimals — that is the melts-file form of the binary32 determinant.
    assert 'Initial Temperature: 952.377380' in text
    assert 'Initial Temperature: 952.377371' not in text


def test_alphamelts_binary32_channel_string_round_trips_to_same_binary32():
    """Audit row-3 claim: .6f of a binary32 value re-parses to that binary32.

    Do not assume this — it is the reason the melts-file string form is a
    faithful carrier of the binary32 determinant.
    """
    import struct

    def binary32(t: float) -> float:
        return struct.unpack('f', struct.pack('f', float(t)))[0]

    # Audit collapse-table inputs + a few furnace-domain anchors.
    samples = (
        952.377371,
        952.377372,
        952.377380,
        952.377371490,
        952.4,
        1100.0,
        1400.0,
        700.0,
        2000.0,
    )
    for raw in samples:
        contract = serialize_melts_file_temperature_C(raw)
        assert contract == binary32(raw)
        channel_str = (
            f'{contract:.{ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS}f}'
        )
        reparsed = float(channel_str)
        assert binary32(reparsed) == contract, (
            f'.6f of binary32({raw}) = {channel_str!r} re-parses to '
            f'{binary32(reparsed)!r}, not {contract!r}'
        )
        # Engine-side path: contract string → float → binary32 storage.
        assert serialize_melts_file_temperature_C(reparsed) == contract


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_binary32_collapse_trio_shares_one_contract_key_and_string(
    monkeypatch,
):
    """Quality-cx P1: three 6-decimal inputs → one binary32 → one identity.

    952.377371 / 952.377372 / 952.377380 all execute at 952.3773803710938 and
    must yield ONE contract T, ONE cache-v2 key, ONE melts-file string.
    """
    import json
    import struct
    from types import SimpleNamespace

    from scripts.grid_pregrind import GridPoint, point_inputs
    from scripts.grid_pregrind_writer import (
        cache_v2_key_hash,
        canonical_input_vector,
    )

    trio = (952.377371, 952.377372, 952.377380)
    expected_binary32 = 952.3773803710938
    for raw in trio:
        assert struct.unpack('f', struct.pack('f', raw))[0] == expected_binary32

    contracts = [serialize_melts_file_temperature_C(raw) for raw in trio]
    assert len(set(contracts)) == 1
    contract_T = contracts[0]
    assert contract_T == expected_binary32
    serialized_strings = [
        f'{c:.{ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS}f}' for c in contracts
    ]
    assert len(set(serialized_strings)) == 1
    assert serialized_strings[0] == '952.377380'

    args = SimpleNamespace(
        backend='subprocess',
        model='MELTSv1.0.2',
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
    )
    keys = []
    for raw in trio:
        point = GridPoint(
            ordinal=0,
            temperature_C=raw,
            intended_fO2_log=-9.0,
            pressure_bar=1.0,
            composition_wt_pct={
                'SiO2': 50.0,
                'FeO': 25.0,
                'MgO': 25.0,
            },
        )
        inputs = point_inputs(point, args)
        assert inputs['temperature_C'] == contract_T
        keys.append(cache_v2_key_hash(inputs))
        canonical = json.loads(canonical_input_vector(inputs))
        assert canonical['temperature_C'] == contract_T
    assert len(set(keys)) == 1

    # Adapter path: melts + MINT/MAXT + guard share that single contract.
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    seen: dict = {}
    executed_T = contract_T

    def fake_run(*args, **kwargs):
        if args[0][-1] == '--version':
            return types.SimpleNamespace(
                returncode=0, stdout='alphaMELTS fake\n', stderr='',
            )
        seen['env'] = dict(kwargs['env'])
        seen['input_melts'] = (
            Path(kwargs['cwd']) / 'input.melts'
        ).read_text()
        (Path(kwargs['cwd']) / 'System_main_tbl.txt').write_text(
            _system_main_fixture(temperature_C=executed_T)
        )
        (Path(kwargs['cwd']) / 'Phase_main_tbl.txt').write_text(
            f'index 1 Pressure 1.00 Temperature {executed_T:.6f} SiO2 Al2O3 '
            f'FeO MgO CaO Na2O\n'
            f'liquid1 100.0 -1059377.1 268.91 34.56 143.47 1.409 '
            f'50 15 10 10 10 5\n'
        )
        (Path(kwargs['cwd']) / 'Solid_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 0.0 ---\n'
        )
        (Path(kwargs['cwd']) / 'Bulk_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 100.0 50 15 10 10 10 5\n'
        )
        (Path(kwargs['cwd']) / 'Liquid_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 100.0 50 15 10 10 10 5\n'
        )
        return types.SimpleNamespace(
            returncode=0,
            stdout=(
                '<> Stable liquid assemblage achieved.\n'
                'Initial alphaMELTS calculation at: P 1.000000 (bars), '
                f'T {executed_T:.9f} (C)\n'
                'liquid: SiO2 Al2O3 FeO MgO CaO Na2O\n'
                '100.0 g 50 15 10 10 10 5\n'
                'Melt fraction = 1.0\n'
            ),
            stderr='',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    monkeypatch.setattr(
        backend,
        '_builtin_vapor_projection_for_subprocess',
        lambda _eq: (
            {'Na': 1.0},
            {'Na': 'builtin_authoritative:test'},
            {'vapor_pressures_Pa': {'Na': 1.0}},
        ),
    )

    melt_strings = []
    for raw in trio:
        result = backend.equilibrate(
            temperature_C=raw,
            composition_kg=_melts_domain_composition(),
            fO2_log=-9.0,
            pressure_bar=1.0,
            subprocess_run_mode='isothermal',
        )
        assert result.status == 'ok'
        melt_strings.append(
            [
                line
                for line in seen['input_melts'].splitlines()
                if line.startswith('Initial Temperature:')
            ][0]
        )
        assert seen['env']['ALPHAMELTS_MINT'] == f'{contract_T:.6f}'
        assert seen['env']['ALPHAMELTS_MAXT'] == f'{contract_T:.6f}'
        assert result.diagnostics['requested_temperature_C'] == pytest.approx(
            contract_T
        )
    assert len(set(melt_strings)) == 1
    assert melt_strings[0] == f'Initial Temperature: {contract_T:.6f}'


def test_alphamelts_distinct_binary32_buckets_yield_distinct_cache_keys():
    """Inputs in different binary32 buckets keep distinct contract keys."""
    import struct
    from types import SimpleNamespace

    from scripts.grid_pregrind import GridPoint, point_inputs
    from scripts.grid_pregrind_writer import cache_v2_key_hash

    # Neighboring tenths-of-a-milliC that land in different binary32 bins.
    a, b = 952.377, 952.378
    f32_a = struct.unpack('f', struct.pack('f', a))[0]
    f32_b = struct.unpack('f', struct.pack('f', b))[0]
    assert f32_a != f32_b

    contract_a = serialize_melts_file_temperature_C(a)
    contract_b = serialize_melts_file_temperature_C(b)
    assert contract_a == f32_a
    assert contract_b == f32_b
    assert contract_a != contract_b
    assert (
        f'{contract_a:.{ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS}f}'
        != f'{contract_b:.{ALPHAMELTS_MELTS_FILE_TEMPERATURE_DECIMALS}f}'
    )

    args = SimpleNamespace(
        backend='subprocess',
        model='MELTSv1.0.2',
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
    )
    keys = []
    for raw in (a, b):
        point = GridPoint(
            ordinal=0,
            temperature_C=raw,
            intended_fO2_log=-9.0,
            pressure_bar=1.0,
            composition_wt_pct={
                'SiO2': 50.0,
                'FeO': 25.0,
                'MgO': 25.0,
            },
        )
        inputs = point_inputs(point, args)
        keys.append(cache_v2_key_hash(inputs))
    assert keys[0] != keys[1]


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_temperature_contract_matches_cache_key_value(monkeypatch):
    """Production path: raw grid T shares one binary32 identity across the channel.

    b-102: a raw grid float must not key cache-v2 at a different identity than
    the adapter's binary32 MELTS contract. Feed the raw value through real
    grid input/key construction and assert:

      queued request T
        == cache-v2 canonical / key T
        == .melts serialized T
        == ALPHAMELTS_MINT / MAXT
        == isothermal guard T
        == binary32(raw)
    """
    import json
    import struct
    from types import SimpleNamespace

    from scripts.grid_pregrind import GridPoint, point_inputs
    from scripts.grid_pregrind_writer import (
        cache_v2_key_hash,
        canonical_input_vector,
    )

    # Reviewer-style raw with more than six decimals; binary32 is the
    # determinant (not a six-decimal round alone).
    raw_T = 952.377371490
    contract_T = serialize_melts_file_temperature_C(raw_T)
    expected = struct.unpack('f', struct.pack('f', raw_T))[0]
    assert contract_T == expected
    assert contract_T != raw_T
    assert serialize_melts_file_temperature_C(contract_T) == contract_T

    point = GridPoint(
        ordinal=0,
        temperature_C=raw_T,
        intended_fO2_log=-9.0,
        pressure_bar=1.0,
        composition_wt_pct={
            'SiO2': 50.0,
            'FeO': 25.0,
            'MgO': 25.0,
        },
    )
    args = SimpleNamespace(
        backend='subprocess',
        model='MELTSv1.0.2',
        timeout_s=20.0,
        thermoengine_health_timeout_s=8.0,
    )
    inputs = point_inputs(point, args)

    # 1) Queued request T is the binary32 contract (not the raw grid float).
    queued_T = inputs['temperature_C']
    assert queued_T == contract_T
    assert inputs['kress91_partition_provenance']['requested_temperature_C'] == (
        contract_T
    )

    # 2) cache-v2 canonical vector + key hash identity use the same contract T.
    canonical = json.loads(canonical_input_vector(inputs))
    assert canonical['temperature_C'] == contract_T
    contract_inputs = dict(inputs)
    contract_inputs['temperature_C'] = contract_T
    assert cache_v2_key_hash(inputs) == cache_v2_key_hash(contract_inputs)
    # Distinct from a key built on the raw float (the bug class).
    raw_keyed = dict(inputs)
    raw_keyed['temperature_C'] = raw_T
    assert cache_v2_key_hash(raw_keyed) != cache_v2_key_hash(inputs)

    # 3) Adapter melts file + MINT/MAXT + guard request share that contract T.
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    seen: dict = {}
    executed_T = struct.unpack('f', struct.pack('f', contract_T))[0]
    assert executed_T == contract_T

    def fake_run(*args, **kwargs):
        if args[0][-1] == '--version':
            return types.SimpleNamespace(
                returncode=0, stdout='alphaMELTS fake\n', stderr='',
            )
        seen['env'] = dict(kwargs['env'])
        seen['input_melts'] = (
            Path(kwargs['cwd']) / 'input.melts'
        ).read_text()
        (Path(kwargs['cwd']) / 'System_main_tbl.txt').write_text(
            _system_main_fixture(temperature_C=executed_T)
        )
        (Path(kwargs['cwd']) / 'Phase_main_tbl.txt').write_text(
            f'index 1 Pressure 1.00 Temperature {executed_T:.6f} SiO2 Al2O3 '
            f'FeO MgO CaO Na2O\n'
            f'liquid1 100.0 -1059377.1 268.91 34.56 143.47 1.409 '
            f'50 15 10 10 10 5\n'
        )
        (Path(kwargs['cwd']) / 'Solid_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 0.0 ---\n'
        )
        (Path(kwargs['cwd']) / 'Bulk_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 100.0 50 15 10 10 10 5\n'
        )
        (Path(kwargs['cwd']) / 'Liquid_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 100.0 50 15 10 10 10 5\n'
        )
        return types.SimpleNamespace(
            returncode=0,
            stdout=(
                '<> Stable liquid assemblage achieved.\n'
                'Initial alphaMELTS calculation at: P 1.000000 (bars), '
                f'T {executed_T:.9f} (C)\n'
                'liquid: SiO2 Al2O3 FeO MgO CaO Na2O\n'
                '100.0 g 50 15 10 10 10 5\n'
                'Melt fraction = 1.0\n'
            ),
            stderr='',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    monkeypatch.setattr(
        backend,
        '_builtin_vapor_projection_for_subprocess',
        lambda _eq: (
            {'Na': 1.0},
            {'Na': 'builtin_authoritative:test'},
            {'vapor_pressures_Pa': {'Na': 1.0}},
        ),
    )

    # Drive the adapter with the queued (contract) T from grid construction —
    # the production worker path passes job.inputs["temperature_C"].
    result = backend.equilibrate(
        temperature_C=queued_T,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert f'Initial Temperature: {contract_T:.6f}' in seen['input_melts']
    assert seen['env']['ALPHAMELTS_MINT'] == f'{contract_T:.6f}'
    assert seen['env']['ALPHAMELTS_MAXT'] == f'{contract_T:.6f}'
    assert result.status == 'ok'
    guard_T = result.diagnostics['requested_temperature_C']
    assert guard_T == pytest.approx(contract_T)
    assert result.diagnostics['executed_temperature_C'] == pytest.approx(
        executed_T
    )

    # Single identity across the full channel.
    assert queued_T == contract_T
    assert canonical['temperature_C'] == contract_T
    assert seen['env']['ALPHAMELTS_MINT'] == f'{queued_T:.6f}'
    assert guard_T == pytest.approx(queued_T)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_emits_contract_T_to_melts_and_env(monkeypatch):
    """Boundary serializes once; melts file + MINT/MAXT share that value."""
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    seen = {}
    raw_T = 952.377371
    contract_T = serialize_melts_file_temperature_C(raw_T)
    # Engine float32 residual of the contract (the b-102 owner residual shape).
    import struct
    executed_T = struct.unpack('f', struct.pack('f', contract_T))[0]

    def fake_run(*args, **kwargs):
        if args[0][-1] == '--version':
            return types.SimpleNamespace(
                returncode=0, stdout='alphaMELTS fake\n', stderr='',
            )
        seen['env'] = dict(kwargs['env'])
        seen['input_melts'] = (
            Path(kwargs['cwd']) / 'input.melts'
        ).read_text()
        (Path(kwargs['cwd']) / 'System_main_tbl.txt').write_text(
            _system_main_fixture(temperature_C=executed_T)
        )
        (Path(kwargs['cwd']) / 'Phase_main_tbl.txt').write_text(
            f'index 1 Pressure 1.00 Temperature {executed_T:.6f} SiO2 Al2O3 '
            f'FeO MgO CaO Na2O\n'
            f'liquid1 100.0 -1059377.1 268.91 34.56 143.47 1.409 '
            f'50 15 10 10 10 5\n'
        )
        (Path(kwargs['cwd']) / 'Solid_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 0.0 ---\n'
        )
        (Path(kwargs['cwd']) / 'Bulk_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 100.0 50 15 10 10 10 5\n'
        )
        (Path(kwargs['cwd']) / 'Liquid_comp_tbl.txt').write_text(
            f'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {executed_T:.6f} 100.0 50 15 10 10 10 5\n'
        )
        return types.SimpleNamespace(
            returncode=0,
            stdout=(
                '<> Stable liquid assemblage achieved.\n'
                'Initial alphaMELTS calculation at: P 1.000000 (bars), '
                f'T {executed_T:.9f} (C)\n'
                'liquid: SiO2 Al2O3 FeO MgO CaO Na2O\n'
                '100.0 g 50 15 10 10 10 5\n'
                'Melt fraction = 1.0\n'
            ),
            stderr='',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    monkeypatch.setattr(
        backend,
        '_builtin_vapor_projection_for_subprocess',
        lambda _eq: (
            {'Na': 1.0},
            {'Na': 'builtin_authoritative:test'},
            {'vapor_pressures_Pa': {'Na': 1.0}},
        ),
    )

    result = backend.equilibrate(
        temperature_C=raw_T,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert f'Initial Temperature: {contract_T:.6f}' in seen['input_melts']
    assert seen['env']['ALPHAMELTS_MINT'] == f'{contract_T:.6f}'
    assert seen['env']['ALPHAMELTS_MAXT'] == f'{contract_T:.6f}'
    assert result.status == 'ok'
    assert result.temperature_C == pytest.approx(executed_T)
    assert result.diagnostics['requested_temperature_C'] == pytest.approx(
        contract_T
    )
    assert result.diagnostics['executed_temperature_C'] == pytest.approx(
        executed_T
    )


def test_alphamelts_subprocess_no_phase_still_rejects_temperature_mismatch():
    backend = AlphaMELTSBackend()
    output = (
        'Initial alphaMELTS calculation at: P 1.000000 (bars), '
        'T 1300.000000 (C)\n'
        '...Quadratic convergence failure. Aborting.\n'
    )

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='other than the isothermal request',
    ):
        backend._parse_single_point_stdout(
            output,
            requested_temperature_C=1400.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
            total_input_kg=100.0,
            run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
            system_output='',
            fO2_constraint={'path': 'Absolute', 'offset': -9.0},
        )


def test_alphamelts_subprocess_failure_line_rejects_temperature_mismatch():
    # Regression for the request-echo defect: with NO banner line, the
    # failure line's temperature is the only executed-T evidence. A parser
    # that echoes the requested temperature would sail past this mismatch
    # (requested 1250.0 vs executed 1249.414062 from the failure line).
    backend = AlphaMELTSBackend()
    output = (
        '<> Found the liquidus at T = 1249.41 (C).\n'
        '...Quadratic convergence failure. Aborting.\n'
        'Initial calculation failed (1.000000 bars, 1249.414062 C)!\n'
    )

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='other than the isothermal request',
    ):
        backend._parse_single_point_stdout(
            output,
            requested_temperature_C=1250.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
            total_input_kg=100.0,
            run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
            system_output='',
            fO2_constraint={'path': 'Absolute', 'offset': -9.0},
        )


def test_parse_liquidus_C_refuses_unparseable_engine_token():
    backend = AlphaMELTSBackend()
    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='unparseable engine numeric token',
    ) as excinfo:
        backend._parse_liquidus_C('Found the liquidus at T = ... (C)')
    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING
    )


def test_parse_liquidus_C_refuses_nonfinite_engine_token():
    backend = AlphaMELTSBackend()
    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='non-finite engine numeric token',
    ) as excinfo:
        backend._parse_liquidus_C('Found the liquidus at T = 1e999 (C)')
    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING
    )


def test_parse_single_point_stdout_unparseable_T_is_typed_contract_error():
    backend = AlphaMELTSBackend()
    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='unparseable engine numeric token',
    ) as excinfo:
        backend._parse_single_point_stdout(
            'Initial alphaMELTS calculation at: bogus T ... (C)',
            requested_temperature_C=1500.0,
            pressure_bar=1.0,
            fO2_log=-8.0,
            total_input_kg=0.1,
            run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
            system_output='',
            fO2_constraint={},
        )
    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_SYSTEM_OUTPUT_MISSING
    )
    assert type(excinfo.value) is AlphaMELTSSubprocessContractError


def test_alphamelts_reset_sentinel_is_not_an_executed_temperature():
    backend = AlphaMELTSBackend()
    output = (
        'Initial calculation failed (1.000000 bars, 1250.000000 C)!\n'
        'Initial calculation failed (0.000000 bars, -273.150000 C)!\n'
    )

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1250.0,
        system_output='',
    )

    assert result.status == 'out_of_domain'
    assert result.temperature_C == pytest.approx(1250.0)
    assert result.diagnostics['backend_status_reason'] == 'no_convergence'


def test_alphamelts_reset_sentinel_alone_fails_closed():
    backend = AlphaMELTSBackend()
    output = 'Initial calculation failed (0.000000 bars, -273.150000 C)!\n'

    with pytest.raises(AlphaMELTSSubprocessContractError) as excinfo:
        _parse_subprocess_fixture(
            backend,
            output,
            temperature_C=1250.0,
            system_output='',
        )

    assert excinfo.value.backend_failure_reason_code == 'executed_temperature_missing'


def test_alphamelts_final_assemblage_accumulates_numbered_phase_instances():
    backend = AlphaMELTSBackend()
    output = (
        '<> Stable spinel assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), T 1400.000000 (C)\n'
        'spinel1: 90.0 g\n'
        '<> Stable spinel assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), T 1400.000000 (C)\n'
        'spinel1: 40.0 g\n'
        'spinel2: 60.0 g\n'
    )

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1400.0,
    )

    assert result.phase_masses_kg == {'spinel': pytest.approx(0.1)}
    assert result.diagnostics['phase_instance_masses_solver_basis_kg'] == {
        'spinel1': pytest.approx(0.04),
        'spinel2': pytest.approx(0.06),
    }


def test_alphamelts_subprocess_requires_finite_absolute_fo2_echo():
    backend = AlphaMELTSBackend()
    output = (
        '<> Stable liquid assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), '
        'T 1400.000000 (C)\n'
        'liquid: SiO2\n100.0 g 100.0\nMelt fraction = 1.0\n'
    )
    system_output = (
        'index Pressure Temperature fO2(absolute) rhol viscosity\n'
        '1 1.0 1400.0 n/a 2.6 1.4\n'
    )

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='lacks absolute engine fO2 echo',
    ):
        backend._parse_single_point_stdout(
            output,
            requested_temperature_C=1400.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
            total_input_kg=100.0,
            run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
            system_output=system_output,
            fO2_constraint={'path': 'Absolute', 'offset': -9.0},
        )


def test_alphamelts_subprocess_serializes_configured_qfm_buffer(tmp_path):
    backend = AlphaMELTSBackend()
    backend._redox_buffer = 'QFM'
    backend._fo2_offset = -1.5

    constraint = backend._subprocess_fo2_constraint(-9.0)
    path = tmp_path / 'input.melts'
    backend._write_melts_file(
        path,
        _melts_domain_composition(),
        1400.0,
        1.0,
        fO2_path=constraint[0],
        fO2_offset=constraint[1],
    )

    text = path.read_text()
    assert 'Log fO2 Path: FMQ' in text
    assert 'Log fO2 Offset: -1.5' in text
    assert 'Log fO2 Delta:' not in text


def test_alphamelts_not_an_input_omits_subprocess_fo2_constraint(
    monkeypatch,
    tmp_path,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    captured = {}

    def transport(
        temperature_C,
        comp_wt,
        fO2_log,
        pressure_bar,
        warnings=None,
        **kwargs,
    ):
        captured.update(
            temperature_C=temperature_C,
            composition=comp_wt,
            fO2_log=fO2_log,
            pressure_bar=pressure_bar,
            warnings=warnings,
            **kwargs,
        )
        return EquilibriumResult(
            status='ok',
            activity_coefficients={'SiO2': 0.4},
            liquid_fraction=1.0,
        )

    monkeypatch.setattr(backend, '_equilibrate_subprocess', transport)
    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg={'SiO2': 0.5, 'CaO': 0.25, 'Al2O3': 0.25},
        fO2_log=None,
        pressure_bar=1.0,
        redox_mode='not_an_input',
        subprocess_run_mode='isothermal',
    )

    assert result.status == 'ok'
    assert result.activity_coefficients == {'SiO2': 0.4}
    assert captured['fO2_log'] is None
    assert captured['run_mode'] is AlphaMELTSSubprocessRunMode.ISOTHERMAL

    constraint = backend._subprocess_fo2_constraint(
        None,
        redox_mode='not_an_input',
    )
    path = tmp_path / 'input.melts'
    backend._write_melts_file(
        path,
        {'SiO2': 50.0, 'CaO': 30.0, 'Al2O3': 20.0},
        1400.0,
        1.0,
        fO2_path=constraint[0],
        fO2_offset=constraint[1],
    )
    text = path.read_text()
    assert 'Log fO2 Path:' not in text
    assert 'Log fO2 Offset:' not in text


def test_alphamelts_not_an_input_ignores_default_fO2_echo():
    backend = AlphaMELTSBackend()
    temperature_C = 1400.0
    output = (
        '<> Stable liquid assemblage achieved.\n'
        'Initial alphaMELTS calculation at: P 1.000000 (bars), '
        'T 1400.000000 (C)\n'
        'liquid: SiO2 Al2O3 CaO\n'
        '100.0 g 50 20 30\n'
        'Melt fraction = 1.0\n'
    )
    table_outputs = {
        'System_main_tbl.txt': _system_main_fixture(
            temperature_C=temperature_C,
            fO2_log=0.0,
        ),
        'Phase_main_tbl.txt': (
            'index 1 Pressure 1.00 Temperature 1400.00 SiO2 Al2O3 CaO\n'
            'liquid1 100.0 -1059377.1 268.91 34.56 143.47 1.409 '
            '50 20 30\n'
        ),
        'Solid_comp_tbl.txt': (
            'index Pressure Temperature mass SiO2 Al2O3 CaO\n'
            '1 1.00 1400.00 0.0 ---\n'
        ),
        'Bulk_comp_tbl.txt': (
            'index Pressure Temperature mass SiO2 Al2O3 CaO\n'
            '1 1.00 1400.00 100.0 50 20 30\n'
        ),
        'Liquid_comp_tbl.txt': (
            'index Pressure Temperature mass SiO2 Al2O3 CaO\n'
            '1 1.00 1400.00 100.0 50 20 30\n'
        ),
    }

    result = backend._parse_single_point_stdout(
        output,
        requested_temperature_C=temperature_C,
        pressure_bar=1.0,
        fO2_log=None,
        total_input_kg=0.1,
        run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
        system_output=_system_main_fixture(
            temperature_C=temperature_C,
            fO2_log=0.0,
        ),
        fO2_constraint={'path': None, 'offset': None},
        redox_mode='not_an_input',
        table_outputs=table_outputs,
    )

    assert result.status == 'ok'
    assert result.fO2_log is None
    assert result.printed_fO2_echo_log is None
    assert result.diagnostics.get('engine_reported_fO2_log') is None
    assert result.diagnostics.get('printed_fO2_echo_log') is None
    assert result.diagnostics['fO2_output_status'] == 'not_reported'
    assert result.diagnostics['fO2_output_status_reason'] == (
        'not_an_input_default_column'
    )


def test_alphamelts_python_api_not_an_input_omits_configured_buffer(monkeypatch):
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._redox_buffer = 'QFM'
    backend._fo2_offset = -1.5
    captured = {}

    monkeypatch.setattr(backend, '_require_petthermotools_runtime', lambda: object())
    monkeypatch.setattr(backend, '_to_petthermotools_liq_comp', lambda comp: comp)
    monkeypatch.setattr(backend, '_melts_model_code', lambda: 1)

    def run(operation, *, kwargs):
        captured['operation'] = operation
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(backend, '_run_petthermotools_isolated', run)
    monkeypatch.setattr(
        backend,
        '_parse_petthermotools_result',
        lambda *_args, **_kwargs: EquilibriumResult(status='out_of_domain'),
    )

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg={'SiO2': 0.5, 'CaO': 0.25, 'Al2O3': 0.25},
        fO2_log=None,
        pressure_bar=1.0,
        redox_mode='not_an_input',
    )

    assert result.status == 'out_of_domain'
    assert captured['operation'] == 'equilibrate_MELTS'
    assert captured['fO2_buffer'] is None
    assert captured['fO2_offset'] is None


def test_alphamelts_python_api_keeps_activity_when_fO2_is_not_an_input(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    vapor_calls = []

    class VapoRockSpy:
        def is_available(self):
            return True

        def equilibrate(self, **kwargs):
            vapor_calls.append(kwargs)
            return types.SimpleNamespace(
                status='ok', vapor_pressures_Pa={'SiO': 1.0}
            )

    backend._vaporock_available = True
    backend._vaporock_helper = VapoRockSpy()
    monkeypatch.setattr(backend, '_require_petthermotools_runtime', lambda: object())
    monkeypatch.setattr(backend, '_to_petthermotools_liq_comp', lambda comp: comp)
    monkeypatch.setattr(backend, '_melts_model_code', lambda: 1)
    native_result = {
        'Conditions': {'mass': 100.0, 'P_bar': 1.0, 'logfO2': 0.0},
        'liquid1': {'SiO2_Liq': 70.0, 'CaO_Liq': 30.0},
        'liquid1_prop': {'mass': 100.0},
        'Activities': {'liquid1': {'SiO2_Liq': 0.4}},
    }
    monkeypatch.setattr(
        backend,
        '_run_petthermotools_isolated',
        lambda *_args, **_kwargs: native_result,
    )

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg={'SiO2': 0.7, 'CaO': 0.3},
        fO2_log=None,
        pressure_bar=1.0,
        redox_mode='not_an_input',
    )

    assert result.status == 'ok'
    assert result.activity_coefficients == {'SiO2': 0.4}
    assert result.vapor_pressures_Pa == {}
    _assert_no_fo2_or_qfm_publication(
        result,
        reason='not_an_input_default_column',
    )
    assert result.diagnostics['vapor_pressure_backend_status'] == 'not_attempted'
    assert result.diagnostics['vapor_pressure_backend_status_reason'] == (
        'fO2_not_an_input'
    )
    assert result.diagnostics['authoritative_for_requested_vapor_pressure'] is False
    assert backend._mode == 'python_api'
    assert vapor_calls == []


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_keeps_activity_when_fO2_is_not_an_input(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/fake/alphamelts')
    launches = []

    def fake_run(args, *, cwd, **kwargs):
        launches.append((args, kwargs))
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )

    def parsed_native_echo(_output, **kwargs):
        return EquilibriumResult(
            temperature_C=kwargs['requested_temperature_C'],
            pressure_bar=kwargs['pressure_bar'],
            fO2_log=0.0,
            requested_fO2_log=0.0,
            printed_fO2_echo_log=0.0,
            system_fO2_delta_QFM=5.118,
            status='ok',
            liquid_fraction=1.0,
            liquid_composition_wt_pct={
                'SiO2': 50.0,
                'CaO': 25.0,
                'Al2O3': 25.0,
            },
            activity_coefficients={'SiO2': 0.4},
            diagnostics={
                'engine_reported_fO2_log': 0.0,
                'printed_fO2_echo_log': 0.0,
                'system_fO2_delta_QFM': 5.118,
                'fO2_buffer': 'QFM',
                'fO2_offset': 5.118,
                'fO2_output_status': 'not_reported',
                'fO2_output_status_reason': 'not_an_input_default_column',
            },
        )

    monkeypatch.setattr(
        backend,
        '_parse_single_point_stdout',
        parsed_native_echo,
    )

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg={'SiO2': 0.5, 'CaO': 0.25, 'Al2O3': 0.25},
        fO2_log=None,
        pressure_bar=1.0,
        redox_mode='not_an_input',
        subprocess_run_mode='isothermal',
    )

    assert len(launches) == 1
    assert result.status == 'ok'
    assert result.liquid_fraction == 1.0
    assert result.activity_coefficients == {'SiO2': 0.4}
    assert result.fO2_log is None
    assert result.vapor_pressures_Pa == {}
    _assert_no_fo2_or_qfm_publication(
        result,
        reason='not_an_input_default_column',
    )
    assert result.diagnostics['vapor_pressure_backend_status'] == 'not_attempted'
    assert result.diagnostics['vapor_pressure_backend_status_reason'] == (
        'fO2_not_an_input'
    )


def test_alphamelts_intrinsic_none_still_refuses_without_redox_mode():
    backend = AlphaMELTSBackend()

    with pytest.raises(ValueError, match='intrinsic closed-system fO2'):
        backend.equilibrate(
            temperature_C=1400.0,
            composition_kg={'SiO2': 0.7, 'Al2O3': 0.3},
            fO2_log=None,
            pressure_bar=1.0,
        )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_not_an_input_na_silica_below_crash_floor_refuses_before_binary(
    monkeypatch,
):
    import simulator.melt_backend.alphamelts as alphamelts_module

    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    launches = []
    monkeypatch.setattr(
        alphamelts_module,
        'engine_commissioning',
        lambda *_args, **_kwargs: pytest.fail(
            'subprocess preflight must reuse the commissioning assessment'
        ),
        raising=False,
    )

    def fake_run(*args, **kwargs):
        launches.append((args, kwargs))
        raise AssertionError('the crash-floor guard must run before launch')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg={'SiO2': 0.30, 'Na2O': 0.70},
        fO2_log=None,
        pressure_bar=1.0,
        redox_mode='not_an_input',
        subprocess_run_mode='isothermal',
    )

    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == 'silicate_window'
    assert any('crash floor' in warning.lower() for warning in result.warnings)
    assert launches == []


def test_alphamelts_python_api_clamped_pressure_reports_solved_condition(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._vaporock_available = True
    backend._vaporock_helper = _vaporock_helper_returning({'SiO': 0.25})
    seen = {}

    def fake_parse(
        results,
        *,
        temperature_C,
        pressure_bar,
        fO2_log,
        comp_wt,
        total_input_kg,
        require_solved_fo2,
        warnings=None,
        diagnostics=None,
    ):
        return EquilibriumResult(
            temperature_C=temperature_C,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
            phases_present=['liquid'],
            phase_masses_kg={'liquid': 1.0},
            liquid_fraction=1.0,
            liquid_composition_wt_pct={'SiO2': 100.0},
            warnings=list(warnings or []),
            status='ok',
            diagnostics=dict(diagnostics or {}),
        )

    monkeypatch.setattr(
        backend,
        '_require_petthermotools_runtime',
        lambda: object(),
    )
    monkeypatch.setattr(
        backend,
        '_run_petthermotools_isolated',
        lambda operation, *, kwargs: (
            seen.update(operation=operation, **kwargs) or {'ok': True}
        ),
    )
    monkeypatch.setattr(backend, '_parse_petthermotools_result', fake_parse)
    monkeypatch.setattr(
        backend,
        '_activities_times_antoine_or_fail',
        lambda *args, **kwargs: {},
    )

    result = backend._equilibrate_python(
        1600.0,
        _melts_domain_composition(),
        -9.0,
        1e-9,
    )

    assert seen['P_bar'] == pytest.approx(1e-6)
    assert seen['operation'] == 'equilibrate_MELTS'
    assert result.temperature_C == pytest.approx(1600.0)
    assert result.pressure_bar == pytest.approx(1e-6)
    assert result.diagnostics['operating_point_clamped'] is True
    assert result.diagnostics['temperature_clamped'] is False
    assert result.diagnostics['pressure_clamped'] is True
    assert result.diagnostics['melt_model_id'] == 'MELTS-v1.0'
    assert result.diagnostics['melt_extrap_status'] == 'extrapolated'
    assert result.diagnostics['melt_extrap_sigma_log10_P'] > 0.0
    assert (
        result.diagnostics['instrument_status']
        == 'status_bearing_non_authoritative'
    )
    assert result.diagnostics['requested_pressure_bar'] == pytest.approx(1e-9)
    assert result.diagnostics['solved_pressure_bar'] == pytest.approx(1e-6)
    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status'] == 'out_of_domain'
    assert (
        result.diagnostics['backend_status_reason']
        == 'clamped_operating_point'
    )
    assert (
        result.diagnostics['authoritative_for_requested_conditions']
        is False
    )
    assert any('clamped operating point' in warning for warning in result.warnings)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_signal_exit_returns_typed_crash_without_mode_flip(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            return types.SimpleNamespace(
                returncode=-6,
                stdout='... liquidus search stopped mid-stream',
                stderr='',
            )
        return types.SimpleNamespace(returncode=0, stdout='stable', stderr='')

    def fake_parse(*args, **kwargs):
        return EquilibriumResult(
            temperature_C=kwargs['requested_temperature_C'],
            pressure_bar=kwargs['pressure_bar'],
            fO2_log=kwargs['fO2_log'],
            phases_present=['liquid'],
            phase_masses_kg={'liquid': 1.0},
            liquid_fraction=1.0,
            status='ok',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    monkeypatch.setattr(backend, '_parse_single_point_stdout', fake_parse)
    monkeypatch.setattr(
        backend,
        '_builtin_vapor_projection_for_subprocess',
        lambda _eq: (
            {'Na': 1.0},
            {'Na': 'builtin_authoritative:test'},
            {'test_stub': True},
        ),
    )

    first = backend.equilibrate(
        temperature_C=1600.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )
    second = backend.equilibrate(
        temperature_C=1600.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert first.status == 'out_of_domain'
    assert first.diagnostics['backend_failure_reason_code'] == (
        ALPHAMELTS_REASON_SUBPROCESS_DIED
    )
    assert first.diagnostics['backend_failure_category'] == 'engine_crash'
    assert first.diagnostics['subprocess_failure']['signal'] == 'SIGABRT'
    assert first.diagnostics['out_of_domain_crash_point'][
        'composition_wt_pct'
    ]
    assert any('SIGABRT' in warning for warning in first.warnings)
    assert backend._mode == 'subprocess'
    assert second.status == 'ok'
    assert len(calls) == 2


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_timeout_returns_typed_status_without_mode_flip(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    seen = {}

    def fake_run(*args, **kwargs):
        seen['timeout'] = kwargs['timeout']
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs['timeout'])

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )

    result = backend.equilibrate(
        temperature_C=1600.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == ALPHAMELTS_REASON_TIMEOUT
    assert result.diagnostics['backend_failure_reason_code'] == (
        ALPHAMELTS_REASON_TIMEOUT
    )
    assert result.diagnostics['backend_failure_category'] == 'not_converged'
    assert any('timed out' in warning for warning in result.warnings)
    assert seen['timeout'] == 20.0
    assert backend._mode == 'subprocess'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group contract')
def test_alphamelts_timeout_cleanup_oserror_is_secondary_to_typed_status(
    monkeypatch,
    tmp_path,
    caplog,
):
    escaped_pid_path = tmp_path / 'escaped.pid'
    launcher = tmp_path / 'launcher.py'
    launcher.write_text('\n'.join((
        'import os',
        'import pathlib',
        'import subprocess',
        'import sys',
        'import time',
        'child = subprocess.Popen(',
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],",
        '    start_new_session=True,',
        '    stdout=subprocess.DEVNULL,',
        '    stderr=subprocess.DEVNULL,',
        ')',
        "pathlib.Path(os.environ['ALPHAMELTS_TEST_ESCAPED_PID']).write_text(",
        '    str(child.pid)',
        ')',
        'time.sleep(60)',
    )))
    binary = tmp_path / 'alphamelts2'
    binary.write_text(
        '#!/bin/sh\nexec /usr/bin/env python3 "$ALPHAMELTS_TEST_LAUNCHER"\n'
    )
    binary.chmod(0o755)
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = binary
    backend._timeout_s = 0.8

    def deny_process_group_kill(*_args):
        raise PermissionError(1, 'poisoned process-group kill')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.os.killpg',
        deny_process_group_kill,
    )
    monkeypatch.setenv(
        'ALPHAMELTS_TEST_ESCAPED_PID',
        str(escaped_pid_path),
    )
    monkeypatch.setenv('ALPHAMELTS_TEST_LAUNCHER', str(launcher))
    caplog.set_level(
        'WARNING',
        logger='simulator.melt_backend.alphamelts',
    )

    escaped_pid = None
    started = time.monotonic()
    try:
        result = backend.equilibrate(
            temperature_C=1600.0,
            composition_kg=_melts_domain_composition(),
            fO2_log=-9.0,
            pressure_bar=1.0,
            subprocess_run_mode='isothermal',
        )
        elapsed_s = time.monotonic() - started
        escaped_pid = int(escaped_pid_path.read_text())

        assert elapsed_s < 1.5
        assert result.status == 'out_of_domain'
        assert (
            result.diagnostics['backend_status_reason']
            == ALPHAMELTS_REASON_TIMEOUT
        )
        failure = result.diagnostics['subprocess_failure']
        assert failure['process_group_killed'] is False
        assert failure['launcher_reaped'] is True
        assert (
            failure['descendant_containment']
            == ALPHAMELTS_DESCENDANT_CONTAINMENT
        )
        assert 'process-group kill failed' in caplog.text
        os.kill(escaped_pid, 0)
    finally:
        if escaped_pid is not None:
            try:
                os.kill(escaped_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group contract')
def test_alphamelts_timeout_documents_escaped_descendant_out_of_scope(
    tmp_path,
):
    escaped_pid_path = tmp_path / 'escaped.pid'
    launcher = '\n'.join((
        'import pathlib',
        'import subprocess',
        'import sys',
        'import time',
        'child = subprocess.Popen(',
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],",
        '    start_new_session=True,',
        '    stdout=subprocess.DEVNULL,',
        '    stderr=subprocess.DEVNULL,',
        ')',
        'pathlib.Path(sys.argv[1]).write_text(str(child.pid))',
        'time.sleep(60)',
    ))
    escaped_pid = None
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired) as exc_info:
            _run_alphamelts_subprocess(
                [sys.executable, '-c', launcher, str(escaped_pid_path)],
                timeout=0.4,
            )
        elapsed_s = time.monotonic() - started
        escaped_pid = int(escaped_pid_path.read_text())

        assert elapsed_s < 1.0
        assert exc_info.value.process_group_killed is True
        assert exc_info.value.launcher_reaped is True
        assert (
            exc_info.value.descendant_containment
            == ALPHAMELTS_DESCENDANT_CONTAINMENT
            == 'process_group'
        )
        os.kill(escaped_pid, 0)
    finally:
        if escaped_pid is not None:
            try:
                os.kill(escaped_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_alphamelts_cleanup_reaps_launcher_after_retry_kill(monkeypatch):
    events = []

    class FakeProcess:
        pid = 12345
        stdin = None
        stdout = None
        stderr = None

        def poll(self):
            return None

        def wait(self, *, timeout):
            events.append(('wait', timeout))
            if len([event for event in events if event[0] == 'wait']) == 1:
                raise subprocess.TimeoutExpired('alphamelts2', timeout)
            return -signal.SIGKILL

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._kill_alphamelts_process_group',
        lambda _process: events.append(('kill',)) or True,
    )

    assert _cleanup_alphamelts_subprocess(
        FakeProcess(),
        deadline=time.monotonic() + 0.2,
        group_killed=False,
    ) is True
    assert [event[0] for event in events] == ['kill', 'wait', 'kill', 'wait']
    assert events[3][1] <= 0.2


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_below_certified_t_notices_and_still_launches(
    monkeypatch,
):
    """t-894: certified T band is notice+run, not a pre-equilibrate refusal.

    Spy the real launch boundary (``_run_alphamelts_subprocess``). Restoring
    the old ``T < 800 C`` refusal inside ``_equilibrate_subprocess`` must
    make this test fail.
    """
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    launches = []
    temperature_C = 75.0

    def fake_run(args, **kwargs):
        argv = list(args[0] if args and isinstance(args[0], (list, tuple)) else args)
        if argv and argv[-1] == '--version':
            return types.SimpleNamespace(
                returncode=0, stdout='alphaMELTS fake\n', stderr=''
            )
        launches.append(argv)
        cwd = Path(kwargs['cwd'])
        (cwd / 'System_main_tbl.txt').write_text(
            _system_main_fixture(temperature_C=temperature_C)
        )
        (cwd / 'Phase_main_tbl.txt').write_text(
            f'index 1 Pressure 1.00 Temperature {temperature_C:.2f} '
            'SiO2 Al2O3 FeO MgO CaO Na2O\n'
            'liquid1 100.0 -1059377.1 268.91 34.56 143.47 1.409 '
            '50 15 10 10 10 5\n'
        )
        (cwd / 'Solid_comp_tbl.txt').write_text(
            'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {temperature_C:.2f} 0.0 ---\n'
        )
        (cwd / 'Bulk_comp_tbl.txt').write_text(
            'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {temperature_C:.2f} 100.0 50 15 10 10 10 5\n'
        )
        (cwd / 'Liquid_comp_tbl.txt').write_text(
            'index Pressure Temperature mass SiO2 Al2O3 FeO MgO CaO Na2O\n'
            f'1 1.00 {temperature_C:.2f} 100.0 50 15 10 10 10 5\n'
        )
        return types.SimpleNamespace(
            returncode=0,
            stdout=(
                '<> Stable liquid assemblage achieved.\n'
                'Initial alphaMELTS calculation at: P 1.000000 (bars), '
                f'T {temperature_C:.6f} (C)\n'
                'liquid: SiO2 Al2O3 FeO MgO CaO Na2O\n'
                '100.0 g 50 15 10 10 10 5\n'
                'Melt fraction = 1.0\n'
            ),
            stderr='',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    monkeypatch.setattr(
        backend,
        '_builtin_vapor_projection_for_subprocess',
        lambda _eq: ({}, {}, {'vapor_pressure_zero_reason': 'test_stub'}),
    )

    result = backend.equilibrate(
        temperature_C=temperature_C,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert launches, 'certified-band T must still launch the subprocess'
    assert result.diagnostics['authority'] == 'extrapolated'
    assert result.diagnostics['commissioning_notice']['kind'] == (
        'engine_commissioning'
    )
    assert 'certified_band' in result.diagnostics
    assert backend._mode == 'subprocess'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_operating_floor_is_inclusive(monkeypatch):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return types.SimpleNamespace(returncode=-6, stdout='', stderr='')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )

    result = backend.equilibrate(
        temperature_C=800.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == (
        ALPHAMELTS_REASON_SUBPROCESS_DIED
    )
    assert len(calls) == 1
    assert calls[0][1]['timeout'] == 20.0


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_python_native_hang_is_killed_and_marks_unavailable(
    monkeypatch,
):
    events = []

    class FakeConnection:
        def poll(self, timeout):
            events.append(('poll', timeout))
            return False

        def recv(self):
            raise AssertionError('timed-out worker must not be read')

        def close(self):
            events.append(('close',))

    class FakeProcess:
        alive = True

        def start(self):
            events.append(('start',))

        def join(self, timeout):
            events.append(('join', timeout))

        def is_alive(self):
            return self.alive

        def terminate(self):
            events.append(('terminate',))

        def kill(self):
            events.append(('kill',))
            self.alive = False

    class FakeContext:
        def Pipe(self, duplex):
            assert duplex is True
            return FakeConnection(), FakeConnection()

        def Process(self, **kwargs):
            assert kwargs['daemon'] is True
            return FakeProcess()

    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._pet_payload_preloaded = True
    backend._pet_melts = object()
    backend._pet_module = types.SimpleNamespace()
    backend._timeout_s = 3.5
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.multiprocessing.get_context',
        lambda method: FakeContext() if method == 'spawn' else None,
    )

    with pytest.raises(AlphaMELTSSubprocessContractError) as excinfo:
        backend._equilibrate_python(
            450.0,
            _melts_domain_composition(),
            -9.0,
            0.01,
        )

    assert excinfo.value.backend_failure_reason_code == ALPHAMELTS_REASON_TIMEOUT
    assert excinfo.value.backend_failure_category == 'not_converged'
    assert backend.is_available() is False
    assert ('poll', 3.5) in events
    assert [event[0] for event in events][-5:] == [
        'join', 'terminate', 'join', 'kill', 'join',
    ]


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_python_worker_start_failure_closes_pipes(monkeypatch):
    events = []

    class FakeConnection:
        def close(self):
            events.append('close')

    class FakeProcess:
        def start(self):
            raise OSError('spawn unavailable')

    class FakeContext:
        def Pipe(self, duplex):
            assert duplex is True
            return FakeConnection(), FakeConnection()

        def Process(self, **kwargs):
            assert kwargs['daemon'] is True
            return FakeProcess()

    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.multiprocessing.get_context',
        lambda method: FakeContext() if method == 'spawn' else None,
    )

    with pytest.raises(AlphaMELTSSubprocessContractError) as excinfo:
        backend._run_petthermotools_isolated('equilibrate_MELTS')

    assert excinfo.value.backend_failure_reason_code == (
        ALPHAMELTS_REASON_SUBPROCESS_DIED
    )
    assert events == ['close', 'close']


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_petthermotools_warm_worker_is_opt_in_with_cold_fallback(monkeypatch):
    observed = []

    def fake_initialize_petthermotools(self, *, require_petthermotools):
        observed.append((
            self._pet_warm_enabled,
            self._pet_warm_timeout_s,
            require_petthermotools,
        ))
        self._mode = 'python_api'

    monkeypatch.setattr(
        AlphaMELTSBackend,
        '_initialize_petthermotools',
        fake_initialize_petthermotools,
    )
    monkeypatch.setattr(
        'simulator.melt_backend.vaporock.VapoRockBackend.initialize',
        lambda self, _config: True,
    )
    monkeypatch.setattr(
        'simulator.melt_backend.vaporock.VapoRockBackend.is_available',
        lambda self: True,
    )

    warm = AlphaMELTSBackend()
    assert warm.initialize({
        'mode': 'python_api',
        'warm_worker': True,
    }) is True
    cold = AlphaMELTSBackend()
    assert cold.initialize({
        'mode': 'python_api',
        'warm_worker': False,
        'timeout_s': 37.5,
    }) is True

    assert observed == [
        (True, 3.0, True),
        (False, 3.0, True),
    ]


def test_petthermotools_warm_handler_rebuilds_mutable_native_payload():
    from simulator.melt_backend.alphamelts import (
        _handle_petthermotools_request,
    )

    payloads = []

    class FakeModule:
        @staticmethod
        def equilibrate_MELTS(*, melts):
            payloads.append(melts)
            return {'payload_index': len(payloads)}

    loader_calls = []

    def loader(model_code):
        payload = {'model_code': model_code, 'sequence': len(loader_calls)}
        loader_calls.append(payload)
        return payload

    resource = {
        'module': FakeModule(),
        'loader': loader,
        'model_code': 1,
    }
    request = {'operation': 'equilibrate_MELTS'}

    assert _handle_petthermotools_request(resource, request, None) == {
        'payload_index': 1,
    }
    assert _handle_petthermotools_request(resource, request, None) == {
        'payload_index': 2,
    }
    assert payloads[0] is not payloads[1]
    assert len(loader_calls) == 2


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_python_worker_revalidates_timeout_before_spawn(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._timeout_s = math.inf
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.multiprocessing.get_context',
        lambda _method: (_ for _ in ()).throw(
            AssertionError('invalid timeout must refuse before worker spawn')
        ),
    )

    with pytest.raises(
        AlphaMELTSConfigurationError,
        match='timeout_s.*finite and positive',
    ):
        backend._run_petthermotools_isolated('equilibrate_MELTS')


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_uses_configured_timeout(monkeypatch):
    backend = AlphaMELTSBackend()
    monkeypatch.setattr(
        backend,
        '_find_project_binary',
        lambda _engine_root: Path('/tmp/fake-alphamelts'),
    )
    assert backend.initialize({'mode': 'subprocess', 'timeout_s': 37.5}) is True
    seen = {}

    def fake_run(*args, **kwargs):
        seen['timeout'] = kwargs['timeout']
        return types.SimpleNamespace(returncode=-6, stdout='', stderr='')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )

    result = backend.equilibrate(
        temperature_C=1600.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_failure_reason_code'] == (
        ALPHAMELTS_REASON_SUBPROCESS_DIED
    )
    assert seen['timeout'] == 37.5
    assert backend._mode == 'subprocess'


@pytest.mark.parametrize(
    'timeout_s',
    [math.inf, -math.inf, math.nan, 0.0, -1.0],
)
def test_alphamelts_timeout_config_must_be_finite_and_positive(
    monkeypatch,
    timeout_s,
):
    backend = AlphaMELTSBackend()
    monkeypatch.setattr(
        backend,
        '_find_project_binary',
        lambda _engine_root: Path('/tmp/fake-alphamelts'),
    )

    with pytest.raises(
        AlphaMELTSConfigurationError,
        match='timeout_s.*finite and positive',
    ):
        backend.initialize({'mode': 'subprocess', 'timeout_s': timeout_s})


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_missing_binary_is_loud_and_disables_mode(monkeypatch):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')

    def fake_run(*args, **kwargs):
        raise FileNotFoundError('missing binary')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )

    with pytest.raises(RuntimeError, match='binary not found') as excinfo:
        backend.equilibrate(
            temperature_C=1600.0,
            composition_kg=_melts_domain_composition(),
            fO2_log=-9.0,
            pressure_bar=1.0,
            subprocess_run_mode='isothermal',
        )

    assert (
        getattr(excinfo.value, 'backend_status_reason')
        == ALPHAMELTS_REASON_MISSING_BINARY
    )
    assert (
        getattr(excinfo.value, 'backend_failure_reason_code')
        == ALPHAMELTS_REASON_MISSING_BINARY
    )
    assert (
        getattr(excinfo.value, 'backend_failure_category')
        == OutOfDomainReason.BACKEND_UNAVAILABLE.value
    )
    assert 'binary' in getattr(
        excinfo.value,
        'backend_status_reason_message',
    )
    assert backend._mode is None


def test_alphamelts_subprocess_unconfigured_binary_reports_missing_binary():
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = None
    backend._engine_path = None

    with pytest.raises(RuntimeError, match='not configured') as excinfo:
        backend.equilibrate(
            temperature_C=1600.0,
            composition_kg=_melts_domain_composition(),
            fO2_log=-9.0,
            pressure_bar=1.0,
            subprocess_run_mode='isothermal',
        )

    assert (
        getattr(excinfo.value, 'backend_status_reason')
        == ALPHAMELTS_REASON_MISSING_BINARY
    )
    assert (
        getattr(excinfo.value, 'backend_failure_reason_code')
        == ALPHAMELTS_REASON_MISSING_BINARY
    )
    assert (
        getattr(excinfo.value, 'backend_failure_category')
        == OutOfDomainReason.BACKEND_UNAVAILABLE.value
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_positive_exit_stays_loud_without_mode_flip(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        lambda *args, **kwargs: types.SimpleNamespace(
            returncode=2,
            stdout='',
            stderr='wrapper error',
        ),
    )

    with pytest.raises(RuntimeError, match='returncode 2') as excinfo:
        backend.equilibrate(
            temperature_C=1600.0,
            composition_kg=_melts_domain_composition(),
            fO2_log=-9.0,
            pressure_bar=1.0,
            subprocess_run_mode='isothermal',
        )

    assert (
        getattr(excinfo.value, 'backend_status_reason')
        == ALPHAMELTS_REASON_NONZERO_EXIT
    )
    assert (
        getattr(excinfo.value, 'backend_failure_reason_code')
        == ALPHAMELTS_REASON_NONZERO_EXIT
    )
    assert getattr(excinfo.value, 'backend_failure_category') == 'not_converged'
    assert backend._mode == 'subprocess'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_subprocess_exit_zero_without_assemblage_stays_loud(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = Path('/tmp/fake-alphamelts')

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        lambda *args, **kwargs: types.SimpleNamespace(
            returncode=0,
            stdout='successful run but changed format',
            stderr='',
        ),
    )

    with pytest.raises(
        RuntimeError,
        match='no parseable phase assemblage',
    ) as excinfo:
        backend.equilibrate(
            temperature_C=1600.0,
            composition_kg=_melts_domain_composition(),
            fO2_log=-9.0,
            pressure_bar=1.0,
            subprocess_run_mode='isothermal',
        )

    assert (
        getattr(excinfo.value, 'backend_status_reason')
        == ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT
    )
    assert (
        getattr(excinfo.value, 'backend_failure_reason_code')
        == ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT
    )
    assert getattr(excinfo.value, 'backend_failure_category') == 'not_converged'

    assert backend._mode == 'subprocess'


def test_configured_unavailable_alphamelts_backend_fail_closes():
    backend = AlphaMELTSBackend()
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {
            "oxide": {
                "label": "Oxide",
                "composition_wt_pct": {"SiO2": 100.0},
            }
        },
        {"metals": {}, "oxide_vapors": {}},
    )
    sim.load_batch("oxide", mass_kg=1.0)

    with pytest.raises(RuntimeError, match='AlphaMELTSBackend is unavailable'):
        sim._get_equilibrium()


def test_alphamelts_vapor_species_follow_vaporock_delegate():
    backend = AlphaMELTSBackend()
    delegate = alphamelts_module.VapoRockBackend()
    backend._vaporock_available = True
    backend._vaporock_helper = delegate

    species = backend.get_vapor_species()
    assert species == delegate.get_vapor_species()
    assert {'SiO2_gas', 'CrO2', 'O', 'O2'} <= set(species)

    backend._vaporock_available = False
    assert backend.get_vapor_species() == [
        'Na', 'K', 'Fe', 'Mg', 'Ca', 'SiO', 'Mn', 'Cr'
    ]


def test_alphamelts_rejects_metal_and_gas_account_inputs():
    backend = AlphaMELTSBackend()

    result = backend.equilibrate(
        temperature_C=1600.0,
        composition_mol_by_account={
            'process.cleaned_melt': {'SiO2': 1.0},
            'process.metal_phase': {'Fe': 0.25},
            'process.overhead_gas': {'O2': 0.5},
        },
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert result.phases_present == []
    assert result.warnings == [
        "DomainGate rejected: unsupported ledger accounts present: "
        "process.metal_phase=['Fe'], process.overhead_gas=['O2']"
    ]
    assert result.status == 'out_of_domain'
    assert (
        result.diagnostics.get('backend_status_reason')
        == OutOfDomainReason.FORBIDDEN_SPECIES.value
    )


def test_alphamelts_capabilities_surface_engine_version(monkeypatch):
    backend = AlphaMELTSBackend()
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.importlib.metadata.version',
        lambda name: '0.test',
    )

    assert backend.capabilities()['engine_version'] == 'petthermotools 0.test'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_initialize_requires_petthermotools_payload(monkeypatch):
    backend = AlphaMELTSBackend()
    fake_ptt = types.SimpleNamespace(__version__='0.test')

    def fake_import(name):
        if name in {'petthermotools', 'PetThermoTools'}:
            return fake_ptt
        if name == 'meltsdynamic':
            raise ImportError('no meltsdynamic')
        raise AssertionError(name)

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.importlib.import_module',
        fake_import,
    )

    with pytest.raises(ImportError, match='PetThermoTools Python path unavailable'):
        backend.initialize({'mode': 'python_api'})


def test_alphamelts_petthermotools_loader_is_not_constructed_in_process():
    backend = AlphaMELTSBackend()
    calls = []

    def fake_loader(model_code):
        calls.append(model_code)
        return object()

    backend._preload_petthermotools_payload(
        types.SimpleNamespace(MELTSdynamic=fake_loader)
    )

    assert calls == []
    assert backend._pet_melts is fake_loader
    assert backend._pet_payload_preloaded is True


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_require_petthermotools_does_not_use_subprocess(monkeypatch):
    backend = AlphaMELTSBackend()
    monkeypatch.setattr(
        backend,
        '_find_project_binary',
        lambda _engine_root: Path('/tmp/fake-alphamelts'),
    )

    def fake_import(name):
        if name in {'petthermotools', 'PetThermoTools'}:
            return types.SimpleNamespace(__version__='0.test')
        if name == 'meltsdynamic':
            raise ImportError('no meltsdynamic')
        raise AssertionError(name)

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.importlib.import_module',
        fake_import,
    )

    with pytest.raises(ImportError, match='PetThermoTools Python path unavailable'):
        backend.initialize({'require_petthermotools': True})
    assert backend._mode is None



def test_alphamelts_provider_production_equilibrium_skips_thermoengine(monkeypatch):
    provider = AlphaMELTSProvider(backend=types.SimpleNamespace())
    request = types.SimpleNamespace(
        account_view=types.SimpleNamespace(species_formula_registry={}),
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
    )

    monkeypatch.setattr(alphamelts_provider_module, 'python_api_available', lambda _backend: False)
    monkeypatch.setattr(alphamelts_provider_module, 'subprocess_available', lambda _backend: False)

    mode, equilibrium = provider._run_backend(
        request,
        composition_mol_by_account={'process.cleaned_melt': {'SiO2': 1.0}},
    )

    assert mode == 'unavailable'
    assert equilibrium is None


def test_alphamelts_provider_liquidus_skips_thermoengine(monkeypatch):
    def fail_liquidus(*args, **kwargs):
        raise AssertionError('liquidus must not call in-process ThermoEngine')

    provider = AlphaMELTSProvider(
        backend=types.SimpleNamespace(find_liquidus_solidus=fail_liquidus)
    )
    request = types.SimpleNamespace(
        account_view=types.SimpleNamespace(species_formula_registry={}),
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
    )

    monkeypatch.setattr(
        alphamelts_provider_module,
        'python_api_available',
        lambda _backend: False,
    )
    monkeypatch.setattr(
        alphamelts_provider_module,
        'subprocess_available',
        lambda _backend: False,
    )

    mode, result = provider._run_liquidus_finder(
        request,
        composition_mol_by_account={'process.cleaned_melt': {'SiO2': 1.0}},
    )

    assert mode == 'unavailable'
    assert result.status == 'unavailable'


def test_alphamelts_provider_ec_skips_thermoengine(monkeypatch):
    def fail_transport(*args, **kwargs):
        raise AssertionError('EC must not call in-process ThermoEngine')

    provider = AlphaMELTSProvider(
        backend=types.SimpleNamespace(find_liquidus_solidus=fail_transport)
    )
    request = types.SimpleNamespace(
        account_view=types.SimpleNamespace(species_formula_registry={}),
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
    )

    monkeypatch.setattr(
        alphamelts_provider_module,
        'python_api_available',
        lambda _backend: False,
    )
    monkeypatch.setattr(
        alphamelts_provider_module,
        'subprocess_available',
        lambda _backend: False,
    )

    mode, result = provider._run_equilibrium_crystallization_path(
        request,
        composition_mol_by_account={'process.cleaned_melt': {'SiO2': 1.0}},
    )

    assert mode == 'unavailable'
    assert result.status == 'unavailable'


def test_alphamelts_domain_gate_contract_is_composition_only():
    doc = AlphaMELTSDomainGate.__doc__ or ''

    assert 'T / P bounds' not in doc
    assert 'Composition-only gate' in doc


def test_alphamelts_initialize_defaults_to_subprocess_when_binary_available(
    monkeypatch,
):
    backend = AlphaMELTSBackend()
    monkeypatch.setattr(
        backend,
        '_find_project_binary',
        lambda _engine_root: Path('/tmp/fake-alphamelts'),
    )

    assert backend.initialize({}) is True
    assert backend._mode == 'subprocess'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_alphamelts_initialize_explicit_thermoengine_when_available(monkeypatch):
    class FakeThermoEngineTransport:
        engine_version = 'thermoengine fake'

        def __init__(self, *, model_name, activity_converter,
                     equilibrate_timeout_s, health_timeout_s=None):
            self.model_name = model_name
            self.activity_converter = activity_converter
            self.equilibrate_timeout_s = equilibrate_timeout_s
            self.health_timeout_s = health_timeout_s

        def initialize(self):
            return True

    backend = ThermoEngineBackend()
    monkeypatch.setattr(
        'simulator.melt_backend.thermoengine.ThermoEngineTransport',
        FakeThermoEngineTransport,
    )

    assert backend.initialize({}) is True
    assert backend._mode == 'thermoengine'
    assert backend.get_engine_version() == 'thermoengine fake'
    assert backend._model == 'MELTSv1.0.2'
    assert backend._thermoengine_transport.model_name == 'MELTSv1.0.2'
    assert backend._thermoengine_transport.equilibrate_timeout_s == 3.0
    assert (
        backend._thermoengine_transport.health_timeout_s
        == THERMOENGINE_HEALTH_TIMEOUT_S
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    ("config", "adapter_model", "forwarded_model", "transport_model"),
    [
        ({"model": ""}, "", "MELTSv1.0.2", "MELTSv1.0.2"),
        ({}, "MELTSv1.0.2", "MELTSv1.0.2", "MELTSv1.0.2"),
    ],
)
def test_thermoengine_backend_pins_blank_model_resolution_before_transport(
    monkeypatch, config, adapter_model, forwarded_model, transport_model
):
    class FakeThermoEngineTransport:
        engine_version = "thermoengine fake"

        def __init__(
            self,
            *,
            model_name,
            activity_converter,
            equilibrate_timeout_s,
            health_timeout_s=None,
        ):
            self.forwarded_model_name = model_name
            self.model_name = str(model_name or "MELTSv1.0.2")
            self.activity_converter = activity_converter
            self.equilibrate_timeout_s = equilibrate_timeout_s
            self.health_timeout_s = health_timeout_s

        def initialize(self):
            return True

    backend = ThermoEngineBackend()
    monkeypatch.setattr(
        "simulator.melt_backend.thermoengine.ThermoEngineTransport",
        FakeThermoEngineTransport,
    )

    assert backend.initialize(config) is True
    assert backend._model == adapter_model
    assert (
        backend._thermoengine_transport.forwarded_model_name
        == forwarded_model
    )
    assert backend._thermoengine_transport.model_name == transport_model


def test_thermoengine_backend_surfaces_typed_hang_and_keeps_respawn_transport():
    class TimedOutTransport:
        def equilibrate(self, **_kwargs):
            raise EngineWorkerTimeout('ThermoEngine equilibrium', 3.0, phase='job')

    backend = ThermoEngineBackend()
    transport = TimedOutTransport()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineTimeoutError) as excinfo:
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )
    assert (
        excinfo.value.cause
        is ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT
    )
    assert excinfo.value.backend_failure_category == 'not_converged'
    assert backend._thermoengine_transport is transport
    assert backend._mode == 'thermoengine'


def test_thermoengine_backend_keeps_transport_after_nonfinite_field():
    """A row-local NaN must not latch the adapter as absent.

    Red on the unfixed except-Exception close: the first call discards
    the handle, is_available() stays False, and the healthy composition
    never reaches the transport.
    """
    calls: list[object] = []

    class LatchThenHealthyTransport:
        def equilibrate(self, **_kwargs):
            calls.append(object())
            if len(calls) == 1:
                raise ThermoEngineNonFiniteField(
                    'ThermoEngine Liquid GibbsFreeEnergy is not finite: nan'
                )
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={'SiO2': 70.0, 'Al2O3': 30.0},
                activity_coefficients={'SiO2': 0.4},
                solved_fO2_log=None,
                solved_fO2_reason='undefined_zero_ferric_liquid',
            )

        def close(self):
            raise AssertionError(
                'non-finite field must not close the transport handle'
            )

    backend = ThermoEngineBackend()
    transport = LatchThenHealthyTransport()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineNonFiniteField, match='not finite'):
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            None,
            1.0,
        )
    assert backend._thermoengine_transport is transport
    assert backend._mode == 'thermoengine'
    assert backend.is_available() is True
    assert backend.unavailable_reason() == ''

    result = backend._equilibrate_thermoengine(
        1400.0,
        {'SiO2': 70.0, 'Al2O3': 30.0},
        None,
        1.0,
    )
    assert result.status == 'ok'
    assert backend.is_available() is True
    assert backend._thermoengine_transport is transport
    assert len(calls) == 2
    assert backend.transport_close_count() == 0


def test_thermoengine_backend_keeps_transport_after_fo2_undefined():
    """Imposed-fO2 zero-ferric is row-local; must not latch the adapter.

    Red-by-revert of the FO2 keep-handle arm: the untyped except
    Exception closes the handle and the second call never runs.
    """
    calls: list[object] = []

    class LatchThenHealthyTransport:
        def equilibrate(self, **_kwargs):
            calls.append(object())
            if len(calls) == 1:
                raise ThermoEngineFO2UndefinedError(
                    'ThermoEngine liquid Fe2O3 is at the zero-ferric limiting '
                    'state; finite Kress91 fO2 echo is undefined'
                )
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={'SiO2': 70.0, 'Al2O3': 30.0},
                activity_coefficients={'SiO2': 0.4},
                solved_fO2_log=None,
                solved_fO2_reason='undefined_zero_ferric_liquid',
            )

        def close(self):
            raise AssertionError(
                'undefined fO2 must not close the transport handle'
            )

    backend = ThermoEngineBackend()
    transport = LatchThenHealthyTransport()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineFO2UndefinedError, match='zero-ferric'):
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )
    assert backend._thermoengine_transport is transport
    assert backend._mode == 'thermoengine'
    assert backend.is_available() is True
    assert backend.transport_close_count() == 0
    assert backend.unavailable_reason() == ''

    result = backend._equilibrate_thermoengine(
        1400.0,
        {'SiO2': 70.0, 'Al2O3': 30.0},
        None,
        1.0,
    )
    assert result.status == 'ok'
    assert backend.is_available() is True
    assert len(calls) == 2


def test_thermoengine_backend_keeps_transport_after_fo2_omitted():
    """Omitted solved fO2 without a typed reason is row-local.

    Red-by-revert of the FO2Omitted keep-handle arm: the untyped except
    Exception closes the handle and the healthy composition never
    reaches the transport.
    """
    calls: list[object] = []

    class LatchThenHealthyTransport:
        def equilibrate(self, **_kwargs):
            calls.append(object())
            if len(calls) == 1:
                raise ThermoEngineFO2OmittedError(
                    'ThermoEngine equilibrium omitted solved fO2 without a '
                    'typed proven-undefined reason: ThermoEngine equilibrium '
                    'status: failure, The linear search direction has '
                    '*zero* length.'
                )
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={'SiO2': 70.0, 'Al2O3': 30.0},
                activity_coefficients={'SiO2': 0.4},
                solved_fO2_log=None,
                solved_fO2_reason='undefined_zero_ferric_liquid',
            )

        def close(self):
            raise AssertionError(
                'omitted fO2 must not close the transport handle'
            )

    backend = ThermoEngineBackend()
    transport = LatchThenHealthyTransport()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineFO2OmittedError, match='omitted solved fO2'):
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            None,
            1.0,
        )
    assert backend._thermoengine_transport is transport
    assert backend._mode == 'thermoengine'
    assert backend.is_available() is True
    assert backend.transport_close_count() == 0
    assert backend.unavailable_reason() == ''

    result = backend._equilibrate_thermoengine(
        1400.0,
        {'SiO2': 70.0, 'Al2O3': 30.0},
        None,
        1.0,
    )
    assert result.status == 'ok'
    assert backend.is_available() is True
    assert len(calls) == 2


def test_alphamelts_backend_rejects_thermoengine_transport_mode():
    with pytest.raises(ValueError, match='unsupported AlphaMELTS mode'):
        AlphaMELTSBackend().initialize({'mode': 'thermoengine'})


def test_melt_backend_interface_documents_intrinsic_default_opt_in():
    base_parameters = inspect.signature(MeltBackend.equilibrate).parameters
    thermo_parameters = inspect.signature(ThermoEngineBackend.equilibrate).parameters

    assert 'subprocess_run_mode' not in base_parameters
    assert 'subprocess_run_mode' not in thermo_parameters
    assert base_parameters['fO2_log'].default == -9.0
    assert thermo_parameters['fO2_log'].default is None
    assert MeltBackend.supports_intrinsic_fO2 is False
    assert ThermoEngineBackend.supports_intrinsic_fO2 is True


def test_alphamelts_results_carry_backend_and_engine_provenance():
    backend = AlphaMELTSBackend()
    assert backend._model == 'MELTSv1.0.2'
    backend._engine_version = 'alphamelts fake-v1'

    result = backend._emit_equilibrium_result(
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        status='unavailable',
    )

    assert result.backend_name == 'alphamelts'
    assert result.engine_version == 'alphamelts fake-v1'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_thermoengine_health_failure_is_scoped_to_transport_lifecycle(
    monkeypatch,
):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(args, kwargs['timeout'])
        return subprocess.CompletedProcess(args, 0, stdout='ok\n', stderr='')

    monkeypatch.setattr(
        'engines.alphamelts.thermoengine.subprocess.run',
        fake_run,
    )
    first = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    second = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )

    first_health = first.health_check(timeout_s=1.0)

    assert first_health[0] is False
    assert first.health_check(timeout_s=1.0) == first_health
    assert len(calls) == 1
    assert first.health_check(timeout_s=1.0, failure_cache_ttl_s=0.0) == (
        True,
        'ThermoEngine smoke equilibrium completed',
    )
    assert len(calls) == 2
    first.clear_health_cache()
    assert first.health_check(timeout_s=1.0) == (
        True,
        'ThermoEngine smoke equilibrium completed',
    )
    assert len(calls) == 3
    assert second.health_check(timeout_s=1.0) == (
        True,
        'ThermoEngine smoke equilibrium completed',
    )
    assert len(calls) == 4


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_smoke_timeout_reason_is_derived_from_token_not_absence(monkeypatch):
    """DEFECT 1: a TimeoutExpired smoke wall is unfinished, not missing."""

    def fake_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs['timeout'])

    monkeypatch.setattr(
        'engines.alphamelts.thermoengine.subprocess.run',
        fake_run,
    )
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    ok, reason = transport.health_check(timeout_s=1.0)

    assert ok is False
    assert 'unavailable' not in reason.lower()
    cause = classify_thermoengine_timeout_message(reason)
    assert cause is ThermoEngineTimeoutCause.SMOKE_EQUILIBRIUM_TIMEOUT
    assert STATUS_BY_TIMEOUT_CAUSE[cause] == 'not_converged'
    assert STATUS_BY_TIMEOUT_CAUSE[cause] != 'unavailable'
    assert reason.startswith(f'{cause.value}:')
    assert thermoengine_timeout_cause_from_text(reason) is cause
    legacy = 'ThermoEngine smoke equilibrium timed out after 8.0s'
    assert classify_thermoengine_timeout_message(legacy) is cause


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_initialize_smoke_timeout_raises_typed_timeout_not_import_error(
    monkeypatch,
):
    """DEFECT 1: initialize must not wrap a timeout as transport-unavailable."""

    def fake_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs['timeout'])

    monkeypatch.setattr(ThermoEngineTransport, 'initialize', lambda self: True)
    monkeypatch.setattr(ThermoEngineTransport, 'close', lambda self: None)
    monkeypatch.setattr(
        'engines.alphamelts.thermoengine.subprocess.run',
        fake_run,
    )
    backend = ThermoEngineBackend()
    with pytest.raises(ThermoEngineTimeoutError) as excinfo:
        backend.initialize({'thermoengine_health_timeout_s': 1.0})
    assert excinfo.value.cause is ThermoEngineTimeoutCause.SMOKE_EQUILIBRIUM_TIMEOUT
    assert excinfo.value.backend_failure_category == 'not_converged'
    assert excinfo.value.backend_failure_category != 'unavailable'
    assert 'unavailable' not in str(excinfo.value).lower()
    assert backend.is_available() is False


def test_never_installed_thermoengine_still_reports_unavailable(monkeypatch):
    """P0: genuine absence must still mint the absence token."""

    def fail_init(self):
        raise ModuleNotFoundError("No module named 'thermoengine'")

    monkeypatch.setattr(ThermoEngineTransport, 'initialize', fail_init)
    backend = ThermoEngineBackend()
    with pytest.raises(ImportError, match='transport unavailable') as excinfo:
        backend.initialize({})
    assert isinstance(excinfo.value.__cause__, ModuleNotFoundError)
    assert thermoengine_timeout_cause_from_exception(excinfo.value) is None
    assert backend.is_available() is False


def test_timeout_cause_closed_set_forbids_absence_and_unclassified_raises():
    assert set(STATUS_BY_TIMEOUT_CAUSE) == set(ThermoEngineTimeoutCause)
    assert 'unavailable' not in set(STATUS_BY_TIMEOUT_CAUSE.values())
    assert set(STATUS_BY_TIMEOUT_CAUSE.values()) <= {'not_converged'}
    with pytest.raises(RuntimeError, match='unclassified'):
        classify_thermoengine_timeout_message(
            'some new hang nobody classified'
        )
    with pytest.raises(RuntimeError, match='unclassified'):
        ThermoEngineTimeoutError('not_a_real_cause', timeout_s=1.0)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_health_timeout_default_is_contention_robust_and_overridable(
    monkeypatch,
):
    """DEFECT 2: smoke wall is 30s, overridable, and never unbounded."""

    assert THERMOENGINE_HEALTH_TIMEOUT_S == 30.0
    assert math.isfinite(THERMOENGINE_HEALTH_TIMEOUT_S)
    assert THERMOENGINE_HEALTH_TIMEOUT_S > 8.0
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    assert transport.health_timeout_s == THERMOENGINE_HEALTH_TIMEOUT_S
    seen: list[float] = []

    def fake_run(args, **kwargs):
        seen.append(float(kwargs['timeout']))
        raise subprocess.TimeoutExpired(args, kwargs['timeout'])

    monkeypatch.setattr(
        'engines.alphamelts.thermoengine.subprocess.run',
        fake_run,
    )
    transport.health_check()
    assert seen == [THERMOENGINE_HEALTH_TIMEOUT_S]
    overridden = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
        health_timeout_s=12.5,
    )
    overridden.health_check()
    assert seen[-1] == 12.5
    with pytest.raises(ValueError, match='finite bound'):
        ThermoEngineTransport(
            model_name='MELTSv1.0.2',
            activity_converter=activity_from_chem_potential,
            health_timeout_s=float('inf'),
        )
    with pytest.raises(ValueError, match='finite bound'):
        transport.health_check(timeout_s=float('inf'))


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_backend_health_timeout_config_reaches_transport(monkeypatch):
    class FakeThermoEngineTransport:
        engine_version = 'thermoengine fake'

        def __init__(self, *, model_name, activity_converter,
                     equilibrate_timeout_s, health_timeout_s=None):
            self.equilibrate_timeout_s = equilibrate_timeout_s
            self.health_timeout_s = health_timeout_s

        def initialize(self):
            return True

        def health_check(self, timeout_s=None):
            return True, 'ThermoEngine smoke equilibrium completed'

        def close(self):
            return None

    monkeypatch.setattr(
        'simulator.melt_backend.thermoengine.ThermoEngineTransport',
        FakeThermoEngineTransport,
    )
    backend = ThermoEngineBackend()
    assert backend.initialize({
        'thermoengine_health_timeout_s': 41.0,
        'thermoengine_equilibrate_timeout_s': 7.0,
    }) is True
    assert backend._thermoengine_transport.health_timeout_s == 41.0
    assert backend._thermoengine_transport.equilibrate_timeout_s == 7.0


def test_thermoengine_backend_forwards_per_call_timeout():
    backend = ThermoEngineBackend()
    backend._composition_kg_to_wt_pct = lambda _composition: {'SiO2': 100.0}
    backend._domain_gate = lambda *_args, **_kwargs: None
    backend._apply_engine_commissioning = lambda *_args, **_kwargs: {}
    backend._normalize_composition_to_melts_basis = lambda composition: composition
    backend._last_normalization_warnings = []
    backend._equilibrate_prepared = lambda **kwargs: kwargs

    result = backend.equilibrate(
        1400.0,
        composition_kg={'SiO2': 1.0},
        call_timeout_s=17.0,
    )

    assert result['call_timeout_s'] == 17.0


def test_thermoengine_transport_rejects_unknown_model_name():
    with pytest.raises(ValueError, match='unknown ThermoEngine MELTS model'):
        ThermoEngineTransport(
            model_name='MELTSv1.O.2',
            activity_converter=activity_from_chem_potential,
        )


def test_thermoengine_transport_requires_explicit_nonblank_model_name():
    with pytest.raises(TypeError, match='model_name'):
        ThermoEngineTransport(
            activity_converter=activity_from_chem_potential,
        )

    with pytest.raises(ValueError, match='unknown ThermoEngine MELTS model'):
        ThermoEngineTransport(
            model_name='',
            activity_converter=activity_from_chem_potential,
        )


def test_thermoengine_transport_rejects_unpickleable_worker_converter():
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda _mu, _mu0, _temperature_K: 1.0,
    )

    with pytest.raises(TypeError, match='activity_converter must be pickleable'):
        transport.initialize()


def test_thermoengine_debug_log_appends_pre_solve_input(tmp_path):
    log_path = tmp_path / 'thermoengine-diagnostics.log'

    with log_path.open('a', encoding='utf-8') as errlog:
        thermoengine_module._append_solve_input_line(
            errlog,
            worker_id=4123,
            temperature_C=1400.0,
            pressure_bar=1.5,
            comp_wt={'SiO2': 50.0, 'FeO': 10.0},
            fO2_log=-9.0,
        )

    line = log_path.read_text(encoding='utf-8').strip()
    fields = dict(part.split('=', 1) for part in line.split(' | '))
    assert fields['worker_id'] == '4123'
    assert len(fields['comp_sha256']) == 16
    assert fields['T_C'] == '1400'
    assert fields['P_bar'] == '1.5'
    assert fields['fO2_log'] == '-9'
    assert fields['timestamp'].endswith('Z')


def test_thermoengine_worker_registers_faulthandler_to_debug_log(
    monkeypatch,
    tmp_path,
):
    registrations = []
    monkeypatch.setattr(
        thermoengine_module.faulthandler,
        'register',
        lambda signum, **kwargs: registrations.append((signum, kwargs)),
    )
    log_path = tmp_path / 'nested' / 'diagnostics.log'

    errlog = thermoengine_module._register_worker_fault_handler(log_path, 12)
    try:
        assert registrations == [(12, {
            'file': errlog,
            'all_threads': True,
        })]
        assert log_path.exists()
    finally:
        errlog.close()


def test_thermoengine_timeout_dumps_then_kills_worker(monkeypatch):
    events = []

    class FakeProcess:
        pid = 4123
        alive = True

        def is_alive(self):
            return self.alive

        def kill(self):
            events.append('kill')
            self.alive = False

        def join(self, timeout):
            events.append(('join', timeout))

    class FakeConnection:
        def send(self, value):
            events.append(('send', value))

        def poll(self, timeout):
            events.append(('poll', timeout))
            return False

        def close(self):
            events.append('close')

    monkeypatch.setattr(
        engine_worker_module.os,
        'kill',
        lambda pid, signum: events.append(('diagnostic_signal', pid, signum)),
    )
    patch_module_time(
        monkeypatch,
        engine_worker_module,
        sleep=lambda seconds: events.append(('grace', seconds)),
    )
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
        equilibrate_timeout_s=2.0,
        watchdog_grace_s=0.125,
        diagnostic_signal=12,
    )
    transport._worker_process = FakeProcess()
    transport._worker_connection = FakeConnection()

    with pytest.raises(TimeoutError, match='hard timeout of 2s'):
        transport.equilibrate(
            temperature_C=1400.0,
            pressure_bar=1.0,
            comp_wt={'SiO2': 50.0},
            fO2_log=-9.0,
        )

    order = [event if isinstance(event, str) else event[0] for event in events]
    assert order[-5:] == ['diagnostic_signal', 'grace', 'kill', 'join', 'close']
    assert transport._worker_process is None
    assert transport._worker_connection is None


def test_thermoengine_transport_close_is_idempotent(monkeypatch):
    events = []

    class FakeProcess:
        alive = True
        pid = 424242

        def is_alive(self):
            return self.alive

        def join(self, timeout):
            events.append(('join', timeout))
            self.alive = False

        def terminate(self):
            events.append(('terminate',))

        def kill(self):
            events.append(('kill',))

    class FakeConnection:
        def send(self, value):
            events.append(('send', value))

        def close(self):
            events.append(('close',))

    monkeypatch.setattr(
        engine_worker_module.os,
        'killpg',
        lambda pid, signum: events.append(('killpg', pid, signum)),
    )

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker_process = FakeProcess()
    transport._worker_connection = FakeConnection()

    transport.close()
    transport.close()

    assert events == [
        ('send', None),
        ('close',),
        ('join', 1.0),
        ('killpg', 424242, signal.SIGKILL),
    ]
    assert transport._worker_process is None
    assert transport._worker_connection is None


def test_thermoengine_backend_close_clears_availability():
    class FakeTransport:
        def __init__(self):
            self.close_calls = 0

        def close(self):
            self.close_calls += 1

    backend = ThermoEngineBackend()
    transport = FakeTransport()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    backend.close()
    backend.close()

    assert transport.close_calls == 1
    assert backend._thermoengine_transport is None
    assert backend._mode is None
    assert backend.is_available() is False


@pytest.mark.parametrize(
    'failure',
    [
        RuntimeError('child solver failure'),
        ImportError('child import failure'),
    ],
)
def test_thermoengine_backend_equilibrium_failure_closes_worker(failure):
    class FailingTransport:
        def __init__(self):
            self.close_calls = 0

        def equilibrate(self, **_kwargs):
            raise failure

        def close(self):
            self.close_calls += 1

    backend = ThermoEngineBackend()
    transport = FailingTransport()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(type(failure)):
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )

    assert transport.close_calls == 1
    assert backend._thermoengine_transport is None
    assert backend._mode is None
    assert backend.is_available() is False


def test_thermoengine_backend_failure_preserves_primary_close_error():
    class FailingTransport:
        def equilibrate(self, **_kwargs):
            raise RuntimeError('child solver failure')

        def close(self):
            raise RuntimeError('pipe close failure')

    backend = ThermoEngineBackend()
    backend._thermoengine_transport = FailingTransport()
    backend._mode = 'thermoengine'

    with pytest.raises(
        RuntimeError,
        match='ThermoEngine equilibrium failed: child solver failure',
    ) as excinfo:
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )

    assert excinfo.value.__cause__ is not None
    assert excinfo.value.__cause__.__notes__ == [
        'ThermoEngine cleanup also failed: pipe close failure'
    ]
    assert backend._thermoengine_transport is None
    assert backend._mode is None
    assert backend.is_available() is False


def test_thermoengine_intrinsic_out_of_domain_returns_clean_result():
    backend = ThermoEngineBackend()

    result = backend.equilibrate(
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=None,
        composition_mol_by_account={
            'process.cleaned_melt': {'SiO2': 1.0},
            'process.metal': {'Fe': 1.0},
        },
    )

    assert result.status == 'out_of_domain'
    assert result.fO2_log is None


def test_thermoengine_transport_broken_pipe_closes_worker(monkeypatch):
    events = []

    class FakeProcess:
        alive = True
        pid = 424242

        def is_alive(self):
            return self.alive

        def join(self, timeout):
            events.append(('join', timeout))
            self.alive = False

        def terminate(self):
            events.append(('terminate',))

        def kill(self):
            events.append(('kill',))

    class BrokenConnection:
        def send(self, _value):
            raise BrokenPipeError('worker pipe closed')

        def close(self):
            events.append(('close',))

    monkeypatch.setattr(
        engine_worker_module.os,
        'killpg',
        lambda pid, signum: events.append(('killpg', pid, signum)),
    )

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker_process = FakeProcess()
    transport._worker_connection = BrokenConnection()

    with pytest.raises(RuntimeError, match='worker exited without a result'):
        transport.equilibrate(
            temperature_C=1200.0,
            pressure_bar=1.0,
            comp_wt={'SiO2': 50.0},
        )

    assert events == [
        ('killpg', 424242, signal.SIGKILL),
        ('join', 0.1),
        ('join', 1.0),
        ('close',),
    ]
    assert transport._worker_process is None
    assert transport._worker_connection is None


def test_thermoengine_transport_pipe_close_failure_still_joins_worker(monkeypatch):
    events = []

    class FakeProcess:
        alive = True
        pid = 424242

        def is_alive(self):
            return self.alive

        def join(self, timeout):
            events.append(('join', timeout))
            self.alive = False

        def terminate(self):
            events.append(('terminate',))

        def kill(self):
            events.append(('kill',))

    class FailingCloseConnection:
        def send(self, value):
            events.append(('send', value))

        def close(self):
            events.append(('close',))
            raise RuntimeError('pipe close failure')

    monkeypatch.setattr(
        engine_worker_module.os,
        'killpg',
        lambda pid, signum: events.append(('killpg', pid, signum)),
    )

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker_process = FakeProcess()
    transport._worker_connection = FailingCloseConnection()

    with pytest.raises(RuntimeError, match='pipe close failure'):
        transport.close()

    assert events == [
        ('send', None),
        ('close',),
        ('join', 1.0),
        ('killpg', 424242, signal.SIGKILL),
    ]
    assert transport._worker_process is None
    assert transport._worker_connection is None


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    ('solved_fO2_log', 'expected_ok', 'echo_tolerance'),
    [
        (-9.0, True, 1.0e-3),
        (-8.0, False, 1.0e-3),
        (-9.002, True, 2.5e-3),
    ],
)
def test_thermoengine_health_smoke_requires_solved_absolute_fo2(
    monkeypatch, solved_fO2_log, expected_ok, echo_tolerance,
):
    class FakeTransport:
        def __init__(self, **_kwargs):
            pass

        def _initialize_in_process(self):
            pass

        def _equilibrate_in_process(self, **_kwargs):
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 1.0},
                solved_fO2_log=solved_fO2_log,
            )

    executed_scripts = []

    def fake_run(args, **kwargs):
        executed_scripts.append(args[-1])
        stdout = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                exec(args[-1], {})
        except Exception as exc:  # noqa: BLE001 - emulate child process boundary
            return subprocess.CompletedProcess(
                args,
                1,
                stdout=stdout.getvalue(),
                stderr=f'{type(exc).__name__}: {exc}\n',
            )
        return subprocess.CompletedProcess(
            args, 0, stdout=stdout.getvalue(), stderr='',
        )

    monkeypatch.setattr(
        thermoengine_module, 'ThermoEngineTransport', FakeTransport,
    )
    monkeypatch.setattr(
        thermoengine_module, '_FO2_ECHO_TOLERANCE', echo_tolerance,
    )
    monkeypatch.setattr(
        'engines.alphamelts.thermoengine.subprocess.run',
        fake_run,
    )
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )

    ok, reason = transport.health_check(timeout_s=1.0)

    assert ok is expected_ok
    guard = next(
        line.strip()
        for line in executed_scripts[0].splitlines()
        if 'payload.solved_fO2_log' in line and '>=' in line
    )
    assert guard.endswith(f'>= {echo_tolerance!r}')
    if expected_ok:
        assert reason == 'ThermoEngine smoke equilibrium completed'
    else:
        assert 'did not solve at requested absolute fO2' in reason
        assert 'requested=-9' in reason
        assert f'solved={solved_fO2_log!r}' in reason


def test_alphamelts_configured_subprocess_skips_thermoengine(monkeypatch):
    backend = AlphaMELTSBackend()
    monkeypatch.setattr(
        backend,
        '_find_project_binary',
        lambda _engine_root: Path('/tmp/fake-alphamelts'),
    )

    assert backend.initialize({'mode': 'subprocess'}) is True
    assert backend._mode == 'subprocess'


def test_alphamelts_config_top_level_subprocess_overrides_nested_thermoengine():
    backend = AlphaMELTSBackend()

    config = backend._alphamelts_config({
        'mode': 'subprocess',
        'python_bridge': 'subprocess',
        'alphamelts': {
            'mode': 'thermoengine',
            'python_bridge': 'pymagemin',
        },
    })

    assert config['mode'] == 'subprocess'
    assert config['python_bridge'] == 'subprocess'


def test_normalize_composition_to_melts_basis_drops_and_renormalizes():
    backend = AlphaMELTSBackend()

    comp = backend._normalize_composition_to_melts_basis({
        'SiO2': 45.0,
        'Al2O3': 15.0,
        'FeO': 10.0,
        'MgO': 10.0,
        'CaO': 10.0,
        'Na2O': 5.0,
        'H2O': 5.0,
    })

    assert pytest.approx(sum(comp.values())) == 100.0
    assert comp['SiO2'] == pytest.approx(47.3684210526)
    assert backend._last_normalization_warnings == [
        'Dropped non-MELTS component H2O'
    ]


def test_normalize_measured_split_reads_both_iron_oxides_through_owner():
    from simulator.feedstock_composition import resolve_feedstock_composition

    feedstock = resolve_feedstock_composition({
        "composition_wt_pct": {
            "SiO2": 50.0,
            "Al2O3": 20.0,
            "FeO": 10.0,
            "Fe2O3": 5.0,
            "MgO": 15.0,
        },
        "composition_basis": {
            "FeO": {"method": "wet chemistry", "source": "synthetic assay"},
            "Fe2O3": {"method": "Mössbauer", "source": "synthetic assay"},
        },
    })
    backend = AlphaMELTSBackend()

    normalized = backend._normalize_composition_to_melts_basis(
        dict(feedstock.canonical_wt_pct)
    )

    assert normalized["FeO"] == pytest.approx(10.0)
    assert normalized["Fe2O3"] == pytest.approx(5.0)


def test_normalize_literal_feot_under_qfm_counts_total_iron_once():
    """A literal FeOt key under QFM is total iron once, then scaled to 100%.

    SiO2 80 and FeOt 10 have no other iron spelling. The single iron mass is
    10, the oxide sum is 90, and the MELTS basis is 100 * those masses / 90.
    Counting FeOt again would leave FeO at 20 and SiO2 at 80.
    """

    backend = AlphaMELTSBackend()
    backend._redox_buffer = "QFM"

    comp = backend._normalize_composition_to_melts_basis({
        "SiO2": 80.0,
        "FeOt": 10.0,
    })

    assert comp["FeO"] == pytest.approx(100.0 * 10.0 / 90.0)
    assert comp["SiO2"] == pytest.approx(100.0 * 80.0 / 90.0)
    assert comp["Fe2O3"] == pytest.approx(0.0)
    assert sum(comp.values()) == pytest.approx(100.0)
    assert any(
        "FeO_total treated as FeOt with QFM" in warning
        for warning in backend._last_normalization_warnings
    )


def test_normalize_literal_feot_without_policy_still_refuses():
    backend = AlphaMELTSBackend()

    with pytest.raises(ValueError, match="FeO_total requires explicit redox policy"):
        backend._normalize_composition_to_melts_basis({
            "SiO2": 80.0,
            "FeOt": 10.0,
        })


def test_normalize_composition_refuses_feo_total_without_policy():
    backend = AlphaMELTSBackend()

    with pytest.raises(ValueError, match='FeO_total requires explicit redox policy'):
        backend._normalize_composition_to_melts_basis({
            'SiO2': 50.0,
            'FeO_total': 10.0,
        })


def test_normalize_composition_splits_feo_total_with_explicit_ratio():
    backend = AlphaMELTSBackend()
    backend._fe3fet_ratio = 0.2

    comp = backend._normalize_composition_to_melts_basis({
        'SiO2': 50.0,
        'Al2O3': 20.0,
        'FeO_total': 10.0,
        'MgO': 20.0,
    })

    assert pytest.approx(sum(comp.values())) == 100.0
    assert comp['FeO'] > comp['Fe2O3'] > 0.0


@pytest.mark.parametrize("alias", ("FeO_T", "FeOT", "FeOt", "FeO*"))
def test_normalize_total_iron_aliases_split_with_explicit_ratio(alias):
    backend = AlphaMELTSBackend()
    backend._fe3fet_ratio = 0.2

    normalized = backend._normalize_composition_to_melts_basis({
        "SiO2": 50.0,
        alias: 10.0,
    })
    canonical = backend._normalize_composition_to_melts_basis({
        "SiO2": 50.0,
        "FeO_total": 10.0,
    })

    assert normalized == pytest.approx(canonical)
    assert normalized["Fe2O3"] > 0.0
    assert backend._last_normalization_warnings == []


def test_total_iron_alias_consumers_share_feedstock_owner_tuple():
    from simulator import feedstock_composition, fe_redox
    from simulator.battery import input_provenance
    from simulator.melt_backend import alphamelts

    owner = feedstock_composition._TOTAL_IRON_AS_FEO_KEYS
    assert input_provenance._TOTAL_IRON_AS_FEO_KEYS is owner
    assert fe_redox._TOTAL_IRON_AS_FEO_KEYS is owner
    assert alphamelts._TOTAL_IRON_AS_FEO_KEYS is owner
    assert all(
        alphamelts.MELTS_OXIDE_ALIASES[alias.lower()] == "FeO_total"
        for alias in owner
    )



def test_alphamelts_domain_gate_rejects_negative_wt_percent():
    valid, warnings = AlphaMELTSDomainGate.validate({
        'SiO2': 50.0,
        'MgO': 50.0,
        'NaCl': -10.0,
    })

    assert valid is False
    assert any('negative wt%' in warning for warning in warnings)


def test_alphamelts_domain_gate_counts_feo_total_in_major_sum():
    valid, warnings = AlphaMELTSDomainGate.validate({
        'SiO2': 50.0,
        'Al2O3': 20.0,
        'FeO_total': 10.0,
        'MgO': 20.0,
    })

    assert valid is True
    assert warnings == []


def test_alphamelts_domain_gate_rejects_unrecognized_oxide_like_species():
    backend = AlphaMELTSBackend()

    result = backend._domain_gate(
        {'SiO2': 50.0, 'MgO': 49.0, 'XeO': 1.0},
        temperature_C=1500.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
    )

    assert result is not None
    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == (
        OutOfDomainReason.FORBIDDEN_SPECIES.value
    )
    assert 'unrecognised species outside MELTS basis: XeO' in result.warnings[0]


def test_alphamelts_domain_gate_rejects_exact_major_oxide_boundary():
    backend = AlphaMELTSBackend()

    result = backend._domain_gate(
        {'SiO2': 50.0, 'MgO': 45.0},
        temperature_C=1500.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
    )

    assert result is not None
    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == (
        OutOfDomainReason.MAJOR_SUM.value
    )
    assert result.diagnostics['backend_failure_reason_code'] == (
        OutOfDomainReason.MAJOR_SUM.value
    )
    assert result.diagnostics['backend_failure_category'] == 'out_of_domain'
    assert result.warnings == [
        'DomainGate rejected: major oxide sum 95.000 wt% <= 95'
    ]


def test_domain_gate_rejects_non_silicate_or_non_oxide_inputs():
    backend = AlphaMELTSBackend()

    result = backend.equilibrate(
        temperature_C=1600.0,
        composition_kg={'SiO2': 90.0, 'Fe': 10.0},
        fO2_log=-9.0,
        pressure_bar=1e-6,
    )

    assert result.phases_present == []
    assert result.warnings == [
        'DomainGate rejected: '
        'major oxide sum 90.000 wt% <= 95; non-oxide species present: Fe'
    ]
    assert result.status == 'out_of_domain'


def test_petthermotools_result_parser_uses_verified_schema():
    backend = AlphaMELTSBackend()
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': {'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
        'liquid1_prop': {'mass': 80.0, 'Na_activity': 2.0},
        'olivine1': {'SiO2': 40.0, 'MgO': 50.0},
        'olivine1_prop': {'mass': 20.0},
    }, {})

    result = backend._parse_petthermotools_result(
        results,
        temperature_C=1200.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt={'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
        total_input_kg=10.0,
    )

    assert result.phases_present == ['liquid1', 'olivine1']
    assert result.phase_masses_kg == {
        'liquid1': pytest.approx(8.0),
        'olivine1': pytest.approx(2.0),
    }
    assert result.liquid_fraction == pytest.approx(0.8)
    assert result.liquid_composition_wt_pct['SiO2'] == pytest.approx(50.0)
    assert result.activity_coefficients == {'Na': pytest.approx(2.0)}
    assert result.diagnostics['diagnostic_oxide_activities'] == {}
    assert result.warnings == []
    assert result.ledger_transition is None


def test_petthermotools_result_parser_rejects_out_of_range_liquid_mass_fraction():
    backend = AlphaMELTSBackend()
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': {'SiO2': 50.0},
        'liquid1_prop': {'mass': 120.0},
    }, {})

    with pytest.raises(LiquidFractionInvalidError, match='mismatch'):
        backend._parse_petthermotools_result(
            results,
            temperature_C=1200.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
            comp_wt={'SiO2': 50.0},
            total_input_kg=10.0,
        )


@pytest.mark.parametrize(
    ('mu', 'mu0', 'temperature_K', 'expected'),
    [
        (-1000.0, -1000.0, 1800.0, 1.0),
        (-900.0, -1000.0, 1800.0, math.exp(100.0 / (8.31446261815324 * 1800.0))),
        (-1100.0, -1000.0, 1800.0, math.exp(-100.0 / (8.31446261815324 * 1800.0))),
    ],
)
def test_activity_from_chem_potential_matches_vaporock_convention(
    mu,
    mu0,
    temperature_K,
    expected,
):
    assert activity_from_chem_potential(mu, mu0, temperature_K) == pytest.approx(
        expected
    )


def test_activity_from_chem_potential_is_monotone_in_mu():
    low = activity_from_chem_potential(-1100.0, -1000.0, 1800.0)
    equal = activity_from_chem_potential(-1000.0, -1000.0, 1800.0)
    high = activity_from_chem_potential(-900.0, -1000.0, 1800.0)
    assert low < equal < high


def test_petthermotools_result_parser_converts_mu_to_activity():
    backend = AlphaMELTSBackend()
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': {'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
        'liquid1_prop': {'mass': 80.0},
        'olivine1': {'SiO2': 40.0, 'MgO': 50.0},
        'olivine1_prop': {'mass': 20.0},
        'chemical_potentials': {'Na': -900.0, 'K': -1050.0},
        'pure_chemical_potentials': {'Na': -1000.0, 'K': -1000.0},
    }, {})

    result = backend._parse_petthermotools_result(
        results,
        temperature_C=1526.85,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt={'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
    )

    assert result.activity_coefficients == pytest.approx({
        'Na': activity_from_chem_potential(-900.0, -1000.0, 1800.0),
        'K': activity_from_chem_potential(-1050.0, -1000.0, 1800.0),
    })
    assert result.diagnostics['diagnostic_oxide_activities'] == {}


def test_petthermotools_result_parser_prefers_reported_oxide_activities():
    backend = AlphaMELTSBackend()
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': {'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
        'liquid1_prop': {'mass': 100.0},
        'Activities': {
            'liquid1': {'SiO2_Liq': 0.42, 'Na': 0.08, 'K': 0.03},
        },
        'chemical_potentials': {'Na': -900.0},
        'pure_chemical_potentials': {'Na': -1000.0},
    }, {})

    result = backend._parse_petthermotools_result(
        results,
        temperature_C=1526.85,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt={'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
    )

    assert result.activity_coefficients == pytest.approx({
        'SiO2': 0.42,
        'Na': 0.08,
        'K': 0.03,
    })
    assert result.diagnostics['diagnostic_reported_activities'] == pytest.approx({
        'SiO2_Liq': 0.42,
        'Na': 0.08,
        'K': 0.03,
    })
    assert result.diagnostics['diagnostic_oxide_activities'] == pytest.approx({
        'SiO2': 0.42,
    })


def test_sr03_invalid_oxide_activity_notice_preserves_projected_values():
    """Kill mutation: silently_drop_invalid_oxide_activity_notice."""
    backend = AlphaMELTSBackend()
    activities = {
        'SiO2': 0.42,
        'Al2O3': float('nan'),
        'FeO': 0.0,
        'MgO': float('inf'),
    }

    result = backend._emit_equilibrium_result(
        temperature_C=1200.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        activity_coefficients=activities,
    )

    assert result.activity_coefficients['SiO2'].hex() == (0.42).hex()
    assert result.diagnostics['diagnostic_oxide_activities'] == {'SiO2': 0.42}
    assert result.warnings == [
        "AlphaMELTS provider omitted nonfinite diagnostic_oxide_activities field "
        "'Al2O3' for phase liquid: nan",
        "AlphaMELTS provider omitted nonpositive diagnostic_oxide_activities field "
        "'FeO' for phase liquid: 0.0",
        "AlphaMELTS provider omitted nonfinite diagnostic_oxide_activities field "
        "'MgO' for phase liquid: inf",
    ]


def test_petthermotools_activity_coefficients_are_multiplied_by_mole_fraction():
    backend = AlphaMELTSBackend()
    na2o_mass = resolve_species_formula('Na2O').molar_mass_kg_per_mol()
    sio2_mass = resolve_species_formula('SiO2').molar_mass_kg_per_mol()
    liquid_composition = {
        'Na2O': 0.02 * na2o_mass,
        'SiO2': 0.98 * sio2_mass,
    }
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': liquid_composition,
        'liquid1_prop': {'mass': 100.0},
        'activity_coefficients': {'Na2O': 0.5},
    }, {})

    result = backend._parse_petthermotools_result(
        results,
        temperature_C=1500.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt=liquid_composition,
        total_input_kg=1.0,
    )

    assert result.activity_coefficients['Na2O'] == pytest.approx(0.01)
    assert (
        result.diagnostics['diagnostic_activity_source']
        == 'activity_coefficients_times_oxide_mole_fraction'
    )


def test_petthermotools_activity_alias_conflict_keeps_first_for_antoine_and_cache():
    from simulator.battery.enums import NoticeKind
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EquilibrateCell,
        Po2Request,
        engine_flags_from_result,
        extract_reported_quantities,
    )

    backend = AlphaMELTSBackend()
    liquid_composition = {'SiO2': 100.0}
    result = backend._parse_petthermotools_result(
        ({
            'Conditions': {'mass': 100.0},
            'liquid1': liquid_composition,
            'liquid1_prop': {'mass': 100.0},
            'activity_coefficients': {
                'SiO2': 0.4,
                'SiO2_Liq': 0.6,
            },
        }, {}),
        temperature_C=1600.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt=liquid_composition,
        total_input_kg=1.0,
    )

    assert result.activity_coefficients == {'SiO2': pytest.approx(0.4)}
    warning = next(
        warning for warning in result.warnings
        if warning.startswith('SR14:alphamelts_activity_alias_conflict ')
    )
    notices, _authority, _band = engine_flags_from_result(result)
    assert len(notices) == 2
    assert all(
        notice['kind'] == NoticeKind.ENGINE_MODEL_CAVEAT.value
        and notice['authority'] is None
        for notice in notices
    )
    assert warning in {notice['reason'] for notice in notices}
    assert any(
        "field=reported_activity_coefficients" in notice['reason']
        for notice in notices
    )
    assert "kept_label='SiO2'" in warning
    assert 'kept_activity=0.4' in warning
    assert "conflicting_label='SiO2_Liq'" in warning
    assert 'conflicting_activity=0.6' in warning

    pressures = backend._activities_times_antoine(
        1600.0,
        result.activity_coefficients,
        liquid_composition,
        pO2_bar=1e-9,
    )
    first_alias_pressures = backend._activities_times_antoine(
        1600.0,
        {'SiO2': 0.4},
        liquid_composition,
        pO2_bar=1e-9,
    )
    assert pressures['Si'] == pytest.approx(first_alias_pressures['Si'])

    activities, vapor_pressures, _invalid = extract_reported_quantities(result)
    cell = EquilibrateCell(
        pot_id='activity-alias-conflict',
        engine='alphamelts',
        temperature_K=1873.15,
        po2=Po2Request(mode='engine_default', po2_bar=None),
        status='ok',
        refusal_reason=None,
        engine_status='ok',
        engine_reason=None,
        melt_activities=activities,
        gas_partial_pressures_Pa=vapor_pressures,
        liquid_fraction=result.liquid_fraction,
        wall_s=0.0,
        cpu_s=0.0,
        hostname='test',
        notices=notices,
    )
    restored = EquilibrateCell.from_engine_cache_value(
        cell.to_engine_cache_value()
    )
    assert restored.melt_activities == {'SiO2': pytest.approx(0.4)}
    assert restored.notices == notices


def test_suffix_first_oxide_alias_order_matches_score_and_antoine_consumers():
    from engines.alphamelts.domain import melts_endmember_to_parent_oxide_activity
    from simulator.battery.score import match_reported_species
    from simulator.diagnostic_helpers.alphamelts_volatility import (
        _canonical_activity_mapping,
    )

    backend = AlphaMELTSBackend()
    aliases = {'SiO2_Liq': 0.6, 'SiO2': 0.4}
    composition = {'SiO2': 100.0}
    result = backend._parse_petthermotools_result(
        ({
            'Conditions': {'mass': 100.0},
            'liquid1': composition,
            'liquid1_prop': {'mass': 100.0},
            'activity_coefficients': aliases,
        }, {}),
        temperature_C=1600.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt=composition,
        total_input_kg=1.0,
    )

    assert result.activity_coefficients == {'SiO2': pytest.approx(0.6)}
    assert result.diagnostics['diagnostic_reported_activities'] == aliases
    assert _canonical_activity_mapping(result.activity_coefficients) == {
        'SiO2': pytest.approx(0.6)
    }
    assert match_reported_species(
        'SiO2', result.activity_coefficients, oxide_activity=True
    ) == ('SiO2', pytest.approx(0.6))
    scored_activity, reason = melts_endmember_to_parent_oxide_activity(
        result.activity_coefficients,
        'SiO2',
    )
    assert scored_activity == pytest.approx(0.6)
    assert reason == ''

    pressures = backend._activities_times_antoine(
        1600.0,
        result.activity_coefficients,
        composition,
        pO2_bar=1e-9,
    )
    first_alias_pressures = backend._activities_times_antoine(
        1600.0,
        {'SiO2': 0.6},
        composition,
        pO2_bar=1e-9,
    )
    later_alias_pressures = backend._activities_times_antoine(
        1600.0,
        {'SiO2': 0.4},
        composition,
        pO2_bar=1e-9,
    )
    assert pressures['Si'] == pytest.approx(first_alias_pressures['Si'])
    assert pressures['Si'] != pytest.approx(later_alias_pressures['Si'])


def test_subprocess_stdout_parser_canonicalizes_activity_and_keeps_raw_provenance():
    backend = AlphaMELTSBackend()
    output = """
<> Stable phase assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1500.000000 (C)
liquid: SiO2 Al2O3 FeO Na2O
100.0 g 50.0 15.0 10.0 5.0
Melt fraction = 1.0
Liquid activities:
SiO2_Liq Na K Fe
0.42 0.08 0.03 0.25
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1500.0,
        total_input_kg=100.0,
    )

    assert result.activity_coefficients == pytest.approx({
        'SiO2': 0.42,
        'Na': 0.08,
        'K': 0.03,
        'Fe': 0.25,
    })
    assert result.diagnostics['diagnostic_reported_activities'] == pytest.approx({
        'SiO2_Liq': 0.42,
        'Na': 0.08,
        'K': 0.03,
        'Fe': 0.25,
    })
    assert result.diagnostics['diagnostic_oxide_activities'] == pytest.approx({
        'SiO2': 0.42,
    })


def test_subprocess_activity_parser_does_not_tokenize_next_stable_assemblage_banner():
    from simulator.diagnostic_helpers.binary_pot_battery import (
        extract_reported_quantities,
    )
    from simulator.melt_backend.base import EquilibriumResult

    backend = AlphaMELTSBackend()
    output = """
Activity of H2O = 0  Melt fraction = 0.921889
<> Stable liquid solid assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1200.000000 (C)
liquid:    SiO2 TiO2 Al2O3 Fe2O3 Cr2O3 FeO
90.3451 g 46.49 2.21 16.60 0.00 0.00 11.71
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1200.0,
        total_input_kg=0.1,
        system_output=_system_main_fixture(
            temperature_C=1200.0,
            system_mass_g=90.3451,
        ),
    )

    assert result.activity_coefficients == {}
    replayed = EquilibriumResult.from_hot(
        result.to_engine_cache_value(engine_id='alphamelts'),
        engine_id='alphamelts',
    )
    assert replayed.activity_coefficients == {}
    assert extract_reported_quantities(result)[0] == {}


def test_subprocess_activity_parser_accepts_unqualified_table_heading():
    backend = AlphaMELTSBackend()

    assert backend._extract_subprocess_activity_mapping(
        "Activities:\nNa K\n0.08 0.03\n"
    ) == pytest.approx({'Na': 0.08, 'K': 0.03})


def test_subprocess_water_activity_skips_zero_alias_before_positive_alias():
    from engines.alphamelts.domain import melts_endmember_to_parent_oxide_activity

    backend = AlphaMELTSBackend()
    output = """
<> Stable phase assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1500.000000 (C)
liquid: SiO2 Al2O3 FeO MgO CaO H2O
100.0 g 50.0 15.0 10.0 10.0 15.0 0.0
Melt fraction = 1.0
Liquid activities:
H2O_Liq H2O
0.0 0.4
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1500.0,
        total_input_kg=100.0,
        fO2_log=-9.0,
    )

    assert result.activity_coefficients == {"H2O": pytest.approx(0.4)}
    assert melts_endmember_to_parent_oxide_activity(
        {"H2O_Liq": 0.0, "H2O": 0.4}, "H2O"
    )[0] == pytest.approx(0.4)


def test_zero_activity_is_filtered_from_every_alphamelts_scorer_map():
    backend = AlphaMELTSBackend()
    gamma_x_activities, _gammas = backend._activities_from_coefficients(
        {"SiO2_Liq": 1.0},
        {"SiO2": 0.0, "Al2O3": 100.0},
    )
    base_gamma_x = backend._emit_equilibrium_result(
        temperature_C=1200.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        phases_present=["liquid"],
        phase_masses_kg={"liquid": 1.0},
        liquid_fraction=1.0,
        activity_coefficients=gamma_x_activities,
        diagnostics={
            "diagnostic_activity_source": (
                "activity_coefficients_times_oxide_mole_fraction"
            ),
        },
    )
    base_direct = backend._emit_equilibrium_result(
        temperature_C=1200.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        phases_present=["liquid"],
        phase_masses_kg={"liquid": 1.0},
        liquid_fraction=1.0,
        activity_coefficients={"SiO2_Liq": 0.0},
        diagnostics={"diagnostic_activity_source": "melt_oxide_activities"},
    )
    water_free_gamma_x = backend._emit_equilibrium_result(
        temperature_C=1200.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        phases_present=["liquid"],
        phase_masses_kg={"liquid": 1.0},
        liquid_fraction=1.0,
        activity_coefficients={"H2O_Liq": 0.0},
        diagnostics={
            "diagnostic_activity_source": (
                "activity_coefficients_times_oxide_mole_fraction"
            ),
        },
    )

    assert base_gamma_x.activity_coefficients == {}
    assert base_direct.activity_coefficients == {}
    assert water_free_gamma_x.activity_coefficients == {}
    from simulator.diagnostic_helpers.binary_pot_battery import (
        extract_reported_quantities,
    )
    from simulator.melt_backend.base import EquilibriumResult

    assert extract_reported_quantities(base_gamma_x)[0] == {}
    assert EquilibriumResult.from_hot(
        base_gamma_x.to_engine_cache_value(engine_id="alphamelts"),
        engine_id="alphamelts",
    ).activity_coefficients == {}
    assert backend._activities_from_coefficients(
        {"H2O_Liq": 1.0}, {"SiO2": 100.0}
    )[0] == {}


def test_subprocess_inline_activity_does_not_parse_following_phase_prose_as_table():
    backend = AlphaMELTSBackend()
    output = """
Activity of H2O = 0.0
<> Stable solid assemblage achieved.
liquid: SiO2 Al2O3 FeO MgO CaO
100.0 g 50.0 15.0 10.0 10.0 15.0
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1500.000000 (C)
Melt fraction = 1.0
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1500.0,
        total_input_kg=100.0,
    )

    assert result.activity_coefficients == {}
    assert result.diagnostics.get('diagnostic_oxide_activities') in (None, {})


def test_subprocess_inline_activity_requires_explicit_species_value_syntax():
    backend = AlphaMELTSBackend()
    output = """
Liquid activities: SiO2 0.42 Na=0.08
<> Stable phase assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1500.000000 (C)
liquid: SiO2 Al2O3 FeO Na2O
100.0 g 50.0 15.0 10.0 5.0
Melt fraction = 1.0
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1500.0,
        total_input_kg=100.0,
    )

    assert result.activity_coefficients == {'Na': pytest.approx(0.08)}


@pytest.mark.parametrize('activity_header', ['Activities:', 'Liquid activities:'])
def test_subprocess_activity_header_does_not_parse_following_phase_block(
    activity_header,
):
    backend = AlphaMELTSBackend()
    output = f"""
{activity_header}
liquid: SiO2 Al2O3 FeO MgO CaO
100.0 g 50.0 15.0 10.0 10.0 15.0
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1500.000000 (C)
Melt fraction = 1.0
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1500.0,
        total_input_kg=100.0,
    )

    assert result.activity_coefficients == {}
    assert result.diagnostics.get('diagnostic_oxide_activities') in (None, {})


def test_subprocess_activity_table_rejects_loose_prose_label():
    backend = AlphaMELTSBackend()
    activities = backend._activity_table_after(
        ['Liquid activities:', 'Mass SiO2', '100.0 0.42'],
        0,
    )

    assert 'Mass' not in activities


def test_equilibrium_emission_keeps_endmember_activities_diagnostic_only():
    backend = AlphaMELTSBackend()

    result = backend._emit_equilibrium_result(
        temperature_C=1500.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={'SiO2': 50.0},
        activity_coefficients={
            'Na2SiO3': 0.08,
            'Mg2SiO4': 0.2,
            'Ca3(PO4)2': 0.03,
            'H2O': 1.0,
        },
    )

    assert result.activity_coefficients == pytest.approx({
        'Na2SiO3': 0.08,
        'Mg2SiO4': 0.2,
        'Ca3(PO4)2': 0.03,
        'H2O': 1.0,
    })
    assert result.diagnostics['diagnostic_oxide_activities'] == {}
    label_map = result.diagnostics['diagnostic_activity_label_map']
    assert label_map['Na2SiO3']['oxide_activity'] is None
    assert label_map['Mg2SiO4']['oxide_activity'] is None
    assert label_map['Ca3(PO4)2']['oxide_activity'] is None


def test_endmember_activity_labels_resolve_antoine_without_mutating_payload():
    # Endmember activities do not define pure-oxide activities. The flux
    # payload still preserves the engine's original namespace for provenance.
    from simulator.vapour_rail.batch import (
        FluxEligible,
        PressureValue,
        VapourAnswer,
        VapourBatch,
    )

    backend = AlphaMELTSBackend()
    result = backend._emit_equilibrium_result(
        temperature_C=1600.0,
        pressure_bar=1e-6,
        fO2_log=-8.0,
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={'SiO2': 50.0, 'Na2O': 5.0},
        activity_coefficients={'Na2SiO3': 0.08},
        vapor_pressures_Pa={'Na': 1.0},
        vapor_pressures_source={'Na': 'alphamelts_python_api'},
    )
    assert 'Na2O' not in result.activity_coefficients
    projected_pressures = backend._activities_times_antoine(
        1600.0,
        result.activity_coefficients,
        {'Na2O': 5.0},
        # 2026-08-05 MC-4 wave 1B: Si now carries a standard-reaction model
        # with a pO2 exponent, making pO2_bar a required input of this helper
        # (the raise on absence is the fail-loud caller-bug guard; production
        # callers thread it per the b-139 fix).
        pO2_bar=1.0e-9,
    )
    assert projected_pressures == {}

    captured: dict[str, object] = {}
    na_answer = VapourAnswer(
        species_id='Na',
        pressure=PressureValue(pa=1.0),
        selected_runtime_pressure=PressureValue(pa=1.0),
        flux=FluxEligible(alpha_ref='alpha:Na'),
        source_label='test',
        formula_id='Na',
        source_account='process.cleaned_melt',
        solve_group_id='test:Na',
        state_fingerprint='state:test',
        validation_status='pending_validation',
    )
    vapour_batch = VapourBatch(
        requested_species_ids=frozenset({'Na'}),
        channels_by_species={'Na': na_answer},
        flux_active_species_ids=frozenset({'Na'}),
    )

    def _dispatch_only(intent, **kwargs):
        assert intent is ChemistryIntent.EVAPORATION_FLUX
        captured.update(kwargs['control_inputs'])
        return types.SimpleNamespace(
            status='ok',
            diagnostic={'evaporation_flux_kg_hr': {}},
        )

    sim = types.SimpleNamespace(
        melt=types.SimpleNamespace(
            temperature_C=1600.0,
            p_total_mbar=0.0,
            melt_surface_area_m2=1.0,
            stir_state=types.SimpleNamespace(axial=0.0, radial=0.0),
        ),
        overhead=types.SimpleNamespace(
            composition={},
            headspace_temperature_K=0.0,
            pressure_mbar=0.0,
        ),
        overhead_model=types.SimpleNamespace(pipe_diameter_m=0.12),
        setpoints={'chemistry_kernel': {'allow_fallback_vapor': True}},
        vapor_pressures={
            'metals': {'Na': {'evaporation_alpha': {'value': 1.0}}},
            'oxide_vapors': {},
        },
        _build_evaporation_aux_maps=lambda vapor: (
            {species: 1.0 for species in vapor},
            {species: {} for species in vapor},
            {},
        ),
        _build_partial_melt_offgassing_diagnostic=lambda *a, **k: {},
        _dispatch_only=_dispatch_only,
        _last_vapour_batch_resolve_error={},
        _resolve_evaporation_vapour_batch=(
            lambda equilibrium, temperature_K, effective_pressure_source: vapour_batch
        ),
    )
    # Bind the production helper (simulator/evaporation.py:138) so this
    # stand-in follows the real backpressure path without copying its logic.
    sim._evaporation_bulk_partial_pressure_pa = types.MethodType(
        PyrolysisSimulator._evaporation_bulk_partial_pressure_pa,
        sim,
    )
    sim._resolve_evaporation_batch_flux_state = types.MethodType(
        PyrolysisSimulator._resolve_evaporation_batch_flux_state,
        sim,
    )

    PyrolysisSimulator._calculate_evaporation(sim, result)

    assert captured['vapor_pressure_activities'] == {'Na2SiO3': 0.08}
    assert 'Na2O' not in captured['vapor_pressure_activities']
    # VR-11 control pack: batch key is the flux authority; live map is
    # reporting-only.
    assert captured['vapour_batch_flux_pressures_Pa'] == {'Na': 1.0}
    assert captured['vapor_pressures_Pa'] == {'Na': 1.0}


def test_t162_direct_melt_component_activities_remain_valid_vapor_inputs():
    backend = AlphaMELTSBackend()
    activities = {'MgO': 0.23, 'SiO2': 0.41}

    assert backend._activity_for_vapor_species('Mg', activities) == pytest.approx(
        0.23
    )
    assert backend._activity_for_vapor_species('Si', activities) == pytest.approx(
        0.41
    )
    assert backend._activity_for_vapor_species('SiO', activities) == pytest.approx(
        0.41
    )
    assert backend._activity_for_vapor_species(
        'SiO', {'SiO2': 0.41, 'Mg2SiO4': 0.5}
    ) == pytest.approx(0.41)


def test_petthermotools_activity_extractor_selects_liquid_row_not_spinel_first():
    backend = AlphaMELTSBackend()
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': {'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
        'liquid1_prop': {'mass': 80.0},
        'spinel1': {'SiO2': 0.0, 'FeO': 25.0},
        'spinel1_prop': {'mass': 20.0},
        'Activities': [
            {'phase': 'spinel1', 'Na2O': 0.99, 'SiO2_Liq': 0.01},
            {'phase': 'liquid1', 'Na2O': 0.08, 'SiO2_Liq': 0.42},
        ],
    }, {})

    result = backend._parse_petthermotools_result(
        results,
        temperature_C=1526.85,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt={'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
    )

    assert result.activity_coefficients == pytest.approx({
        'Na2O': 0.08,
        'SiO2': 0.42,
    })
    assert result.diagnostics['diagnostic_oxide_activities'] == pytest.approx({
        'Na2O': 0.08,
        'SiO2': 0.42,
    })


def test_petthermotools_activity_extractor_falls_back_without_liquid_row():
    backend = AlphaMELTSBackend()
    expected = activity_from_chem_potential(-900.0, -1000.0, 1800.0)
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': {'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
        'liquid1_prop': {'mass': 100.0},
        'Activities': [
            {'phase': 'spinel1', 'Na2O': 0.99},
        ],
        'chemical_potentials': {'Na2O': -900.0},
        'pure_chemical_potentials': {'Na2O': -1000.0},
    }, {})

    result = backend._parse_petthermotools_result(
        results,
        temperature_C=1526.85,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt={'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
    )

    assert result.activity_coefficients == pytest.approx({'Na2O': expected})
    assert result.activity_coefficients['Na2O'] != pytest.approx(0.99)


def test_thermoengine_activity_extractor_uses_mu_minus_mu0():
    class FakeLiquidPhase:
        endmember_names = ['Na']

        def chem_potential(self, T_K, P_bar, mol=None):
            assert mol == [[1.0]]
            return [[-900.0]]

        def gibbs_energy(self, T_K, P_bar, mol=None):
            assert mol == [[1.0]]
            return [-1000.0]

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._liq_phase = FakeLiquidPhase()

    activities = transport._activities_from_chemical_potentials(
        temperature_C=1526.85,
        pressure_bar=1.0,
        component_mole_fraction={'Na': 1.0},
        comp_wt={},
    )

    assert activities == pytest.approx({
        'Na': activity_from_chem_potential(-900.0, -1000.0, 1800.0),
    })


def test_thermoengine_equilibrate_refuses_in_process_fallback(monkeypatch):
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    monkeypatch.setattr(
        transport,
        '_equilibrate_in_process',
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError('in-process fallback called')
        ),
    )

    with pytest.raises(ThermoEngineIsolationError, match='isolated worker'):
        transport.equilibrate(
            temperature_C=1200.0,
            pressure_bar=1.0,
            comp_wt={'SiO2': 50.0},
        )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_thermoengine_private_in_process_equilibrate_parses_payload(monkeypatch):
    class FakeMelts:
        bulk_wt: dict[str, float] | None = None

        def get_oxide_names(self):
            return ('SiO2', 'Al2O3')

        def get_phase_names(self):
            return ('Liquid', 'Spinel')

        def set_bulk_composition(self, bulk_wt):
            self.bulk_wt = dict(bulk_wt)

        def equilibrate_tp(self, temperature_C, pressure_mpa, *, initialize):
            assert temperature_C == 1200.0
            assert pressure_mpa == pytest.approx(0.1)
            assert initialize is True
            return [('success', temperature_C, pressure_mpa, 'root')]

        def get_list_of_phases_in_assemblage(self, root):
            assert root == 'root'
            return ('Spinel', 'Quartz')

        def get_mass_of_phase(self, root, phase):
            assert root == 'root'
            return {'Spinel': 900.0, 'Quartz': 100.0}[phase]

        def get_composition_of_phase(self, root, phase, mode):
            assert root == 'root'
            if mode == 'component':
                assert phase == 'Quartz'
                return {'formula': 'SiO2'}
            assert mode == 'oxide_wt'
            return {
                'Spinel': {'Al2O3': 71.0, 'FeO': 29.0},
                'Quartz': {'SiO2': 100.0},
            }[phase]

        def get_property_of_phase(self, root, phase, property_name):
            assert root == 'root'
            assert phase in {'Spinel', 'Quartz'}
            return {
                'GibbsFreeEnergy': -1000.0,
                'Enthalpy': -900.0,
                'Entropy': 10.0,
                'Volume': 20.0,
                'HeatCapacity': 30.0,
                'Density': 3.5,
                'DvDp': -0.02,
                'DvDt': 0.03,
            }[property_name]

        def get_thermo_properties_of_phase_components(self, root, phase, mode):
            assert root == 'root'
            assert mode == 'mu'
            return {
                'Spinel': {'MgAl2O4': -1234.5},
                'Quartz': {'Quartz': -100.0},
            }[phase]

        def get_dictionary_of_affinities(self, root, sort):
            assert root == 'root'
            assert sort is False
            return {
                'Olivine': (42.5, 'Mg1.8Fe0.2SiO4'),
                'Tridymite': (999999.0, 'SiO2'),
            }

    class FakeEquilibrate:
        def __init__(self):
            self.melts = FakeMelts()
            self.version = None

        def MELTSmodel(self, *, version):
            self.version = version
            return self.melts

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    fake_equilibrate = FakeEquilibrate()
    transport._equilibrate = fake_equilibrate
    transport._liq_phase = object()
    monkeypatch.setattr(
        transport,
        '_new_melts_model',
        lambda: fake_equilibrate.MELTSmodel(version=transport._melts_version),
    )
    monkeypatch.setattr(transport, '_clear_operation_palette', lambda: None)
    monkeypatch.setattr(
        transport,
        '_retained_solution_chemical_potentials',
        lambda _melts, _phase, *, expected_components: dict(
            expected_components),
    )

    def fail_run(*_args, **_kwargs):
        raise AssertionError('public equilibrate must not spawn subprocess')

    monkeypatch.setattr('engines.alphamelts.thermoengine.subprocess.run', fail_run)

    result = transport._equilibrate_in_process(
        temperature_C=1200.0,
        pressure_bar=1.0,
        comp_wt={'SiO2': 50.0, 'Al2O3': 0.0},
        warnings=('input-warning',),
    )

    assert fake_equilibrate.version == '1.0.2'
    assert fake_equilibrate.melts.bulk_wt == {'SiO2': 50.0}
    assert result.phases_present == ('Spinel', 'Quartz')
    assert result.phase_masses_kg == pytest.approx({
        'Spinel': 0.9,
        'Quartz': 0.1,
    })
    assert result.liquid_fraction == 0.0
    assert result.liquid_composition_wt_pct == {}
    assert result.phase_compositions == {
        'Spinel': {'Al2O3': 71.0, 'FeO': 29.0},
        'Quartz': {'SiO2': 100.0},
    }
    assert result.phase_thermo['Spinel'] == {
        'gibbs_free_energy_J': -1000.0,
        'enthalpy_J': -900.0,
        'entropy_J_K': 10.0,
        'volume_m3': pytest.approx(2.0e-4),
        'heat_capacity_J_K': 30.0,
        'density_kg_m3': 3500.0,
        'dVdP_m3_bar': pytest.approx(-2.0e-7),
        'dVdT_m3_K': pytest.approx(3.0e-7),
        'reference_mass_kg': pytest.approx(0.9),
        'reference_basis': 'thermoengine_solver_phase_amount',
    }
    assert result.chem_potentials['Spinel'] == {
        'basis': 'chemical_potential',
        'units': 'J/mol',
        'source_basis': 'chemical_potential_J_mol',
        'components': {'MgAl2O4': -1234.5},
    }
    assert result.chem_potentials['Quartz'] == {
        'basis': 'chemical_potential',
        'units': 'J/mol',
        'source_basis': 'specific_gibbs_energy_J_g',
        'components': {'Quartz': pytest.approx(-6008.3)},
        'formula': 'SiO2',
        'molar_mass_g_mol': pytest.approx(60.083),
    }
    assert result.phase_affinities == {
        'Olivine': {
            'affinity_J': 42.5,
            'state': 'undersaturated',
            'phase_scope': 'not_in_equilibrium_assemblage',
            'composition_formula': 'Mg1.8Fe0.2SiO4',
        },
        'Tridymite': {
            'affinity_J': 0.0,
            'state': 'zero_affinity_sentinel',
            'phase_scope': 'not_in_equilibrium_assemblage',
            'composition_formula': 'SiO2',
        },
    }
    assert result.system_dVdP_m3_bar == pytest.approx(-4.0e-7)
    assert result.system_dVdT_m3_K == pytest.approx(6.0e-7)
    assert result.solver_status == 'success'
    assert result.solver_converged is True
    assert result.solver_iterations is None
    assert result.system_volume == pytest.approx(4.0e-4)
    assert result.thermodynamic_basis['reference_mass_kg'] == pytest.approx(1.0)


def test_thermoengine_extras_fail_loud_on_malformed_present_value():
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )

    with pytest.raises(
        ThermoEngineNonFiniteField, match='chemical potentials.*not finite'
    ):
        transport._strict_finite_mapping(
            {'SiO2': float('nan')},
            context='ThermoEngine liquid chemical potentials',
        )


def test_thermoengine_transport_remaps_nonfinite_field_remote_error():
    from simulator.engine_pool import EngineWorkerRemoteError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_nonfinite(_kwargs):
        raise EngineWorkerRemoteError(
            'ThermoEngineNonFiniteField',
            'ThermoEngine Liquid GibbsFreeEnergy is not finite: nan',
            'remote-traceback',
        )

    transport._worker.call = _remote_nonfinite

    with pytest.raises(ThermoEngineNonFiniteField, match='not finite'):
        transport.equilibrate(
            temperature_C=1400.0,
            pressure_bar=1.0,
            comp_wt=_melts_domain_composition(),
        )


def test_thermoengine_transport_forwards_per_call_timeout():
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1
    seen = {}

    def _record_worker_call(_request, *, timeout_s=None):
        seen['timeout_s'] = timeout_s
        return object()

    transport._worker.call = _record_worker_call
    result = transport.equilibrate(
        temperature_C=1400.0,
        pressure_bar=1.0,
        comp_wt=_melts_domain_composition(),
        call_timeout_s=27.0,
    )

    assert seen['timeout_s'] == 27.0
    assert result is not None


def test_thermoengine_transport_remaps_fo2_undefined_remote_error():
    """Child ThermoEngineFO2UndefinedError must survive the process boundary.

    Red-by-revert of the remap dict entry: the name degrades to
    RuntimeError and the backend then closes.
    """
    from simulator.engine_pool import EngineWorkerRemoteError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_fo2(_kwargs):
        raise EngineWorkerRemoteError(
            'ThermoEngineFO2UndefinedError',
            'ThermoEngine liquid Fe2O3 is at the zero-ferric limiting state',
            'remote-traceback',
        )

    transport._worker.call = _remote_fo2

    with pytest.raises(ThermoEngineFO2UndefinedError, match='zero-ferric'):
        transport.equilibrate(
            temperature_C=1400.0,
            pressure_bar=1.0,
            comp_wt=_melts_domain_composition(),
        )


def test_thermoengine_transport_remaps_fo2_omitted_remote_error():
    """Child ThermoEngineFO2OmittedError must survive the process boundary.

    Red-by-revert of the remap dict entry: the name degrades to
    RuntimeError and the backend then closes.
    """
    from simulator.engine_pool import EngineWorkerRemoteError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_omitted(_kwargs):
        raise EngineWorkerRemoteError(
            'ThermoEngineFO2OmittedError',
            'ThermoEngine equilibrium omitted solved fO2 without a '
            'typed proven-undefined reason',
            'remote-traceback',
        )

    transport._worker.call = _remote_omitted

    with pytest.raises(ThermoEngineFO2OmittedError, match='omitted solved fO2'):
        transport.equilibrate(
            temperature_C=1400.0,
            pressure_bar=1.0,
            comp_wt=_melts_domain_composition(),
        )


def test_thermoengine_transport_unrecognised_remote_name_is_runtime_error():
    from simulator.engine_pool import EngineWorkerRemoteError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_unknown(_kwargs):
        raise EngineWorkerRemoteError(
            'SomeNewRemoteError',
            'affinity shape unexpected',
            'remote-traceback',
        )

    transport._worker.call = _remote_unknown

    with pytest.raises(RuntimeError, match='affinity shape unexpected'):
        transport.equilibrate(
            temperature_C=1400.0,
            pressure_bar=1.0,
            comp_wt=_melts_domain_composition(),
        )


def test_thermoengine_backend_closes_on_unrecognised_remote_error():
    """Unknown child names stay untyped and still close the handle."""
    from simulator.engine_pool import EngineWorkerRemoteError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_unknown(_kwargs):
        raise EngineWorkerRemoteError(
            'SomeNewRemoteError',
            'affinity shape unexpected',
            'remote-traceback',
        )

    transport._worker.call = _remote_unknown
    backend = ThermoEngineBackend()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(RuntimeError, match='equilibrium failed'):
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            None,
            1.0,
        )
    assert backend.is_available() is False
    assert backend._thermoengine_transport is None
    reason = backend.unavailable_reason()
    assert reason.startswith('ThermoEngine transport closed after RuntimeError')
    assert 'affinity shape unexpected' in reason
    assert backend.transport_close_count() == 1
    assert backend.transport_closed_mid_run() is True


def test_thermoengine_close_count_ignores_init_teardown():
    """Init failure must not look like a mid-run latch."""
    backend = ThermoEngineBackend()
    backend._thermoengine_transport = object()
    backend._mode = None
    backend._close_after_failure(ImportError('native library missing'))
    assert backend.transport_close_count() == 0
    assert backend.transport_closed_mid_run() is False


def test_thermoengine_backend_respawns_worker_after_nonfinite_field():
    """Keep-handle plus discarded child: the next call must start() again."""
    from simulator.engine_pool import EngineWorkerRemoteError

    payload = ThermoEnginePayload(
        phases_present=('Liquid',),
        phase_masses_kg={'Liquid': 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct={'SiO2': 70.0, 'Al2O3': 30.0},
        activity_coefficients={'SiO2': 0.4},
        solved_fO2_log=None,
        solved_fO2_reason='undefined_zero_ferric_liquid',
    )

    class RespawnWorker:
        def __init__(self):
            self.process = object()
            self.start_count = 1
            self.starts = 0
            self.calls = 0

        def start(self):
            self.starts += 1
            self.process = object()
            self.start_count += 1

        def call(self, _kwargs):
            if self.process is None:
                self.start()
            self.calls += 1
            if self.calls == 1:
                self.process = None
                raise EngineWorkerRemoteError(
                    'ThermoEngineNonFiniteField',
                    'ThermoEngine Liquid GibbsFreeEnergy is not finite: nan',
                    'remote-traceback',
                )
            return payload

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    worker = RespawnWorker()
    transport._worker = worker
    backend = ThermoEngineBackend()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineNonFiniteField, match='not finite'):
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            None,
            1.0,
        )
    assert backend.is_available() is True
    assert backend._thermoengine_transport is transport
    assert worker.process is None
    assert worker.starts == 0

    result = backend._equilibrate_thermoengine(
        1400.0,
        {'SiO2': 70.0, 'Al2O3': 30.0},
        None,
        1.0,
    )
    assert result.status == 'ok'
    assert worker.starts == 1
    assert worker.calls == 2
    assert backend.is_available() is True


_FO2_BRACKET_VALUEERROR = (
    'ThermoEngine absolute fO2 target is outside the attainable '
    'Fe-redox bracket: requested=-9'
)


def test_thermoengine_fo2_bracket_valueerror_is_retyped_and_keeps_handle():
    """Producer: OOD physics must not tear down a live transport."""
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_bracket(**_kwargs):
        raise ValueError(_FO2_BRACKET_VALUEERROR)

    transport.equilibrate = _remote_bracket
    backend = ThermoEngineBackend()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineOutOfDomainError) as excinfo:
        backend._equilibrate_thermoengine(
            1626.85,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )
    assert (
        excinfo.value.cause
        is ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET
    )
    assert excinfo.value.backend_failure_category == 'out_of_domain'
    assert backend.is_available() is True
    assert backend._thermoengine_transport is transport
    assert backend.transport_close_count() == 0
    assert backend.unavailable_reason() == ''


def test_thermoengine_typed_fo2_ood_does_not_close_transport():
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_typed(**_kwargs):
        raise ThermoEngineOutOfDomainError(
            ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET,
            requested=-9.0,
        )

    transport.equilibrate = _remote_typed
    backend = ThermoEngineBackend()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineOutOfDomainError):
        backend._equilibrate_thermoengine(
            1750.0,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )
    assert backend.is_available() is True
    assert backend.transport_close_count() == 0


def test_thermoengine_close_refuses_timeout_cause():
    backend = ThermoEngineBackend()
    backend._thermoengine_transport = object()
    backend._mode = 'thermoengine'
    with pytest.raises(RuntimeError, match='must not close'):
        backend._close_after_failure(
            ThermoEngineTimeoutError(
                ThermoEngineTimeoutCause.SMOKE_EQUILIBRIUM_TIMEOUT,
                timeout_s=1.0,
            )
        )
    assert backend.is_available() is True
    assert backend.transport_close_count() == 0


def test_thermoengine_close_refuses_out_of_domain_cause():
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    backend = ThermoEngineBackend()
    backend._thermoengine_transport = object()
    backend._mode = 'thermoengine'
    with pytest.raises(RuntimeError, match='must not close'):
        backend._close_after_failure(
            ThermoEngineOutOfDomainError(
                ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET,
                requested=-9.0,
            )
        )
    assert backend.is_available() is True
    assert backend.transport_close_count() == 0


_SMOKE_OOD_HEALTH_REASON = (
    'ThermoEngine smoke equilibrium failed: ThermoEngineOutOfDomainError: '
    'fo2_outside_attainable_bracket: ThermoEngine absolute fO2 target is '
    'outside the attainable Fe-redox bracket: requested=-9'
)

_IMPORT_ERROR_QUOTING_REFUSAL_MARK = ImportError(
    'ThermoEngine worker died after: fo2_outside_attainable_bracket: '
    'ThermoEngine absolute fO2 target is outside the attainable '
    'Fe-redox bracket: requested=-9'
)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_initialize_ood_smoke_closes_and_raises_typed_refusal(monkeypatch):
    """Init-time OOD-marked smoke failure is a typed refusal, not ImportError.

    Invert: wrap the health-check OOD as ImportError again and this fails
    because the raised type is ImportError. Forces the real initialize
    wrapper via health_check, not a pre-built ThermoEngineOutOfDomainError.
    """
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
        thermoengine_refusal_cause_from_exception,
    )

    created: list[object] = []

    class FakeThermoEngineTransport:
        engine_version = 'thermoengine fake'

        def __init__(
            self,
            *,
            model_name,
            activity_converter,
            equilibrate_timeout_s,
            health_timeout_s=None,
        ):
            self.close_calls = 0
            created.append(self)

        def initialize(self):
            return True

        def health_check(self, timeout_s=None):
            return False, _SMOKE_OOD_HEALTH_REASON

        def close(self):
            self.close_calls += 1

    monkeypatch.setattr(
        'simulator.melt_backend.thermoengine.ThermoEngineTransport',
        FakeThermoEngineTransport,
    )
    backend = ThermoEngineBackend()
    smoke_exc = ImportError(_SMOKE_OOD_HEALTH_REASON)
    assert thermoengine_refusal_cause_from_exception(smoke_exc) is not None

    with pytest.raises(ThermoEngineOutOfDomainError) as excinfo:
        backend.initialize({})
    assert type(excinfo.value) is ThermoEngineOutOfDomainError
    assert excinfo.value.cause is ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET
    assert type(excinfo.value) is not ImportError
    assert 'must not close the transport' not in str(excinfo.value)
    assert 'fo2_outside_attainable_bracket' in str(excinfo.value)
    assert 'outside the attainable Fe-redox bracket' in str(excinfo.value)
    assert len(created) == 1
    assert created[0].close_calls == 1
    assert backend._thermoengine_transport is None
    assert backend.is_available() is False
    assert backend.transport_close_count() == 0


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_initialize_worker_timeout_raises_typed_timeout_not_import_error(
    monkeypatch,
):
    """Init-wall EngineWorkerTimeout is unfinished computation, not absence.

    Invert: wrap transport.initialize() EngineWorkerTimeout as ImportError
    again and this fails because the raised type is ImportError. Forces
    the real initialize wrapper, not a pre-built ThermoEngineTimeoutError.
    """
    created: list[object] = []

    class FakeThermoEngineTransport:
        engine_version = 'thermoengine fake'

        def __init__(
            self,
            *,
            model_name,
            activity_converter,
            equilibrate_timeout_s,
            health_timeout_s=None,
        ):
            del model_name, activity_converter, equilibrate_timeout_s
            del health_timeout_s
            self.close_calls = 0
            created.append(self)

        def initialize(self):
            raise EngineWorkerTimeout(
                'ThermoEngine transport', 8.0, phase='init'
            )

        def health_check(self, timeout_s=None):
            del timeout_s
            raise AssertionError(
                'health_check must not run after initialize timeout'
            )

        def close(self):
            self.close_calls += 1

    monkeypatch.setattr(
        'simulator.melt_backend.thermoengine.ThermoEngineTransport',
        FakeThermoEngineTransport,
    )
    backend = ThermoEngineBackend()
    with pytest.raises(ThermoEngineTimeoutError) as excinfo:
        backend.initialize({})
    assert type(excinfo.value) is ThermoEngineTimeoutError
    assert type(excinfo.value) is not ImportError
    assert (
        excinfo.value.cause
        is ThermoEngineTimeoutCause.WARM_CALL_EQUILIBRIUM_TIMEOUT
    )
    assert excinfo.value.backend_failure_category == 'not_converged'
    assert excinfo.value.backend_failure_category != 'unavailable'
    assert 'unavailable' not in str(excinfo.value).lower()
    assert len(created) == 1
    assert created[0].close_calls == 1
    assert backend.is_available() is False
    assert backend.transport_close_count() == 0
    assert isinstance(excinfo.value.__cause__, EngineWorkerTimeout)


def test_midrun_ood_keeps_handle_and_never_emits_absence_token():
    """Live mid-run OOD must keep the handle and must not mint absence."""
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )
    from benchmarks.melt_activity_benchmark import classify_engine_exception

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_typed(**_kwargs):
        raise ThermoEngineOutOfDomainError(
            ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET,
            requested=-9.0,
        )

    transport.equilibrate = _remote_typed
    backend = ThermoEngineBackend()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineOutOfDomainError) as excinfo:
        backend._equilibrate_thermoengine(
            1750.0,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )
    assert type(excinfo.value) is ThermoEngineOutOfDomainError
    assert backend.is_available() is True
    assert backend._thermoengine_transport is transport
    assert backend.transport_close_count() == 0
    assert backend.unavailable_reason() == ''
    status, reason = classify_engine_exception(excinfo.value)
    assert status != 'unavailable'
    assert 'unavailable' not in reason.lower()


def test_midrun_importerror_quoting_refusal_mark_closes_and_is_counted():
    """Adapter death whose ImportError quotes a refusal mark must close."""
    from engines.alphamelts.thermoengine import (
        thermoengine_refusal_cause_from_exception,
    )

    assert (
        thermoengine_refusal_cause_from_exception(
            _IMPORT_ERROR_QUOTING_REFUSAL_MARK
        )
        is not None
    )

    class DyingTransport:
        def __init__(self):
            self.close_calls = 0

        def equilibrate(self, **_kwargs):
            raise ImportError(str(_IMPORT_ERROR_QUOTING_REFUSAL_MARK))

        def close(self):
            self.close_calls += 1

    backend = ThermoEngineBackend()
    transport = DyingTransport()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ImportError) as excinfo:
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )
    assert type(excinfo.value) is ImportError
    assert 'must not close the transport' not in str(excinfo.value)
    assert transport.close_calls == 1
    assert backend._thermoengine_transport is None
    assert backend.is_available() is False
    assert backend.transport_close_count() == 1
    assert backend.transport_closed_mid_run() is True
    with pytest.raises(ImportError, match='not initialized'):
        backend._equilibrate_thermoengine(
            1400.0,
            _melts_domain_composition(),
            -9.0,
            1.0,
        )


def test_thermoengine_transport_remaps_ood_remote_by_name():
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )
    from simulator.engine_pool import EngineWorkerRemoteError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_ood(_kwargs):
        raise EngineWorkerRemoteError(
            'ThermoEngineOutOfDomainError',
            (
                'fo2_outside_attainable_bracket: ThermoEngine absolute fO2 '
                'target is outside the attainable Fe-redox bracket: '
                'requested=-9'
            ),
            'remote-traceback',
        )

    transport._worker.call = _remote_ood
    with pytest.raises(ThermoEngineOutOfDomainError) as excinfo:
        transport.equilibrate(
            temperature_C=1400.0,
            pressure_bar=1.0,
            comp_wt=_melts_domain_composition(),
            fO2_log=-9.0,
        )
    assert (
        excinfo.value.cause
        is ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET
    )
    assert excinfo.value.requested == pytest.approx(-9.0)


def test_thermoengine_fo2_requires_iron_is_retyped_and_keeps_handle():
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._worker.start_count = 1

    def _remote_no_fe(**_kwargs):
        raise ValueError(
            'ThermoEngine cannot impose absolute fO2 without FeO/Fe2O3'
        )

    transport.equilibrate = _remote_no_fe
    backend = ThermoEngineBackend()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'

    with pytest.raises(ThermoEngineOutOfDomainError) as excinfo:
        backend._equilibrate_thermoengine(
            1750.0,
            {'SiO2': 50.0, 'Al2O3': 20.0, 'CaO': 30.0},
            -9.0,
            1.0,
        )
    assert excinfo.value.cause is ThermoEngineRefusalCause.FO2_REQUIRES_IRON
    assert excinfo.value.backend_failure_category == 'refused'
    assert backend.is_available() is True
    assert backend.transport_close_count() == 0


def test_unclassified_ood_message_raises_instead_of_inheriting():
    from engines.alphamelts.thermoengine import (
        reconstruct_thermoengine_out_of_domain_error,
        thermoengine_refusal_cause_from_text,
    )

    with pytest.raises(RuntimeError, match='unclassified'):
        reconstruct_thermoengine_out_of_domain_error(
            'some new physics refusal nobody classified'
        )
    with pytest.raises(RuntimeError, match='unclassified'):
        thermoengine_refusal_cause_from_text(
            'some new physics refusal nobody classified'
        )


def test_classifier_rejects_first_colon_fragment_win():
    """P2-B: a later token in a debug string must not steal the cause."""
    from engines.alphamelts.thermoengine import (
        classify_thermoengine_refusal_message,
    )

    with pytest.raises(RuntimeError, match='unclassified'):
        classify_thermoengine_refusal_message(
            'debug: fo2_requires_iron: later we also saw '
            'fo2_outside_attainable_bracket: requested=-9'
        )


def test_fo2_impose_sibling_causes_are_closed_and_keep_handle():
    """P1-B: impose-family raises classify and do not tear the transport."""
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
        classify_thermoengine_refusal_message,
    )

    expected = (
        (
            'ThermoEngine Kress91 fO2 seed must have a positive finite '
            'ferric fraction below one',
            ThermoEngineRefusalCause.FO2_SEED_NOT_INTERIOR,
            'out_of_domain',
        ),
        (
            'ThermoEngine non-monotonic/buffered fO2 region: '
            'ferric fractions 0.1..0.2 echo 1..1',
            ThermoEngineRefusalCause.FO2_NONMONOTONIC_BUFFERED,
            'out_of_domain',
        ),
        (
            'ThermoEngine fO2 bracket collapsed in ferric-fraction '
            'space before its fO2 width converged',
            ThermoEngineRefusalCause.FO2_BRACKET_COLLAPSED,
            'out_of_domain',
        ),
        (
            'ThermoEngine failed to impose absolute fO2 within tolerance',
            ThermoEngineRefusalCause.FO2_IMPOSE_OUTSIDE_TOLERANCE,
            'out_of_domain',
        ),
        (
            'ThermoEngine cannot echo imposed fO2 without a liquid phase',
            ThermoEngineRefusalCause.FO2_ECHO_REQUIRES_LIQUID,
            'out_of_domain',
        ),
        (
            'ThermoEngine returned a non-finite fO2 echo',
            ThermoEngineRefusalCause.FO2_ECHO_NONFINITE,
            'out_of_domain',
        ),
        (
            'ThermoEngine absolute fO2 target must be finite',
            ThermoEngineRefusalCause.FO2_TARGET_NOT_FINITE,
            'refused',
        ),
    )
    def _raise_message(text: str):
        def _equilibrate(**_kwargs):
            raise ValueError(text)
        return _equilibrate

    for message, cause, status in expected:
        assert classify_thermoengine_refusal_message(message) is cause
        transport = ThermoEngineTransport(
            model_name='MELTSv1.0.2',
            activity_converter=activity_from_chem_potential,
        )
        transport.equilibrate = _raise_message(message)
        backend = ThermoEngineBackend()
        backend._thermoengine_transport = transport
        backend._mode = 'thermoengine'
        with pytest.raises(ThermoEngineOutOfDomainError) as excinfo:
            backend._equilibrate_thermoengine(
                1400.0,
                _melts_domain_composition(),
                -9.0,
                1.0,
            )
        assert excinfo.value.cause is cause
        assert excinfo.value.backend_failure_category == status
        assert backend.is_available() is True
        assert backend.transport_close_count() == 0


def test_untyped_close_then_next_probe_is_not_attempted():
    """P1-A: untyped teardown must not fabricate the next row's fields."""
    from engines.alphamelts import AlphaMELTSProvider
    from engines.alphamelts.thermoengine import (
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_REASON,
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS,
    )
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    class _OnceThenDead:
        def __init__(self):
            self.calls = 0

        def equilibrate(self, **_kwargs):
            self.calls += 1
            raise RuntimeError('affinity shape mismatch')

        def close(self):
            return None

    backend = ThermoEngineBackend()
    transport = _OnceThenDead()
    backend._thermoengine_transport = transport
    backend._mode = 'thermoengine'
    provider = AlphaMELTSProvider(backend=backend)
    request = IntentRequest(
        intent=ChemistryIntent.SILICATE_EQUILIBRIUM,
        account_view=ProviderAccountView(
            accounts={
                'process.cleaned_melt': {
                    'SiO2': 0.8,
                    'Al2O3': 0.15,
                    'FeO': 0.1,
                    'MgO': 0.2,
                    'CaO': 0.15,
                    'Na2O': 0.05,
                }
            },
            species_formula_registry={},
        ),
        temperature_C=1626.85,
        pressure_bar=1.0,
        fO2_log=-9.0,
        control_inputs={},
    )
    with pytest.raises(RuntimeError, match='affinity shape mismatch'):
        provider.dispatch(request)
    assert transport.calls == 1
    assert backend.transport_close_count() == 1
    second = provider.dispatch(request)
    assert transport.calls == 1
    assert second.status == THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS
    assert second.warnings == (THERMOENGINE_PRIOR_TRANSPORT_CLOSED_REASON,)
    assert 'affinity shape' not in second.warnings[0]
    diagnostic = second.diagnostic or {}
    assert diagnostic.get('mode') != 'thermoengine'
    assert diagnostic.get('backend_status') == (
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS
    )


def test_thermoengine_solution_mu_recovers_before_finite_validation(monkeypatch):
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    melts = types.SimpleNamespace(
        get_thermo_properties_of_phase_components=lambda *_args, **_kwargs: {
            'chromite': float('nan'),
            'hercynite': float('inf'),
        },
    )
    monkeypatch.setattr(
        transport,
        '_retained_solution_chemical_potentials',
        lambda _melts, phase, *, expected_components: {
            'chromite': -1_932_000.0,
            'hercynite': -2_404_000.0,
        },
    )

    assert transport._chemical_potentials_for_phase(
        melts, 'root', 'Spinel'
    ) == {
        'chromite': -1_932_000.0,
        'hercynite': -2_404_000.0,
    }


def test_thermoengine_adapter_version_is_part_of_cache_identity():
    assert thermoengine_module._thermoengine_cache_identity(
        'thermoengine MELTS 1.0.2'
    ) == (
        'thermoengine MELTS 1.0.2 '
        '(adapter=regolith-thermoengine-v2)'
    )


def test_thermoengine_formula_canonicalizes_native_signed_zero():
    assert ThermoEngineTransport._canonical_formula(
        'Mg1.00Fe-0.00SiO4'
    ) == 'Mg1.00Fe0.00SiO4'


def test_thermoengine_native_model_gets_call_namespace_and_balanced_cleanup():
    decremented = []
    phase = types.SimpleNamespace(
        operationParent='Python',
        decrementInstanceCountOfPhase=lambda: decremented.append('Augite'),
    )
    phase_wrapper = types.SimpleNamespace(phaseClassInstance=phase)
    native = types.SimpleNamespace(
        dictionaryOfPhasesInSystem={'Augite': phase_wrapper},
    )
    model = types.SimpleNamespace(
        melts=native,
        get_list_of_phases_in_assemblage=lambda root: ('Augite',),
    )
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._equilibrate = types.SimpleNamespace(
        MELTSmodel=lambda **_kwargs: model,
    )
    transport._operation_parent = 'test-call-7'

    created = transport._new_melts_model()
    transport._operation_roots = [(created, 'root')]
    transport._clear_operation_palette()

    assert created is model
    assert phase.operationParent == 'test-call-7'
    assert decremented == ['Augite']
    assert transport._operation_roots == []


def test_thermoengine_operation_cleanup_runs_when_payload_build_raises(
    monkeypatch,
):
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    cleaned = []
    monkeypatch.setattr(
        transport,
        '_equilibrate_isolated',
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError('parse failed')),
    )
    monkeypatch.setattr(
        transport,
        '_clear_operation_palette',
        lambda: cleaned.append(transport._operation_parent),
    )

    with pytest.raises(RuntimeError, match='parse failed'):
        transport._equilibrate_in_process(
            temperature_C=1200.0,
            pressure_bar=1.0,
            comp_wt={'SiO2': 100.0},
        )

    assert len(cleaned) == 1
    assert cleaned[0].startswith('RegolithPyrolysis-')
    assert transport._operation_parent is None


def test_thermoengine_operation_cleanup_failure_is_fail_closed(monkeypatch):
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    monkeypatch.setattr(
        transport,
        '_equilibrate_isolated',
        lambda **_kwargs: ThermoEnginePayload(),
    )
    monkeypatch.setattr(
        transport,
        '_clear_operation_palette',
        lambda: (_ for _ in ()).throw(RuntimeError('cleanup failed')),
    )

    with pytest.raises(RuntimeError, match='cleanup failed'):
        transport._equilibrate_in_process(
            temperature_C=1200.0,
            pressure_bar=1.0,
            comp_wt={'SiO2': 100.0},
        )

    assert transport._operation_parent is None


def test_thermoengine_retained_solution_mu_reads_owned_native_vectors():
    class Vector:
        def __init__(self, values):
            self.values = values

        def pointerToDouble(self):
            return self.values

    class Component:
        def __init__(self, name):
            self.phaseName = name

    class Phase:
        phaseName = 'Spinel'

        def convertElementsToMoles_(self, elements):
            assert elements == [1.0, 2.0]
            return Vector([0.25, 0.75])

        def getChemicalPotentialFromMolesOfComponents_andT_andP_(
            self, moles, temperature, pressure,
        ):
            assert moles == [0.25, 0.75]
            assert (temperature, pressure) == (1633.15, 500.0)
            return Vector([-1_932_000.0, -2_404_000.0])

        def numberOfSolutionComponents(self):
            return 2

        def componentAtIndex_(self, index):
            return Component(('chromite', 'hercynite')[index])

    phase = Phase()
    phase_wrapper = types.SimpleNamespace(
        phaseClassInstance=phase,
        bulkCompositionInElements=Vector([1.0, 2.0]),
    )
    state = types.SimpleNamespace(
        phasesInSystem={'Spinel': phase_wrapper},
        T=1633.15,
        P=500.0,
    )
    melts = types.SimpleNamespace(
        melts=types.SimpleNamespace(
            valueForKey_=lambda key: state if key == 'equilibrateState' else None,
        ),
    )
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )

    result = transport._retained_solution_chemical_potentials(
        melts,
        'Spinel',
        expected_components={'chromite': 0.0, 'hercynite': 0.0},
    )

    assert result == {
        'chromite': -1_932_000.0,
        'hercynite': -2_404_000.0,
    }


def test_alphamelts_thermoengine_default_is_intrinsic_closed(monkeypatch):
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    seen = {}

    class FakeTransport:
        def equilibrate(self, **kwargs):
            seen.update(kwargs)
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={'SiO2': 100.0},
                solved_fO2_log=-8.25,
                phase_universe_size=54,
            )

    backend._thermoengine_transport = FakeTransport()
    monkeypatch.setattr(
        backend,
        '_activities_times_antoine_or_fail',
        lambda *_args, **_kwargs: {},
    )

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg={'SiO2': 0.5, 'Al2O3': 0.5},
        pressure_bar=1.0,
    )

    assert seen['fO2_log'] is None
    assert result.fO2_log == pytest.approx(-8.25)
    assert result.diagnostics['fO2_transport'] == (
        'thermoengine_intrinsic_closed'
    )
    assert 'requested_fO2_log' not in result.diagnostics


@pytest.mark.parametrize('requested_fO2_log', [None, -12.0, -9.0, -6.0, -3.0, 0.0])
def test_thermoengine_standalone_shadow_parity_with_frozen_legacy_oracle(
    requested_fO2_log,
):
    class ShadowTransport:
        engine_version = 'thermoengine shadow-v1'

        def equilibrate(self, **kwargs):
            solved = -8.25 if kwargs['fO2_log'] is None else kwargs['fO2_log']
            return ThermoEnginePayload(
                phases_present=('Liquid', 'olivine'),
                phase_masses_kg={'Liquid': 0.75, 'olivine': 0.25},
                liquid_fraction=0.75,
                liquid_composition_wt_pct={'SiO2': 55.0, 'MgO': 45.0},
                solved_fO2_log=solved,
                phase_universe_size=54,
                fO2_solve_count=0 if kwargs['fO2_log'] is None else 5,
                phase_compositions={
                    'Liquid': {'SiO2': 55.0, 'MgO': 45.0},
                    'olivine': {'SiO2': 40.0, 'MgO': 60.0},
                },
                phase_thermo={
                    'Liquid': {
                        'gibbs_free_energy_J': -1.0,
                        'enthalpy_J': 2.0,
                        'entropy_J_K': 3.0,
                        'volume_m3': 4.0e-5,
                        'heat_capacity_J_K': 5.0,
                        'density_kg_m3': 2650.0,
                        'reference_mass_kg': 0.75,
                        'reference_basis': 'thermoengine_solver_phase_amount',
                    },
                },
                chem_potentials={'Liquid': {
                    'basis': 'chemical_potential',
                    'units': 'J/mol',
                    'source_basis': 'chemical_potential_J_mol',
                    'components': {'SiO2': -10.0},
                }},
                phase_affinities={
                    'quartz': {
                        'affinity_J': 12.5,
                        'state': 'undersaturated',
                        'phase_scope': 'not_in_equilibrium_assemblage',
                        'composition_formula': 'SiO2',
                    },
                },
                thermodynamic_basis={
                    'reference_basis': 'thermoengine_solver_system_amount',
                    'reference_mass_kg': 1.0,
                    'system_enthalpy': {'units': 'J'},
                    'system_entropy': {'units': 'J/K'},
                    'system_volume': {'units': 'm3', 'source_units': 'J/bar'},
                    'system_heat_capacity_Cp': {'units': 'J/K'},
                },
                liquid_density_kg_m3=2650.0,
                system_enthalpy=2.0,
                system_entropy=3.0,
                system_volume=4.0e-5,
                system_heat_capacity_Cp=5.0,
                activity_coefficients={'SiO2': 0.5},
                fe_redox_split={'FeO_wt_pct': 9.0, 'Fe2O3_wt_pct': 1.0},
                warnings=('frozen oracle warning',),
            )

        def close(self):
            return None

    class ShadowBackend(ThermoEngineBackend):
        def initialize(self, _config):
            self._thermoengine_transport = ShadowTransport()
            self._engine_version = self._thermoengine_transport.engine_version
            self._mode = 'thermoengine'
            self._vaporock_available = False
            self._activities_times_antoine_or_fail = (
                lambda *_args, **_kwargs: {'SiO': 12.5}
            )
            return True

    standalone = resolve_backend(
        'thermoengine',
        BackendSelectionPolicy.RUNNER_STRICT,
        thermoengine_backend_cls=ShadowBackend,
    )
    kwargs = {
        'temperature_C': 1400.0,
        'composition_kg': _melts_domain_composition(),
        'pressure_bar': 1.0,
        'fO2_log': requested_fO2_log,
    }

    result = standalone.equilibrate(**kwargs)

    # Frozen projection of the pre-refactor AlphaMELTSBackend
    # mode='thermoengine' emitter. This oracle is deliberately independent of
    # ThermoEngineBackend so routing/emission drift cannot self-validate.
    assert result.phases_present == ['Liquid', 'olivine']
    assert result.phase_masses_kg == {'Liquid': 0.75, 'olivine': 0.25}
    assert result.liquid_fraction == 0.75
    assert result.liquid_composition_wt_pct == {'SiO2': 55.0, 'MgO': 45.0}
    assert result.fO2_log == (-8.25 if requested_fO2_log is None else requested_fO2_log)
    assert result.phase_compositions == {
        'Liquid': {'SiO2': 55.0, 'MgO': 45.0},
        'olivine': {'SiO2': 40.0, 'MgO': 60.0},
    }
    assert result.phase_thermo == {
        'Liquid': {
            'gibbs_free_energy_J': -1.0,
            'enthalpy_J': 2.0,
            'entropy_J_K': 3.0,
            'volume_m3': 4.0e-5,
            'heat_capacity_J_K': 5.0,
            'density_kg_m3': 2650.0,
            'reference_mass_kg': 0.75,
            'reference_basis': 'thermoengine_solver_phase_amount',
        },
    }
    assert result.chem_potentials == {'Liquid': {
        'basis': 'chemical_potential',
        'units': 'J/mol',
        'source_basis': 'chemical_potential_J_mol',
        'components': {'SiO2': -10.0},
    }}
    assert result.phase_affinities == {
        'quartz': {
            'affinity_J': 12.5,
            'state': 'undersaturated',
            'phase_scope': 'not_in_equilibrium_assemblage',
            'composition_formula': 'SiO2',
        },
    }
    assert result.liquid_density_kg_m3 == pytest.approx(2650.0)
    assert result.system_enthalpy == pytest.approx(2.0)
    assert result.system_entropy == pytest.approx(3.0)
    assert result.system_volume == pytest.approx(4.0e-5)
    assert result.system_heat_capacity_Cp == pytest.approx(5.0)
    assert result.diagnostics['thermodynamic_basis']['reference_mass_kg'] == 1.0
    assert result.activity_coefficients == {'SiO2': 0.5}
    assert result.fe_redox_split == {'FeO_wt_pct': 9.0, 'Fe2O3_wt_pct': 1.0}
    assert result.vapor_pressures_Pa == {'SiO': 12.5}
    assert result.temperature_C == pytest.approx(1400.0)
    assert result.pressure_bar == pytest.approx(1.0)
    assert result.status == 'ok'
    assert result.warnings == ['frozen oracle warning']
    assert result.diagnostics['fO2_transport'] == (
        'thermoengine_intrinsic_closed'
        if requested_fO2_log is None
        else 'thermoengine_oxygen_root'
    )
    assert result.diagnostics['thermoengine_fO2_solve_count'] == (
        0 if requested_fO2_log is None else 5
    )
    assert result.backend_name == 'thermoengine'
    assert result.engine_version == 'thermoengine shadow-v1'
    assert result.ledger_transition is None


def test_thermoengine_private_solver_imposes_absolute_fo2_with_python_fake(
    monkeypatch,
):
    class FakeMelts:
        def __init__(self):
            self.bulk_wt = {}

        def get_oxide_names(self):
            return ('SiO2', 'FeO', 'Fe2O3')

        def get_phase_names(self):
            return ('Liquid', 'Spinel')

        def set_bulk_composition(self, bulk_wt):
            self.bulk_wt = dict(bulk_wt)

        def equilibrate_tp(self, temperature_C, pressure_mpa, *, initialize):
            assert temperature_C == 1200.0
            assert pressure_mpa == pytest.approx(0.1)
            assert initialize is True
            return [('success', temperature_C, pressure_mpa, self)]

        def get_list_of_phases_in_assemblage(self, root):
            assert root is self
            return ('Liquid', 'Spinel')

        def get_mass_of_phase(self, root, phase):
            assert root is self
            return {'Liquid': 900.0, 'Spinel': 100.0}[phase]

        def get_composition_of_phase(self, root, phase, basis):
            assert root is self
            if basis != 'oxide_wt':
                return {}
            # Merge (t-286 extras): composition is queried per-phase now, not
            # just Liquid. Liquid keeps the bulk; other phases return a finite
            # placeholder (this fO2 test asserts only on the liquid + echo).
            if phase == 'Liquid':
                return dict(self.bulk_wt)
            return {'MgO': 20.0, 'Al2O3': 70.0, 'FeO': 10.0}

        def get_property_of_phase(self, root, phase, property_name):
            # t-286 extras: per-phase G/H/S/V/Cp/density; finite placeholders.
            assert root is self
            return 1.0

        def get_thermo_properties_of_phase_components(self, root, phase, mode):
            # t-286 extras: per-component chemical potentials (mode='mu').
            assert root is self
            assert mode == 'mu'
            return {'SiO2': -1000.0}

        def get_dictionary_of_affinities(self, root, sort=False):
            # t-286 extras: undersaturated affinities {phase: (affinity, comp)}.
            assert root is self
            return {'Olivine': (500.0, 'Mg2SiO4')}

    class FakeEquilibrate:
        def __init__(self):
            self.models = []

        def MELTSmodel(self, *, version):
            assert version == '1.0.2'
            model = FakeMelts()
            self.models.append(model)
            return model

    fake_equilibrate = FakeEquilibrate()
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._equilibrate = fake_equilibrate
    transport._liq_phase = object()
    monkeypatch.setattr(
        transport,
        '_new_melts_model',
        lambda: fake_equilibrate.MELTSmodel(version=transport._melts_version),
    )
    monkeypatch.setattr(transport, '_clear_operation_palette', lambda: None)
    monkeypatch.setattr(
        transport,
        '_retained_solution_chemical_potentials',
        lambda _melts, _phase, *, expected_components: dict(
            expected_components),
    )

    def echo(model, _root, **_kwargs):
        feo = model.bulk_wt['FeO'] / 71.8444
        fe2o3 = model.bulk_wt['Fe2O3'] / 159.6882
        ferric_fraction = 2.0 * fe2o3 / (feo + 2.0 * fe2o3)
        return -10.0 + 10.0 * ferric_fraction

    monkeypatch.setattr(transport, '_echo_log_fO2', echo)
    monkeypatch.setattr(
        transport,
        '_activities_from_chemical_potentials',
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(transport, '_fe_redox_split', lambda _comp: {})

    result = transport._equilibrate_in_process(
        temperature_C=1200.0,
        pressure_bar=1.0,
        comp_wt={'SiO2': 80.0, 'FeO': 18.0, 'Fe2O3': 2.0},
        fO2_log=-5.0,
    )

    assert result.solved_fO2_log == pytest.approx(-5.0, abs=1.0e-3)
    assert result.phases_present == ('Liquid', 'Spinel')
    assert result.phase_universe_size == 2
    assert result.fO2_solve_count > 1
    initial_fe_moles = 18.0 / 71.8444 + 2.0 * 2.0 / 159.6882
    assert result.liquid_composition_wt_pct['SiO2'] == 80.0
    assert (
        result.liquid_composition_wt_pct['FeO'] / 71.8444
        + 2.0 * result.liquid_composition_wt_pct['Fe2O3'] / 159.6882
        == pytest.approx(initial_fe_moles)
    )


def test_thermoengine_imposed_fo2_seeds_feo_only_bulk_with_positive_kress91(
    monkeypatch,
):
    fractions = []

    class FakeModel:
        def __init__(self):
            self.bulk_wt = {}

        def set_bulk_composition(self, bulk_wt):
            self.bulk_wt = dict(bulk_wt)

        def equilibrate_tp(self, temperature_C, pressure_mpa, *, initialize):
            return [('success', temperature_C, pressure_mpa, self)]

    class FakeEquilibrate:
        def MELTSmodel(self, *, version):
            return FakeModel()

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._equilibrate = FakeEquilibrate()
    monkeypatch.setattr(
        transport,
        '_new_melts_model',
        lambda: transport._equilibrate.MELTSmodel(
            version=transport._melts_version),
    )

    def echo(model, _root, **_kwargs):
        feo = model.bulk_wt['FeO'] / 71.8444
        fe2o3 = model.bulk_wt['Fe2O3'] / 159.6882
        fraction = 2.0 * fe2o3 / (feo + 2.0 * fe2o3)
        fractions.append(fraction)
        return -10.0 + 10.0 * fraction

    monkeypatch.setattr(transport, '_echo_log_fO2', echo)
    monkeypatch.setattr(
        'simulator.fe_redox.kress91_split',
        lambda **_kwargs: {'fe3': 0.2},
    )

    _model, _result, solved, _count = transport._solve_imposed_fO2(
        temperature_C=1200.0,
        pressure_bar=1.0,
        pressure_mpa=0.1,
        bulk_wt={'SiO2': 82.0, 'FeO': 18.0, 'Fe2O3': 0.0},
        target_fO2_log=-8.0,
    )

    assert fractions[0] == pytest.approx(0.2)
    assert fractions[0] > 0.0
    assert solved == pytest.approx(-8.0)


def test_thermoengine_fe_free_intrinsic_solve_keeps_activities_with_typed_none(
    monkeypatch,
):
    class FakeMelts:
        def get_oxide_names(self):
            return ('SiO2', 'Al2O3')

        def get_phase_names(self):
            return ('Liquid',)

        def set_bulk_composition(self, bulk_wt):
            self.bulk_wt = dict(bulk_wt)

        def equilibrate_tp(self, temperature_C, pressure_mpa, *, initialize):
            assert initialize is True
            return [('success', temperature_C, pressure_mpa, self)]

        def get_list_of_phases_in_assemblage(self, root):
            assert root is self
            return ('Liquid',)

        def get_mass_of_phase(self, root, phase):
            assert root is self
            assert phase == 'Liquid'
            return 1000.0

        def get_composition_of_phase(self, root, phase, basis):
            assert root is self
            assert phase == 'Liquid'
            if basis == 'oxide_wt':
                return dict(self.bulk_wt)
            assert basis == 'component'
            return {'SiO2': 0.7, 'Al2O3': 0.3}

        def get_property_of_phase(self, root, phase, property_name):
            assert root is self
            assert phase == 'Liquid'
            return 3.0 if property_name == 'Density' else 1.0

        def get_dictionary_of_affinities(self, root, sort=False):
            assert root is self
            assert sort is False
            return {}

    melts = FakeMelts()
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._equilibrate = object()
    transport._liq_phase = object()
    transport._database = object()
    transport._chem = types.SimpleNamespace(
        OXIDE_ORDER=('SiO2', 'Al2O3', 'FeO', 'Fe2O3')
    )
    monkeypatch.setattr(transport, '_new_melts_model', lambda: melts)
    monkeypatch.setattr(transport, '_clear_operation_palette', lambda: None)
    monkeypatch.setattr(
        transport,
        '_chemical_potentials_for_phase',
        lambda *_args, **_kwargs: {'SiO2': -1000.0},
    )
    monkeypatch.setattr(
        transport,
        '_activities_from_chemical_potentials',
        lambda **_kwargs: {'SiO2': 0.4},
    )

    result = transport._equilibrate_in_process(
        temperature_C=1400.0,
        pressure_bar=1.0,
        comp_wt={'SiO2': 70.0, 'Al2O3': 30.0},
        fO2_log=None,
    )

    assert result.solved_fO2_log is None
    assert result.solved_fO2_reason == 'undefined_zero_ferric_liquid'
    assert result.activity_coefficients == {'SiO2': 0.4}
    assert result.phases_present == ('Liquid',)


def test_thermoengine_backend_keeps_fe_free_activity_payload_when_fo2_undefined():
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'

    class FakeTransport:
        def equilibrate(self, **kwargs):
            assert kwargs['fO2_log'] is None
            assert kwargs['comp_wt']['FeO'] == 0.0
            assert kwargs['comp_wt']['Fe2O3'] == 0.0
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={'SiO2': 70.0, 'Al2O3': 30.0},
                activity_coefficients={'SiO2': 0.4},
                solved_fO2_log=None,
                solved_fO2_reason='undefined_zero_ferric_liquid',
            )

        def close(self):
            return None

    backend._thermoengine_transport = FakeTransport()

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg={'SiO2': 0.7, 'Al2O3': 0.3},
        fO2_log=None,
        pressure_bar=1.0,
    )

    assert result.status == 'ok'
    assert result.fO2_log is None
    assert result.activity_coefficients == {'SiO2': 0.4}
    assert result.diagnostics['solved_fO2_reason'] == (
        'undefined_zero_ferric_liquid'
    )
    assert result.diagnostics['fO2_transport'] == (
        'thermoengine_intrinsic_undefined'
    )
    assert result.diagnostics['vapor_pressure_backend_status'] == 'refused'
    assert result.diagnostics['vapor_pressure_backend_status_reason'] == (
        'undefined_fO2'
    )


def test_thermoengine_backend_rejects_untyped_missing_intrinsic_fo2():
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'

    class FakeTransport:
        def equilibrate(self, **kwargs):
            assert kwargs['fO2_log'] is None
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={'SiO2': 100.0},
                activity_coefficients={'SiO2': 0.4},
                solved_fO2_log=None,
                solved_fO2_reason=None,
            )

        def close(self):
            raise AssertionError(
                'omitted fO2 must not close the transport handle'
            )

    transport = FakeTransport()
    backend._thermoengine_transport = transport

    with pytest.raises(
        ThermoEngineFO2OmittedError,
        match='omitted solved fO2 without a typed proven-undefined reason',
    ):
        backend.equilibrate(
            temperature_C=1400.0,
            composition_kg={'SiO2': 0.7, 'Al2O3': 0.3},
            fO2_log=None,
            pressure_bar=1.0,
        )
    assert backend._thermoengine_transport is transport
    assert backend.is_available() is True
    assert backend.transport_close_count() == 0


def test_thermoengine_pinned_fo2_request_on_fe_free_composition_still_refuses():
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )

    with pytest.raises(
        ValueError,
        match='cannot impose absolute fO2 without FeO/Fe2O3',
    ):
        transport._solve_imposed_fO2(
            temperature_C=1400.0,
            pressure_bar=1.0,
            pressure_mpa=0.1,
            bulk_wt={'SiO2': 70.0, 'Al2O3': 30.0},
            target_fO2_log=-8.0,
        )


def test_thermoengine_echo_clamps_roundoff_negative_fe2o3_to_zero_limit():
    class FakeMelts:
        def get_list_of_phases_in_assemblage(self, _root):
            return ('Liquid',)

        def get_composition_of_phase(self, _root, _phase, _basis):
            return {'SiO2': 83.0, 'FeO': 17.0, 'Fe2O3': -3.1e-14}

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._database = object()
    transport._chem = types.SimpleNamespace(
        OXIDE_ORDER=('SiO2', 'FeO', 'Fe2O3')
    )

    with pytest.raises(ValueError, match='zero-ferric limiting state'):
        transport._echo_log_fO2(
            FakeMelts(), object(), temperature_C=1600.0, pressure_bar=1.0
        )


def test_thermoengine_echo_rejects_negative_fe2o3_beyond_roundoff_tolerance():
    class FakeMelts:
        def get_list_of_phases_in_assemblage(self, _root):
            return ('Liquid',)

        def get_composition_of_phase(self, _root, _phase, _basis):
            return {'SiO2': 83.0, 'FeO': 17.0, 'Fe2O3': -2.0e-12}

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._database = object()
    transport._chem = types.SimpleNamespace(
        OXIDE_ORDER=('SiO2', 'FeO', 'Fe2O3')
    )

    with pytest.raises(ValueError, match='physically negative beyond'):
        transport._echo_log_fO2(
            FakeMelts(), object(), temperature_C=1600.0, pressure_bar=1.0
        )


def test_thermoengine_imposed_fo2_fails_loud_on_buffered_region(monkeypatch):
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._equilibrate = object()

    samples = iter((-10.0, -10.0, -4.0))
    monkeypatch.setattr(
        transport,
        '_echo_log_fO2',
        lambda *_args, **_kwargs: next(samples),
    )

    class FakeModel:
        def set_bulk_composition(self, _bulk):
            pass

        def equilibrate_tp(self, temperature_C, pressure_mpa, *, initialize):
            return [('success', temperature_C, pressure_mpa, self)]

    class FakeEquilibrate:
        def MELTSmodel(self, *, version):
            return FakeModel()

    transport._equilibrate = FakeEquilibrate()
    monkeypatch.setattr(
        transport,
        '_new_melts_model',
        lambda: transport._equilibrate.MELTSmodel(
            version=transport._melts_version),
    )
    with pytest.raises(ValueError, match='non-monotonic/buffered fO2 region'):
        transport._solve_imposed_fO2(
            temperature_C=1200.0,
            pressure_bar=1.0,
            pressure_mpa=0.1,
            bulk_wt={'FeO': 18.0, 'Fe2O3': 2.0},
            target_fO2_log=-8.0,
        )


def test_thermoengine_imposed_fo2_rejects_nonmonotonic_samples():
    with pytest.raises(ValueError, match='non-monotonic/buffered fO2 region'):
        ThermoEngineTransport._validate_fO2_order((
            (0.1, -9.0, None, None),
            (0.5, -8.0, None, None),
            (0.9, -8.5, None, None),
        ))


def test_thermoengine_imposed_fo2_rejects_narrow_target_plateau(monkeypatch):
    class FakeModel:
        def __init__(self):
            self.bulk_wt = {}

        def set_bulk_composition(self, bulk_wt):
            self.bulk_wt = dict(bulk_wt)

        def equilibrate_tp(self, temperature_C, pressure_mpa, *, initialize):
            return [('success', temperature_C, pressure_mpa, self)]

    class FakeEquilibrate:
        def MELTSmodel(self, *, version):
            return FakeModel()

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._equilibrate = FakeEquilibrate()
    monkeypatch.setattr(
        transport,
        '_new_melts_model',
        lambda: transport._equilibrate.MELTSmodel(
            version=transport._melts_version),
    )

    def echo(model, _root, **_kwargs):
        feo = model.bulk_wt['FeO'] / 71.8444
        fe2o3 = model.bulk_wt['Fe2O3'] / 159.6882
        fraction = 2.0 * fe2o3 / (feo + 2.0 * fe2o3)
        if 0.49 <= fraction <= 0.51:
            return -5.0
        return -10.0 + 10.0 * fraction

    monkeypatch.setattr(transport, '_echo_log_fO2', echo)

    with pytest.raises(ValueError, match='non-monotonic/buffered fO2 region'):
        transport._solve_imposed_fO2(
            temperature_C=1200.0,
            pressure_bar=1.0,
            pressure_mpa=0.1,
            bulk_wt={'FeO': 18.0, 'Fe2O3': 2.0},
            target_fO2_log=-5.0,
        )


def test_thermoengine_transport_equilibrates_live_when_installed():
    backend = ThermoEngineBackend()
    try:
        available = backend.initialize({})
    except ImportError as exc:
        pytest.skip(f'ThermoEngine transport unavailable: {exc}')
    if not available:
        pytest.skip('ThermoEngine transport unavailable')

    comp_wt = backend._normalize_composition_to_melts_basis({
            'SiO2': 490.0,
            'TiO2': 15.0,
            'Al2O3': 140.0,
            'FeO': 100.0,
            'Fe2O3': 10.0,
            'MgO': 90.0,
            'CaO': 110.0,
            'Na2O': 25.0,
            'K2O': 8.0,
            'Cr2O3': 2.0,
            'MnO': 2.0,
            'P2O5': 3.0,
    })
    result = backend._equilibrate_thermoengine(
        1400.0, comp_wt, -9.0, 1.0,
    )

    assert result.status == 'ok'
    assert backend._mode == 'thermoengine'
    assert result.ledger_transition is None
    assert result.phases_present
    assert result.phase_masses_kg
    assert 0.0 <= result.liquid_fraction <= 1.0
    assert result.activity_coefficients
    assert 'SiO2' in result.activity_coefficients
    assert result.activity_coefficients['SiO2'] > 0.0
    assert result.fe_redox_split['FeO_wt_pct'] > 0.0
    assert result.fe_redox_split['Fe2O3_wt_pct'] > 0.0
    assert result.phase_compositions
    assert result.phase_thermo
    assert result.chem_potentials
    assert result.phase_affinities


def test_thermoengine_live_fo2_near_spinel_boundary_is_unique_or_fails_loud():
    backend = ThermoEngineBackend()
    try:
        available = backend.initialize({
            'thermoengine_equilibrate_timeout_s': 90.0,
            'thermoengine_health_timeout_s': 30.0,
        })
    except ImportError as exc:
        pytest.skip(f'ThermoEngine transport unavailable: {exc}')
    if not available:
        pytest.skip('ThermoEngine transport unavailable')

    composition_kg = {
        'SiO2': 490.0,
        'TiO2': 15.0,
        'Al2O3': 140.0,
        'FeO': 100.0,
        'Fe2O3': 10.0,
        'MgO': 90.0,
        'CaO': 110.0,
        'Na2O': 25.0,
        'K2O': 8.0,
        'Cr2O3': 2.0,
        'MnO': 2.0,
        'P2O5': 3.0,
    }
    intrinsic = backend.equilibrate(
        temperature_C=1200.0,
        composition_kg=composition_kg,
        pressure_bar=1.0,
    )
    assert any(
        token in phase.lower()
        for phase in intrinsic.phases_present
        for token in ('spinel', 'magnetite')
    ), intrinsic.phases_present
    target_fO2_log = intrinsic.fO2_log + 0.01

    try:
        imposed = backend.equilibrate(
            temperature_C=1200.0,
            composition_kg=composition_kg,
            fO2_log=target_fO2_log,
            pressure_bar=1.0,
        )
    except (RuntimeError, ValueError) as exc:
        assert 'non-monotonic/buffered fO2 region' in str(exc)
        return

    assert imposed.fO2_log == pytest.approx(target_fO2_log, abs=1.0e-3)
    assert imposed.diagnostics['thermoengine_fO2_solve_count'] >= 3
    assert imposed.phase_masses_kg


def _thermoengine_dependency_is_missing(cause):
    if isinstance(cause, (ModuleNotFoundError, FileNotFoundError)):
        return True
    detail = str(cause).lower()
    return any(signature in detail for signature in (
        'no module named',
        'cannot import name',
        'no such file or directory',
        'cannot open shared object file',
        'library not loaded',
        'image not found',
        'dlopen',
    ))


def _initialize_thermoengine_for_parity():
    thermo = ThermoEngineBackend()
    try:
        thermo_ok = thermo.initialize({})
    except ImportError as exc:
        if _thermoengine_dependency_is_missing(exc.__cause__):
            pytest.skip(f'ThermoEngine transport unavailable: {exc}')
        raise
    if not thermo_ok:
        pytest.skip('ThermoEngine transport unavailable')
    return thermo


@pytest.mark.parametrize(
    ('cause', 'expected'),
    [
        (ModuleNotFoundError("No module named 'thermoengine'"), True),
        (FileNotFoundError('missing ThermoEngine binary'), True),
        (RuntimeError('absolute fO2 root solve failed'), False),
        (TimeoutError('smoke equilibrium timed out after 8.0s'), False),
    ],
)
def test_thermoengine_parity_skip_requires_missing_dependency(
    monkeypatch, cause, expected,
):
    class ExpectedParitySkip(Exception):
        pass

    def fail_initialize(_backend, _config):
        raise ImportError('ThermoEngine initialization failed') from cause

    def raise_expected_skip(reason):
        raise ExpectedParitySkip(reason)

    monkeypatch.setattr(ThermoEngineBackend, 'initialize', fail_initialize)
    monkeypatch.setattr(pytest, 'skip', raise_expected_skip)

    expected_exception = ExpectedParitySkip if expected else ImportError
    with pytest.raises(expected_exception):
        _initialize_thermoengine_for_parity()


def test_thermoengine_absolute_fo2_shadow_parity_against_subprocess_when_available():
    thermo = _initialize_thermoengine_for_parity()

    subprocess_backend = AlphaMELTSBackend()
    try:
        subprocess_ok = subprocess_backend.initialize({'mode': 'subprocess'})
    except ImportError as exc:
        pytest.skip(f'AlphaMELTS subprocess transport unavailable: {exc}')
    if not subprocess_ok:
        pytest.skip('AlphaMELTS subprocess transport unavailable')

    composition_kg = {
        'SiO2': 490.0,
        'TiO2': 15.0,
        'Al2O3': 140.0,
        'FeO': 100.0,
        'Fe2O3': 10.0,
        'MgO': 90.0,
        'CaO': 110.0,
        'Na2O': 25.0,
        'K2O': 8.0,
        'Cr2O3': 2.0,
        'MnO': 2.0,
        'P2O5': 3.0,
    }
    target_fO2_log = -9.0
    thermo_result = thermo.equilibrate(
        temperature_C=1200.0,
        composition_kg=composition_kg,
        fO2_log=target_fO2_log,
        pressure_bar=1.0,
    )
    subprocess_result = subprocess_backend.equilibrate(
        temperature_C=1200.0,
        composition_kg=composition_kg,
        fO2_log=target_fO2_log,
        pressure_bar=1.0,
        # Explicit mode: the live parity comparison is an isothermal
        # equilibrate; without this the no-mode contract error fires
        # before parity is ever compared.
        subprocess_run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
    )
    if not subprocess_result.phase_masses_kg:
        pytest.skip('AlphaMELTS subprocess did not report modal phase masses')

    thermo_solved_fO2_log = thermo_result.diagnostics['solved_fO2_log']
    subprocess_solved_fO2_log = (
        subprocess_result.diagnostics['engine_reported_fO2_log']
    )
    assert thermo_solved_fO2_log == pytest.approx(
        target_fO2_log, abs=1.0e-3,
    )
    assert subprocess_solved_fO2_log == pytest.approx(
        target_fO2_log, abs=1.0e-3,
    )
    assert thermo_solved_fO2_log == pytest.approx(
        subprocess_solved_fO2_log, abs=1.0e-3,
    )

    def canonical_modes(result):
        return {
            'phase_masses_kg': {
                str(phase).lower(): mass
                for phase, mass in result.phase_masses_kg.items()
            },
        }

    report = MAGEMinParityComparator().compare(
        canonical_modes(thermo_result),
        canonical_modes(subprocess_result),
    )
    # Historical cross-transport baseline: the subprocess reports only a
    # small extra olivine mode. Keep a quantitative modal anchor instead of
    # accepting any warning as success.
    assert report.mode_pct_max_delta is not None
    assert report.mode_pct_max_delta <= 3.0, report.warnings
    assert report.phases_only_in_authoritative == ()
    assert report.phases_only_in_shadow == ('olivine',)


def test_activities_times_antoine_computes_activity_times_ppure_from_yaml():
    backend = AlphaMELTSBackend()

    pressures = backend._activities_times_antoine(
        1600.0,
        {'Na': 2.0, 'K': 1.0, 'unknown': 10.0},
        {'SiO2': 100.0},
        pO2_bar=1e-9,
    )
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    table = vapor_pressure_legacy_view(_load_data('vapor_pressures.yaml'))['metals']
    # 2026-08-08 t-383: Na's runtime Antoine is the L&H liquid-NaO0.5
    # standard-reaction reference (fit_target=standard_reaction_term), so the
    # legacy bridge evaluates activity^1 x P_ref(T) x (pO2/pO2_ref)^-0.25 —
    # the coherent-pair algebra — not the pure-component sidecar x activity
    # this test previously pinned (they coincided only under the retired
    # pseudo/backsolve row). SIGN/unit check: P_ref(1873.15 K)=1.739e4 Pa,
    # x2 activity, x(1e-9)^-0.25=10^2.25 => ~6.19e6 Pa.
    na_row = table['Na']
    p_reference_na = float.fromhex("0x1.0fc0c6cbb52d4p+14")
    expected_na = (
        2.0
        * p_reference_na
        * (1e-9 / float(na_row.get('pO2_reference_bar', 1.0) or 1.0))
        ** float(na_row['pO2_exponent'])
    )

    assert set(pressures) == {'Na', 'K'}
    assert pressures['Na'].hex() == '0x1.798a909525fabp+22'
    assert pressures['K'].hex() == '0x1.e0a0e8f4fbaebp+23'
    assert pressures['Na'] == pytest.approx(expected_na)
    assert pressures['K'] > 0.0


def test_activities_times_antoine_maps_thermoengine_liquid_activity_keys():
    backend = AlphaMELTSBackend()
    activities = {
        'Al2O3': 0.0218,
        'Ca3(PO4)2': 0.001,
        'CaSiO3': 0.124,
        'CoSi0.5O2': 0.001,
        'Fe2O3': 0.01,
        'Fe2SiO4': 0.139,
        'H2O': 0.001,
        'KAlSiO4': 0.00229,
        'Mg2SiO4': 0.0676,
        'MgCr2O4': 0.00584,
        'MnSi0.5O2': 0.00371,
        'Na2SiO3': 9.57e-5,
        'NiSi0.5O2': 0.001,
        'SiO2': 0.443,
        'TiO2': 0.0253,
    }
    comp_wt = {
        'SiO2': 45.0,
        'TiO2': 1.0,
        'Al2O3': 15.0,
        'FeO': 15.0,
        'MgO': 10.0,
        'CaO': 10.0,
        'Na2O': 1.0,
        'K2O': 0.5,
        'Cr2O3': 0.3,
        'MnO': 0.2,
    }
    pressures = backend._activities_times_antoine(
        1600.0,
        activities,
        comp_wt,
        pO2_bar=1e-9,
        use_melt_activity_ladder=True,
    )

    required = {
        'Na', 'K', 'Mg', 'Fe', 'Ca', 'Al', 'Si', 'Ti',
        'Cr', 'Mn', 'SiO',
    }
    # Composite CrO2 is evaluated by the canonical vapour-rail catalog; this
    # legacy AlphaMELTS bridge covers only its original Antoine/activity surface.
    assert required == set(pressures)
    assert all(pressures[species] > 0.0 for species in required)
    assert pressures['Na'] > 0.0
    assert pressures['K'] > 0.0
    from simulator.chemistry.ellingham_graph import effective_equilibrium_pressure_Pa

    from simulator.chemistry.melt_activity import melt_oxide_activity

    # wt% are relative masses, so division by each oxide molar mass gives
    # mole amounts up to a shared scale; normalization inside the activity
    # resolver cancels that scale. Units: mole fraction and activity are
    # dimensionless. The pure MgO limit gives x=1 and a->1 through the owner's
    # endmember-continuity shell.
    account_mol = {
        oxide: wt_pct / resolve_species_formula(oxide).molar_mass_kg_per_mol()
        for oxide, wt_pct in comp_wt.items()
    }
    expected_mgo_activity = melt_oxide_activity("MgO", account_mol).activity
    assert pressures['Mg'] == effective_equilibrium_pressure_Pa(
        'Mg', 1600.0 + 273.15, 1e-9,
        a_oxide=expected_mgo_activity,
        vapor_pressure_data=backend._vapor_pressure_catalog_payload,
    )
    expected_feo = melt_oxide_activity("FeO", account_mol)
    assert expected_feo is not None
    assert backend._antoine_activity_source_notices["Fe"] == {
        "rung": "ideal_mixing",
        "source": "ideal",
        "x": expected_feo.x_single_cation,
        "reason": "alphaMELTS supplied no oxide-component activity",
        "warning": expected_feo.warning,
    }
    assert pressures['SiO'].hex() == '0x1.3edd07a85de8dp+0'
    for species in ('Na', 'K', 'Cr', 'Mn', 'Mg', 'Fe'):
        assert backend._activity_for_vapor_species(species, activities) is None
    assert backend._antoine_precursor_species_missing_activity(
        comp_wt,
        backend._load_vapor_pressure_table(),
        activities,
        use_melt_activity_ladder=True,
    ) == []


def test_endmember_projection_never_sums_multiple_activity_carriers():
    backend = AlphaMELTSBackend()
    assert backend._activity_for_vapor_species(
        'Mg',
        {'Mg2SiO4': 0.1, 'MgCr2O4': 0.2},
    ) is None
    assert backend._activity_for_vapor_species(
        'Na',
        {'Na2SiO3': 0.1, 'NaAlSiO4': 0.2},
    ) is None


def test_thermoengine_missing_activity_is_typed_vapor_refusal_not_raise():
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    backend._vaporock_available = False

    class FakeTransport:
        def equilibrate(self, **_kwargs):
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={'SiO2': 70.0, 'Na2O': 30.0},
                activity_coefficients={'SiO2': 0.4},
                solved_fO2_log=-9.0,
                phase_universe_size=54,
            )

    backend._thermoengine_transport = FakeTransport()
    result = backend.equilibrate(
        temperature_C=1600.0,
        composition_kg={'SiO2': 0.7, 'Na2O': 0.3},
        fO2_log=-9.0,
        pressure_bar=1e-3,
    )

    assert result.status == 'ok'
    assert result.vapor_pressures_Pa == {}
    assert result.diagnostics['vapor_pressure_backend_status'] == 'refused'
    refusal = result.diagnostics['vapor_pressure_refusal']
    assert refusal == {
        'status': 'refused',
        'reason': 'missing_melt_activity',
        'missing_precursor_species': ['Na'],
        'context': 'ThermoEngine VapoRock fallback unavailable',
    }
    assert isinstance(
        backend._activities_times_antoine_or_fail(
            1600.0,
            {'SiO2': 0.4},
            {'SiO2': 70.0, 'Na2O': 30.0},
            # 2026-08-05 MC-4 wave 1B: Si now carries a standard-reaction
            # model with a pO2 exponent, making pO2_bar a required input of
            # this helper (the raise on absence is the fail-loud caller-bug
            # guard; production callers thread it per the b-139 fix).
            pO2_bar=1.0e-9,
            context='test missing activity',
        ),
        VaporPressureActivityRefusal,
    )


def test_activities_times_antoine_returns_empty_without_species_activity():
    backend = AlphaMELTSBackend()

    assert backend._activities_times_antoine(
        1600.0,
        {},
        {'Na2O': 100.0},
    ) == {}


def test_activities_times_antoine_typed_refusal_for_missing_po2():
    backend = AlphaMELTSBackend()
    backend._vapor_pressure_table = {
        'K': {
            'parent_oxide': 'K2O',
            'fit_target': 'standard_reaction_term',
            'oxide_activity_exponent': 1.0,
            'pO2_exponent': -0.25,
            'pO2_reference_bar': 1.0,
            'antoine': {'A': 5.0, 'B': 0.0, 'C': 0.0},
        },
    }

    refusal = backend._activities_times_antoine(
        1600.0,
        {'K2O': 0.5},
        {'K2O': 1.0},
    )

    assert isinstance(refusal, VaporPressureActivityRefusal)
    assert refusal.missing_precursor_species == ('K',)
    assert refusal.reason == 'missing_input'


def test_activities_times_antoine_warns_once_for_pseudo_curvefit():
    backend = AlphaMELTSBackend()
    backend._vapor_pressure_table = {
        'K': {
            'fit_target': 'pseudo_psat_backsolved_from_vaporock',
            'residual_dex': 1.4,
            'confidence_tier': 'low',
            'antoine': {'A': 5.0, 'B': 0.0, 'C': 0.0},
        },
    }

    with pytest.warns(
        HighUncertaintyVaporPressureFallbackWarning,
        match=(
            'HIGH-UNCERTAINTY WARNING: K vapor pressure uses a backsolved '
            'VapoRock fallback \\(curve-fit\\), NOT first-principles; '
            'residual_dex=1.4; confidence_tier=low; '
            'builtin provider emits a VapoRock-derived curve-fit; '
            'VapoRock runtime is diagnostic-only'
        ),
    ):
        first = backend._activities_times_antoine(
            1600.0,
            {'K2O': 0.5},
            {'K2O': 1.0},
        )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        second = backend._activities_times_antoine(
            1600.0,
            {'K2O': 0.5},
            {'K2O': 1.0},
        )

    assert caught == []
    assert first == second
    assert first['K'] == pytest.approx(5.0e4)
    assert backend._antoine_vapor_pressure_source_by_species(
        'alphamelts_python_api',
        first,
    ) == {'K': 'alphamelts_python_api:backsolved_vaporock_curve_fit'}


def test_activities_times_antoine_uncertified_pure_component_is_silent():
    backend = AlphaMELTSBackend()
    backend._vapor_pressure_table = {
        'K': {
            'fit_target': 'pure_component_psat',
            'residual_dex': 0.01,
            'confidence_tier': 'high',
            'antoine': {'A': 4.0, 'B': 0.0, 'C': 0.0},
        },
    }

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        pressures = backend._activities_times_antoine(
            1600.0,
            {'K2O': 0.5},
            {'K2O': 1.0},
        )

    assert caught == []
    assert pressures == {'K': pytest.approx(5.0e3)}
    assert backend._antoine_vapor_pressure_source_by_species(
        'alphamelts_python_api',
        pressures,
    ) == {'K': 'alphamelts_python_api:legacy_pure_component_estimate'}


def test_real_vaporock_path_does_not_warn_for_pseudo_fallback_rows():
    class RealVapoRock:
        def is_available(self):
            return True

        def equilibrate(self, **_kwargs):
            return EquilibriumResult(
                status='ok',
                liquid_fraction=1.0,
                vapor_pressures_Pa={'K': 12.0},
                warnings=[],
            )

    backend = AlphaMELTSBackend()
    backend._vaporock_helper = RealVapoRock()
    backend._vapor_pressure_table = {
        'K': {
            'fit_target': 'pseudo_psat_backsolved_from_vaporock',
            'residual_dex': 1.4,
            'confidence_tier': 'low',
            'antoine': {'A': 5.0, 'B': 0.0, 'C': 0.0},
        },
    }

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        pressures, source = backend._vapor_pressures_via_vaporock_or_antoine(
            T_C=1600.0,
            solved_melt_wt_pct={'K2O': 1.0},
            liquid_fraction=1.0,
            fO2_log=-9.0,
            pressure_bar=1.0,
            activities={'K2O': 0.5},
        )

    assert caught == []
    assert pressures == {'K': 12.0}
    assert source == 'vaporock'


def test_vaporock_empty_antoine_fallback_uses_activity_ladder_with_notices():
    class EmptyVapoRock:
        def is_available(self):
            return True

        def equilibrate(self, **_kwargs):
            return EquilibriumResult(
                status='not_converged',
                vapor_pressures_Pa={},
                warnings=['forced empty VapoRock result'],
            )

    backend = AlphaMELTSBackend()
    backend._vaporock_helper = EmptyVapoRock()

    with pytest.warns(UserWarning, match='using activity x Antoine fallback rows'):
        pressures, source_by_species = (
            backend._vapor_pressures_via_vaporock_or_antoine(
                T_C=1600.0,
                solved_melt_wt_pct={'SiO2': 95.0, 'Na2O': 5.0},
                liquid_fraction=1.0,
                fO2_log=-9.0,
                pressure_bar=1.0,
                activities={},
            )
        )

    assert set(pressures) == {'Na', 'Si', 'SiO'}
    assert all(
        math.isfinite(value) and value > 0.0
        for value in pressures.values()
    )
    assert isinstance(source_by_species, dict)
    assert set(source_by_species) == set(pressures)
    activity_sources = backend._antoine_activity_source_notices
    assert set(pressures) <= set(activity_sources)
    assert all(
        {'rung', 'source', 'reason'} <= set(activity_sources[species])
        for species in pressures
    )


def test_vaporock_empty_volatile_free_melt_returns_physical_zero():
    class EmptyVapoRock:
        def is_available(self):
            return True

        def equilibrate(self, **_kwargs):
            return EquilibriumResult(
                status='not_converged',
                vapor_pressures_Pa={},
                warnings=['forced empty VapoRock result'],
            )

    backend = AlphaMELTSBackend()
    backend._vaporock_helper = EmptyVapoRock()

    with pytest.warns(UserWarning, match='using activity x Antoine fallback rows'):
        pressures, source = backend._vapor_pressures_via_vaporock_or_antoine(
            T_C=1600.0,
            solved_melt_wt_pct={'P2O5': 100.0},
            liquid_fraction=1.0,
            fO2_log=-9.0,
            pressure_bar=1.0,
            activities={},
        )

    assert pressures == {}
    assert source == 'no_volatile_species'


def test_decompression_path_calls_verified_petthermotools_api():
    backend = AlphaMELTSBackend()
    calls = []

    def fake_decompression(operation, *, kwargs):
        assert operation == 'isothermal_decompression'
        calls.append(kwargs)
        return {
            0: {
                'Conditions': {
                    'mass': 100.0,
                    'P_bar': 1000.0,
                    'fO2_log': -10.5,
                },
                'liquid1': {'SiO2': 50.0},
                'liquid1_prop': {'mass': 100.0},
            },
            1: {
                'Conditions': {
                    'mass': 100.0,
                    'P_bar': 1.0,
                    'fO2_log': -10.5,
                },
                'liquid1': {'SiO2': 49.0},
                'liquid1_prop': {'mass': 95.0},
                'olivine1': {'SiO2': 40.0},
                'olivine1_prop': {'mass': 5.0},
            },
        }

    _select_python_api_for_test(backend)
    backend._pet_module = types.SimpleNamespace(
        isothermal_decompression=object())
    backend._run_petthermotools_isolated = fake_decompression
    backend._pet_payload_preloaded = True
    backend._pet_melts = object()
    backend._redox_buffer = 'QFM'
    backend._fo2_offset = -1.5

    results = backend.decompression_path(
        1200.0,
        1000.0,
        1.0,
        100.0,
        composition_kg={
            'SiO2': 50.0,
            'Al2O3': 15.0,
            'FeO': 10.0,
            'MgO': 10.0,
            'CaO': 10.0,
            'Na2O': 5.0,
        },
    )

    assert len(results) == 2
    assert calls[0]['T_C'] == 1200.0
    assert calls[0]['P_start_bar'] == 1000.0
    assert calls[0]['P_end_bar'] == 1.0
    assert calls[0]['dp_bar'] == 100.0
    assert calls[0]['fO2_buffer'] == 'QFM'
    assert calls[0]['fO2_offset'] == -1.5
    assert calls[0]['bulk']['FeOt_Liq'] == pytest.approx(10.0)
    assert [result.pressure_bar for result in results] == [1000.0, 1.0]
    assert [result.fO2_log for result in results] == [-10.5, -10.5]


def test_decompression_timeout_marks_python_backend_unavailable():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._pet_module = types.SimpleNamespace(
        isothermal_decompression=object()
    )
    backend._pet_payload_preloaded = True
    backend._pet_melts = object()

    def raise_timeout(*_args, **_kwargs):
        raise AlphaMELTSSubprocessContractError('timed out')

    backend._run_petthermotools_isolated = raise_timeout

    with pytest.raises(AlphaMELTSSubprocessContractError):
        backend.decompression_path(
            1200.0,
            1000.0,
            1.0,
            100.0,
            composition_kg=_melts_domain_composition(),
        )

    assert backend.is_available() is False


def test_alphamelts_stdout_parser_solid_only_reports_zero_liquid_fraction():
    backend = AlphaMELTSBackend()
    output = """
<> Stable solid assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1100.000000 (C)
olivine: 90.3451 g, composition (Ca0.01Mg0.80Fe''0.20Mn0.00Co0.00Ni0.00)2SiO4
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1100.0,
        total_input_kg=1000.0,
        system_output=_system_main_fixture(
            temperature_C=1100.0,
            system_mass_g=90.3451,
        ),
    )

    assert result.liquid_fraction == pytest.approx(0.0)
    assert result.phases_present == ["olivine"]
    assert "liquid" not in result.phases_present
    assert result.status == "ok"


def test_alphamelts_stdout_parser_reports_liquid_fraction_without_ledger_transition():
    backend = AlphaMELTSBackend()
    output = """
<> Stable liquid solid assemblage achieved.
<> Found the liquidus at T = 1220.31 (C).
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1200.000000 (C)
liquid:    SiO2 TiO2 Al2O3 Fe2O3 Cr2O3   FeO  MnO  MgO  NiO  CoO   CaO Na2O  K2O P2O5  H2O
90.3451 g 46.49 2.21 16.60  0.00  0.00 11.71 0.00 7.54 0.00 0.00 11.02 3.32 1.11 0.00 0.00
Activity of H2O = 0  Melt fraction = 0.921889
olivine: 7.654887 g, composition (Ca0.01Mg0.80Fe''0.20Mn0.00Co0.00Ni0.00)2SiO4
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1200.0,
        total_input_kg=1000.0,
        system_output=_system_main_fixture(
            temperature_C=1200.0,
            system_mass_g=97.999987,
        ),
    )

    assert result.liquid_fraction == pytest.approx(0.921889)
    assert result.liquid_composition_wt_pct["SiO2"] == pytest.approx(46.49)
    assert result.phases_present == ["liquid", "olivine"]
    assert sum(result.phase_masses_kg.values()) == pytest.approx(1000.0)
    assert (
        result.phase_masses_kg['liquid']
        / sum(result.phase_masses_kg.values())
    ) == pytest.approx(result.liquid_fraction)
    assert result.warnings == ["AlphaMELTS liquidus_C=1220.310"]
    assert result.ledger_transition is None
    assert result.status == 'ok'


def test_alphamelts_stdout_parser_accepts_parseable_rows_without_stable_banner():
    backend = AlphaMELTSBackend()
    output = """
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1200.000000 (C)
liquid:    SiO2 TiO2 Al2O3 Fe2O3 Cr2O3   FeO  MnO  MgO  NiO  CoO   CaO Na2O  K2O P2O5  H2O
90.3451 g 46.49 2.21 16.60  0.00  0.00 11.71 0.00 7.54 0.00 0.00 11.02 3.32 1.11 0.00 0.00
Activity of H2O = 0  Melt fraction = 0.921889
olivine: 7.654887 g, composition (Ca0.01Mg0.80Fe''0.20Mn0.00Co0.00Ni0.00)2SiO4
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1200.0,
        total_input_kg=1000.0,
        system_output=_system_main_fixture(
            temperature_C=1200.0,
            system_mass_g=97.999987,
        ),
    )

    assert result.status == "ok"
    assert result.phases_present == ["liquid", "olivine"]
    assert result.liquid_fraction == pytest.approx(0.921889)
    assert result.warnings == [
        "AlphaMELTS stable assemblage banner absent; accepted parseable phase rows"
    ]


def test_alphamelts_stdout_parser_classifies_no_phase_convergence_failure():
    backend = AlphaMELTSBackend()
    output = """
<> Found the liquidus at T = 1249.41 (C).
...Checking saturation state of potential solids.
...Adding the solid phase olivine to the assemblage.
...Projecting equality constraints.
...Minimizing the thermodynamic potential.
...Quadratic convergence failure. Aborting.
Initial calculation failed (1.000000 bars, 1249.414062 C)!
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1249.414062,
        total_input_kg=1000.0,
    )

    assert result.status == "out_of_domain"
    assert result.temperature_C == pytest.approx(1249.414062)
    assert result.phases_present == []
    assert result.warnings == [
        "AlphaMELTS liquidus_C=1249.410",
        "AlphaMELTS subprocess reported convergence failure: "
        "Quadratic convergence failure. Aborting.",
    ]
    assert (
        result.diagnostics.get("backend_status_reason")
        == ALPHAMELTS_REASON_NO_CONVERGENCE
    )
    assert (
        result.diagnostics.get("backend_failure_reason_code")
        == ALPHAMELTS_REASON_NO_CONVERGENCE
    )
    assert result.diagnostics.get("backend_failure_category") == "out_of_domain"
    assert 'no convergence' in (
        result.diagnostics.get("backend_status_reason_message") or ''
    )


def test_alphamelts_stdout_parser_rejects_provisional_rows_after_abort():
    backend = AlphaMELTSBackend()
    output = """
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1200.000000 (C)
liquid: SiO2 Al2O3 FeO
80.0 g 60.0 20.0 20.0
olivine: 20.0 g, composition (Mg,Fe)2SiO4
...Quadratic convergence failure. Aborting.
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1200.0,
        total_input_kg=10.0,
    )

    assert result.status == 'out_of_domain'
    assert result.phases_present == []
    assert result.phase_masses_kg == {}
    assert (
        result.diagnostics['backend_status_reason']
        == ALPHAMELTS_REASON_NO_CONVERGENCE
    )


def test_alphamelts_subprocess_phase_masses_scale_to_physical_input_mass():
    backend = AlphaMELTSBackend()
    output = """
<> Stable phase assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1200.000000 (C)
liquid: SiO2 Al2O3 FeO
80.0 g 60.0 20.0 20.0
Melt fraction = 0.8
olivine: 20.0 g, composition (Mg,Fe)2SiO4
"""

    ten_kg = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1200.0,
        total_input_kg=10.0,
    )
    twenty_kg = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1200.0,
        total_input_kg=20.0,
    )

    assert sum(ten_kg.phase_masses_kg.values()) == pytest.approx(10.0)
    assert sum(twenty_kg.phase_masses_kg.values()) == pytest.approx(20.0)
    assert twenty_kg.phase_masses_kg['liquid'] == pytest.approx(
        2.0 * ten_kg.phase_masses_kg['liquid']
    )
    assert ten_kg.liquid_fraction == twenty_kg.liquid_fraction == pytest.approx(0.8)


def test_alphamelts_subprocess_accepts_display_rounded_phase_mass():
    backend = AlphaMELTSBackend()
    output = """
<> Stable liquid assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1500.000000 (C)
liquid: SiO2
100.041 g 100.0
Melt fraction = 1.0
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1500.0,
        system_output=_system_main_fixture(
            temperature_C=1500.0,
            system_mass_g=100.040579,
        ),
    )

    assert result.phase_masses_kg == {'liquid': pytest.approx(0.1)}


def test_alphamelts_subprocess_rejects_partial_phase_mass_parse():
    backend = AlphaMELTSBackend()
    output = """
<> Stable solid assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1100.000000 (C)
olivine: 98.0 g, composition (Mg,Fe)2SiO4
"""

    with pytest.raises(
        AlphaMELTSSubprocessContractError,
        match='phase_mass_incomplete',
    ):
        _parse_subprocess_fixture(
            backend,
            output,
            temperature_C=1100.0,
            total_input_kg=10.0,
        )


def test_alphamelts_subprocess_reports_solved_fo2_without_claiming_request():
    backend = AlphaMELTSBackend()
    output = """
<> Stable liquid assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1200.000000 (C)
liquid: SiO2 Al2O3 FeO
100.0 g 60.0 20.0 20.0
Melt fraction = 1.0
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1200.0,
        total_input_kg=10.0,
        system_output=_system_main_fixture(
            temperature_C=1200.0,
            fO2_log=-8.0,
        ),
    )

    assert result.status == 'out_of_domain'
    assert result.fO2_log == pytest.approx(-8.0)
    assert result.diagnostics['requested_fO2_log'] == pytest.approx(-9.0)
    assert result.diagnostics['solved_fO2_log'] == pytest.approx(-8.0)
    assert result.diagnostics['authoritative_for_requested_conditions'] is False


def test_alphamelts_fe_bearing_benchmark_point_accepts_three_decimal_fo2_echo():
    backend = AlphaMELTSBackend()
    fixture = _load_data('melt_activity/basalt-bench-set-v1.yaml')
    point = next(
        point for point in fixture['points']
        if point['id'] == 'hastie_k_1917_186'
    )
    requested_fO2_log = math.log10(float(point['fO2_bar']))
    output = """
<> Stable liquid assemblage achieved.
Initial alphaMELTS calculation at: P 1.000000 (bars), T 1200.000000 (C)
liquid: SiO2 Al2O3 FeO
100.0 g 60.0 20.0 20.0
Melt fraction = 1.0
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1200.0,
        total_input_kg=10.0,
        fO2_log=requested_fO2_log,
        system_output=_system_main_fixture(
            temperature_C=1200.0,
            fO2_log=round(requested_fO2_log, 3),
        ),
    )

    assert result.status == 'ok'
    assert 'operating_point_clamped' not in result.diagnostics


def test_alphamelts_accepts_applied_thermoengine_absolute_fo2(monkeypatch):
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'

    class FakeTransport:
        def equilibrate(self, **kwargs):
            assert kwargs['fO2_log'] == -3.0
            return ThermoEnginePayload(
                phases_present=('Liquid',),
                phase_masses_kg={'Liquid': 0.1},
                liquid_fraction=1.0,
                liquid_composition_wt_pct={'SiO2': 100.0},
                solved_fO2_log=-3.0004,
            )

    backend._thermoengine_transport = FakeTransport()
    monkeypatch.setattr(
        backend,
        '_activities_times_antoine_or_fail',
        lambda *_args, **_kwargs: {},
    )

    result = backend.equilibrate(
        temperature_C=1500.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-3.0,
        pressure_bar=1.0,
    )

    assert result.status == 'ok'
    assert result.phases_present == ['Liquid']
    assert result.fO2_log == pytest.approx(-3.0004)
    assert result.diagnostics['requested_fO2_log'] == pytest.approx(-3.0)
    assert result.diagnostics['solved_fO2_log'] == pytest.approx(-3.0004)
    assert result.diagnostics['authoritative_for_requested_conditions'] is True


def test_alphamelts_python_requires_solved_fo2_echo():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._pet_melts = object()
    backend._pet_payload_preloaded = True
    backend._pet_module = types.SimpleNamespace()
    backend._run_petthermotools_isolated = lambda *_args, **_kwargs: ({
            'Conditions': {'mass': 100.0},
            'liquid1': {'SiO2': 50.0},
            'liquid1_prop': {'mass': 100.0},
        }, {})

    result = backend.equilibrate(
        temperature_C=1500.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-3.0,
        pressure_bar=1.0,
    )

    assert result.status == 'out_of_domain'
    assert result.phases_present == []
    assert result.diagnostics['backend_status_reason'] == 'fo2_constraint_unapplied'


def test_alphamelts_python_preserves_solved_fo2_and_scales_physical_batches():
    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)
    backend._pet_melts = object()
    backend._pet_payload_preloaded = True
    backend._pet_module = types.SimpleNamespace()
    backend._run_petthermotools_isolated = lambda *_args, **_kwargs: ({
            'Conditions': {'mass': 100.0, 'P_bar': 1.0, 'fO2_log': -8.0},
            'liquid1': {'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0},
            'liquid1_prop': {'mass': 80.0},
            'olivine1': {'SiO2': 40.0, 'MgO': 50.0},
            'olivine1_prop': {'mass': 20.0},
        }, {})
    base = _melts_domain_composition()

    ten_kg = backend.equilibrate(
        temperature_C=1500.0,
        composition_kg={oxide: mass * 0.1 for oxide, mass in base.items()},
        fO2_log=-9.0,
        pressure_bar=1.0,
    )
    twenty_kg = backend.equilibrate(
        temperature_C=1500.0,
        composition_kg={oxide: mass * 0.2 for oxide, mass in base.items()},
        fO2_log=-9.0,
        pressure_bar=1.0,
    )

    assert ten_kg.status == twenty_kg.status == 'out_of_domain'
    assert ten_kg.fO2_log == twenty_kg.fO2_log == pytest.approx(-8.0)
    assert sum(ten_kg.phase_masses_kg.values()) == pytest.approx(10.0)
    assert sum(twenty_kg.phase_masses_kg.values()) == pytest.approx(20.0)
    assert ten_kg.diagnostics['authoritative_for_requested_conditions'] is False


def test_alphamelts_stdout_parser_classifies_initial_calculation_failed():
    # Isolate the second no-phase classifier branch ('Initial calculation
    # failed') -- the combined-fixture test above is dominated by the
    # 'Quadratic convergence failure' branch, so this asserts the
    # Initial-calculation path also maps to NO_CONVERGENCE.
    backend = AlphaMELTSBackend()
    output = """
<> Found the liquidus at T = 1249.41 (C).
...Checking saturation state of potential solids.
...Projecting equality constraints.
Initial calculation failed (1.000000 bars, 1249.414062 C)!
"""

    result = _parse_subprocess_fixture(
        backend,
        output,
        temperature_C=1249.414062,
        total_input_kg=1000.0,
    )

    assert result.status == "out_of_domain"
    assert result.temperature_C == pytest.approx(1249.414062)
    assert result.phases_present == []
    assert (
        "AlphaMELTS subprocess reported convergence failure: "
        "Initial calculation failed."
    ) in result.warnings
    assert (
        result.diagnostics.get("backend_status_reason")
        == ALPHAMELTS_REASON_NO_CONVERGENCE
    )
    assert (
        result.diagnostics.get("backend_failure_reason_code")
        == ALPHAMELTS_REASON_NO_CONVERGENCE
    )
    assert result.diagnostics.get("backend_failure_category") == "out_of_domain"
    assert 'no convergence' in (
        result.diagnostics.get("backend_status_reason_message") or ''
    )


def test_alphamelts_stdout_parser_fails_without_stable_assemblage():
    backend = AlphaMELTSBackend()

    with pytest.raises(
        RuntimeError,
        match="parseable phase assemblage",
    ) as excinfo:
        _parse_subprocess_fixture(
            backend,
            "Error in SILMIN file input procedure.",
            temperature_C=1200.0,
            total_input_kg=1000.0,
        )

    assert (
        getattr(excinfo.value, 'backend_status_reason')
        == ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT
    )
    assert (
        getattr(excinfo.value, 'backend_failure_reason_code')
        == ALPHAMELTS_REASON_PARSE_EMPTY_OUTPUT
    )
    assert getattr(excinfo.value, 'backend_failure_category') == 'not_converged'


def test_project_local_alphamelts_reports_liquidus_when_installed():
    backend = AlphaMELTSBackend()
    try:
        available = backend.initialize({'mode': 'subprocess'})
    except ImportError as exc:
        pytest.skip(f"project-local alphaMELTS app is not installed: {exc}")
    if not available:
        pytest.skip("project-local alphaMELTS app is not installed")

    result = backend.equilibrate(
        temperature_C=1200.0,
        composition_kg={
            "SiO2": 450.0,
            "Al2O3": 150.0,
            "FeO": 120.0,
            "MgO": 100.0,
            "CaO": 100.0,
            "Na2O": 30.0,
            "K2O": 10.0,
            "TiO2": 20.0,
        },
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='liquidus_finder',
    )

    assert result.liquid_fraction == pytest.approx(1.0)
    assert any(message.startswith("AlphaMELTS liquidus_C=")
               for message in result.warnings)
    assert result.ledger_transition is None


def test_project_local_alphamelts_populates_full_table_suite_when_installed():
    backend = AlphaMELTSBackend()
    try:
        available = backend.initialize({'mode': 'subprocess'})
    except ImportError as exc:
        pytest.skip(f"project-local alphaMELTS app is not installed: {exc}")
    if not available:
        pytest.skip("project-local alphaMELTS app is not installed")

    result = backend.equilibrate(
        temperature_C=1400.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        subprocess_run_mode='isothermal',
    )

    assert result.system_enthalpy is not None
    assert result.system_entropy is not None
    assert result.system_volume is not None
    assert result.system_heat_capacity_Cp is not None
    assert result.system_dVdP is not None
    assert result.system_dVdT is not None
    # Absolute-path runs emit `fO2-9.0)` (delta from the requested absolute
    # path), not a QFM-relative value. Do not mislabel that zero as delta QFM.
    assert result.system_fO2_delta_QFM is None
    assert result.system_phi is not None
    assert result.phase_thermo
    assert result.phase_compositions
    assert result.bulk_composition_wt_pct
    assert result.chem_potentials is None
    assert result.phase_affinities is None


@pytest.mark.live_engine
def test_project_local_alphamelts_cold_c0_step_returns_when_installed(capsys):
    backend = AlphaMELTSBackend()
    try:
        available = backend.initialize({'mode': 'subprocess'})
    except ImportError as exc:
        pytest.skip(f"project-local alphaMELTS app is not installed: {exc}")
    if not available:
        pytest.skip("project-local alphaMELTS app is not installed")

    sim = PyrolysisSimulator(
        backend,
        _load_data("setpoints.yaml"),
        _load_data("feedstocks.yaml"),
        _load_data("vapor_pressures.yaml"),
    )
    sim.load_batch("lunar_mare_low_ti", mass_kg=1000.0)
    sim.start_campaign(CampaignPhase.C0)

    cpu_started = _process_and_reaped_child_cpu_seconds()
    wall_started = time.monotonic()
    try:
        snapshot = sim.step()
    except AlphaMELTSSubprocessContractError as exc:
        if getattr(exc, "backend_status_reason", None) == "timeout":
            pytest.skip("AlphaMELTS live subprocess timed out")
        raise
    wall_elapsed_s = time.monotonic() - wall_started
    cpu_elapsed_s = (
        _process_and_reaped_child_cpu_seconds() - cpu_started
    )
    wall_cpu_ratio = (
        wall_elapsed_s / cpu_elapsed_s if cpu_elapsed_s > 0.0 else math.inf
    )
    with capsys.disabled():
        print(
            "cold C0 step timing (expected_parallelism=1 solver lane): "
            f"cpu={cpu_elapsed_s:.2f}s wall={wall_elapsed_s:.2f}s "
            f"wall/cpu={wall_cpu_ratio:.2f}x",
            flush=True,
        )

    assert snapshot.hour == 1
    # This metric is this process plus children it has reaped. The test selects
    # the AlphaMELTS subprocess path at
    # simulator/melt_backend/alphamelts.py:1754-1769;
    # _run_alphamelts_subprocess waits in communicate() before returning at
    # simulator/melt_backend/alphamelts.py:563-578. The test therefore counts
    # the authoritative AlphaMELTS executable. It does not use the
    # ThermoEngine worker path.
    #
    # A separate optional diagnostic is excluded: core registers a MAGEMin
    # shadow at simulator/core.py:2424-2463, and the kernel dispatches shadows
    # before the authoritative provider at
    # simulator/chemistry/kernel/planner.py:180-242.
    # If MAGEMin is installed, that shadow can leave a warm worker alive
    # (engines/magemin/provider.py:513-553;
    # simulator/melt_backend/magemin.py:1403-1406), so RUSAGE_CHILDREN cannot
    # yet include its process or its nested MAGEMin executable. The shadow is
    # diagnostic-only and cannot change the authoritative AlphaMELTS result;
    # this CPU gate targets doubled AlphaMELTS solver work. The printed wall/CPU
    # ratio retains the full step's serialization diagnostic, including time
    # spent waiting for that shadow and host scheduling.
    #
    # Measured premise: six xdist-off runs on the test host produced CPU /
    # wall seconds of 18.18/34.00, 18.23/34.99, 19.13/32.27, 19.23/32.12,
    # 19.09/30.77, and 18.76/31.20 (wall/CPU 1.61-1.92x). CPU median=18.93 s;
    # min=18.18 s, max=19.23 s, spread=max-min=1.05 s. Allow five observed
    # spreads beyond the maximum: 19.23 + 5 x 1.05 = 24.48 s, rounded up to
    # 25 s. This leaves five full observed run ranges of headroom. Unit check:
    # seconds + five x seconds = seconds. Sanity case: two full AlphaMELTS
    # passes at the largest measured cost 2 x 19.23 = 38.46 s, which exceeds
    # the cap.
    assert cpu_elapsed_s < 25.0, (
        f"cold C0 CPU time {cpu_elapsed_s:.2f}s exceeded 25.0s; "
        f"wall={wall_elapsed_s:.2f}s ({wall_cpu_ratio:.2f}x wall/CPU)"
    )


@pytest.mark.live_engine
def test_live_alphamelts_non_tenth_T_roundtrips_without_isothermal_refusal():
    """b-102 regression: non-0.1-representable T through a real subprocess.

    Owner repro: 952.377371 was written as 952.4 under the old :.1f channel
    and the guard refused the float32 echo 952.400024. Full-precision
    serialization must round-trip without executed_temperature_mismatch.
    """
    backend = AlphaMELTSBackend()
    try:
        available = backend.initialize({'mode': 'subprocess'})
    except ImportError as exc:
        pytest.skip(f"project-local alphaMELTS app is not installed: {exc}")
    if not available:
        pytest.skip("project-local alphaMELTS app is not installed")

    raw_T = 952.377371
    contract_T = serialize_melts_file_temperature_C(raw_T)
    try:
        result = backend.equilibrate(
            temperature_C=raw_T,
            composition_kg=_melts_domain_composition(),
            fO2_log=-8.0,
            pressure_bar=1.0,
            subprocess_run_mode='isothermal',
        )
    except AlphaMELTSSubprocessContractError as exc:
        if getattr(exc, 'backend_failure_reason_code', None) == (
            ALPHAMELTS_REASON_EXECUTED_T_MISMATCH
        ):
            raise AssertionError(
                'isothermal guard refused a non-0.1-representable T that the '
                f'full-precision channel should accept: {exc}'
            ) from exc
        if getattr(exc, 'backend_status_reason', None) == 'timeout':
            pytest.skip('AlphaMELTS live subprocess timed out')
        # Other contract failures (parse, pressure, ...) are orthogonal.
        raise

    executed = result.diagnostics.get('executed_temperature_C')
    if executed is not None:
        assert abs(float(executed) - contract_T) <= (
            ALPHAMELTS_EXECUTED_T_TOLERANCE_C
        )
    # Chemistry status may be ok or out_of_domain; the bug was the typed
    # isothermal refusal, not melt fraction at this T.
    assert result.status in {'ok', 'out_of_domain'}


def test_no_mode_marks_status_unavailable():
    # An AlphaMELTSBackend with no thermoengine, python_api, or subprocess mode reaches
    # the explicit "no engine present" return path in equilibrate(); the
    # result is labelled 'unavailable'.
    backend = AlphaMELTSBackend()
    assert backend._mode is None  # default state

    result = backend.equilibrate(
        temperature_C=1600.0,
        composition_kg={
            'SiO2': 50.0, 'Al2O3': 15.0, 'FeO': 10.0,
            'MgO': 10.0, 'CaO': 10.0, 'Na2O': 5.0,
        },
        fO2_log=-9.0,
        pressure_bar=1e-6,
    )

    assert result.status == 'unavailable'


def test_petthermotools_result_parser_marks_status_ok():
    # _parse_petthermotools_result is the success path of the python_api
    # mode -- a parsed PetThermoTools result must be labelled 'ok'.
    backend = AlphaMELTSBackend()
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': {'SiO2': 50.0},
        'liquid1_prop': {'mass': 100.0},
    }, {})

    result = backend._parse_petthermotools_result(
        results,
        temperature_C=1200.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt={'SiO2': 50.0},
    )

    assert result.status == 'ok'
    assert result.liquid_fraction == pytest.approx(1.0)
    assert result.liquid_composition_wt_pct == {'SiO2': 50.0}


def test_petthermotools_parser_preserves_empty_liquid_composition():
    backend = AlphaMELTSBackend()
    results = ({
        'Conditions': {'mass': 100.0},
        'liquid1': {'not_an_oxide': 50.0},
        'liquid1_prop': {'mass': 25.0},
        'olivine1': {'MgO': 75.0},
        'olivine1_prop': {'mass': 75.0},
    }, {})

    result = backend._parse_petthermotools_result(
        results,
        temperature_C=1200.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        comp_wt={'SiO2': 50.0, 'Na2O': 5.0},
    )

    assert result.status == 'ok'
    assert result.liquid_fraction == pytest.approx(0.25)
    assert result.liquid_composition_wt_pct == {}


# ----------------------------------------------------------------------
# VapoRock vapor-bridge: alphaMELTS delegates to the real VapoRockBackend
# helper for vapor pressures (no re-implemented stub). Tests below mock
# the helper's EquilibriumResult so they do not need a live alphaMELTS or
# the upstream library; the live numbers are validated separately in the
# vaporock backend test + the manual physics-sanity check.
# ----------------------------------------------------------------------


def _vaporock_helper_returning(pressures, status='ok'):
    """A stand-in VapoRockBackend whose equilibrate() returns a known result."""
    class _Helper:
        def __init__(self):
            self.calls = []

        def is_available(self):
            return True

        def equilibrate(self, *, temperature_C, composition_kg=None,
                        fO2_log, pressure_bar, **_kwargs):
            self.calls.append({
                'temperature_C': temperature_C,
                'composition_kg': dict(composition_kg or {}),
                'fO2_log': fO2_log,
                'pressure_bar': pressure_bar,
            })
            return EquilibriumResult(
                temperature_C=temperature_C,
                pressure_bar=pressure_bar,
                fO2_log=fO2_log,
                status=status,
                liquid_fraction=1.0 if status == 'ok' else None,
                vapor_pressures_Pa=dict(pressures),
            )
    return _Helper()


def _initialize_melts_transport_for_oxygen_test(backend, monkeypatch, config):
    if isinstance(backend, ThermoEngineBackend):
        monkeypatch.setattr(backend, '_initialize_vaporock_delegate', lambda: None)
        monkeypatch.setattr(
            'simulator.melt_backend.thermoengine.ThermoEngineTransport',
            lambda **_kwargs: types.SimpleNamespace(
                initialize=lambda: True,
                health_check=lambda **_kwargs: (True, None),
                engine_version='test',
                close=lambda: None,
            ),
        )
    else:
        monkeypatch.setattr(
            backend, '_find_project_binary',
            lambda _engine_root: Path('/tmp/fake-alphamelts'),
        )
    return backend.initialize(config)


def _expected_transport_oxygen_notice(pO2_bar, floor_bar, admission='environment'):
    from engines.builtin._common import transport_pO2_extrapolation_notice
    from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView

    return transport_pO2_extrapolation_notice(IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={}, species_formula_registry={},
        ),
        temperature_C=0.0,
        pressure_bar=0.0,
        fO2_log=None,
        control_inputs={
            'pO2_bar': float(pO2_bar),
            'vacuum_floor_bar': floor_bar,
            'pO2_admission': admission,
        },
    ))


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('gas_bar', [1e-10, 1e-9, 2e-9, 1e-6])
def test_alphamelts_transport_config_pin_before_shared_validation(
    monkeypatch, gas_bar,
):
    from simulator.environment import vacuum_floor_bar_for_environment

    backend = AlphaMELTSBackend()
    assert _initialize_melts_transport_for_oxygen_test(
        backend, monkeypatch, {'vapor_transport_pO2_bar': gas_bar},
    )
    floor = vacuum_floor_bar_for_environment()
    expected = _expected_transport_oxygen_notice(gas_bar, floor)
    assert backend._vapor_transport_pO2_bar == gas_bar
    assert backend._transport_pO2_extrapolation_notice == expected
    if gas_bar < floor:
        assert expected is not None
        assert 'authority_level=extrapolated' in expected
        assert 'certified_band=none' in expected
        assert 'actual pO2 retained' in expected
    else:
        assert expected is None


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_thermoengine_public_config_subfloor_oxygen_is_predicted_and_flagged(
    monkeypatch,
):
    # Successor to the removed ThermoEngine public-config 1e-10 refusal case:
    # below the vacuum floor the value is kept and carries an extrapolated flag.
    from simulator.environment import vacuum_floor_bar_for_environment

    gas_bar = 1e-10
    floor = vacuum_floor_bar_for_environment()
    assert gas_bar < floor
    backend = ThermoEngineBackend()
    assert _initialize_melts_transport_for_oxygen_test(
        backend, monkeypatch, {'vapor_transport_pO2_bar': gas_bar},
    )
    expected = _expected_transport_oxygen_notice(gas_bar, floor)
    assert backend._vapor_transport_pO2_bar == gas_bar
    assert backend._transport_pO2_extrapolation_notice == expected
    assert 'authority_level=extrapolated' in expected


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('gas_bar', [0.0, float('nan'), float('inf')])
def test_alphamelts_transport_config_refusal_pin_before_shared_validation(
    monkeypatch, gas_bar,
):
    backend = AlphaMELTSBackend()
    with pytest.raises(ValueError, match='vapor_transport_pO2_bar must be finite'):
        _initialize_melts_transport_for_oxygen_test(
            backend, monkeypatch, {'vapor_transport_pO2_bar': gas_bar},
        )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
def test_thermoengine_public_config_reaches_gas_resolver(backend_cls, monkeypatch):
    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(
        backend, monkeypatch, {'vapor_transport_pO2_bar': 1e-6},
    )
    helper = _vaporock_helper_returning({'SiO': 0.4})
    backend._vaporock_helper = helper
    backend._vapor_pressures_via_vaporock_or_antoine(
        T_C=1600.0,
        solved_melt_wt_pct={'SiO2': 100.0},
        liquid_fraction=1.0,
        fO2_log=-12.0,
        pressure_bar=1e-6,
        activities={'SiO2': 1.0},
    )
    assert helper.calls[0]['fO2_log'] == pytest.approx(-6.0)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
@pytest.mark.parametrize('gas_bar', [0.0, float('nan'), float('inf')])
def test_melts_public_config_rejects_invalid_transport_oxygen(
    backend_cls, monkeypatch, gas_bar,
):
    with pytest.raises(ValueError, match='vapor_transport_pO2_bar must be finite'):
        _initialize_melts_transport_for_oxygen_test(
            backend_cls(), monkeypatch, {'vapor_transport_pO2_bar': gas_bar},
        )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
def test_live_transport_control_can_cross_simulator_boundary(backend_cls, monkeypatch):
    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(
        backend, monkeypatch, {'vapor_transport_pO2_bar': 1e-6},
    )
    helper = _vaporock_helper_returning({'SiO': 0.4})
    backend._vaporock_helper = helper
    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.backend = backend
    assert sim._backend_accepts_kwarg('vapor_transport_pO2_bar')

    def native_solve(**kwargs):
        backend._vapor_pressures_via_vaporock_or_antoine(
            T_C=kwargs['temperature_C'],
            solved_melt_wt_pct=kwargs['comp_wt'],
            liquid_fraction=1.0,
            fO2_log=kwargs['fO2_log'],
            pressure_bar=kwargs['pressure_bar'],
            activities={},
        )
        return EquilibriumResult(status='ok', liquid_fraction=1.0)

    monkeypatch.setattr(backend, '_equilibrate_prepared', native_solve)
    for gas_bar, expected_log in ((1e-5, -5.0), (1e-7, -7.0), (None, -6.0)):
        kwargs = {}
        if gas_bar is not None and sim._backend_accepts_kwarg('vapor_transport_pO2_bar'):
            kwargs['vapor_transport_pO2_bar'] = gas_bar
        backend.equilibrate(
            temperature_C=1600.0,
            composition_kg={
                'SiO2': 49.0, 'Al2O3': 15.0, 'FeO': 10.0,
                'Fe2O3': 1.0, 'MgO': 10.0, 'CaO': 10.0, 'Na2O': 5.0,
            },
            fO2_log=-12.0,
            pressure_bar=1.0,
            **kwargs,
        )
        assert helper.calls[-1]['fO2_log'] == pytest.approx(expected_log)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
def test_melts_transport_admission_rejects_unknown_mode(backend_cls, monkeypatch):
    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(backend, monkeypatch, {})
    with pytest.raises(ValueError, match='unsupported vapor_transport_pO2_admission'):
        backend.equilibrate(temperature_C=1600.0, vapor_transport_pO2_admission='unknown')


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
@pytest.mark.parametrize('gas_bar', [1.3e-12, 3.7e-7])
def test_battery_melts_observation_reaches_gas_projection_and_resets(
    backend_cls, gas_bar, monkeypatch,
):
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.diagnostic_helpers.binary_pot_battery import (
        BinaryPot, EngineHandle, Po2Request, equilibrate_cell,
    )

    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(
        backend, monkeypatch, {'vapor_transport_pO2_bar': 1e-6},
    )
    helper = _vaporock_helper_returning({'SiO': 0.4})
    backend._vaporock_helper = helper
    requests = []
    builtin_dispatch = BuiltinVaporPressureProvider.dispatch

    def capture(provider, request):
        result = builtin_dispatch(provider, request)
        requests.append((request, result))
        return result

    monkeypatch.setattr(BuiltinVaporPressureProvider, 'dispatch', capture)
    native_inputs = []

    def native_solve(**kwargs):
        native_inputs.append(kwargs['fO2_log'])
        result = EquilibriumResult(
            status='ok', liquid_fraction=1.0,
            temperature_C=kwargs['temperature_C'], pressure_bar=kwargs['pressure_bar'],
            fO2_log=kwargs['fO2_log'], requested_fO2_log=kwargs['fO2_log'],
            liquid_composition_wt_pct=kwargs['comp_wt'],
        )
        if backend._mode == 'subprocess':
            backend._builtin_vapor_projection_for_subprocess(result)
        else:
            backend._vapor_pressures_via_vaporock_or_antoine(
                T_C=kwargs['temperature_C'], solved_melt_wt_pct=kwargs['comp_wt'],
                liquid_fraction=1.0, fO2_log=kwargs['fO2_log'],
                pressure_bar=kwargs['pressure_bar'], activities={},
            )
        return result

    monkeypatch.setattr(backend, '_equilibrate_prepared', native_solve)
    cell = equilibrate_cell(
        EngineHandle(backend.backend_name, backend, True, None, True, False),
        BinaryPot('observation', None, 'transport receipt', _melts_domain_composition()),
        temperature_K=1873.15, po2=Po2Request('commanded', gas_bar), isolated=False,
    )
    assert cell.status == 'ok', cell.engine_reason
    assert native_inputs == [math.log10(gas_bar)]
    assert backend._vapor_transport_pO2_bar == gas_bar
    assert backend._vapor_transport_pO2_admission == 'observation'
    assert backend._vapor_transport_floor_bar == 1e-9
    if requests:
        request, result = requests[-1]
        assert request.control_inputs['pO2_admission'] == 'observation'
        assert result.diagnostic['pO2_bar'] == gas_bar
    else:
        assert helper.calls[-1]['fO2_log'] == pytest.approx(math.log10(gas_bar))

    backend.equilibrate(
        temperature_C=1600.0, composition_kg=_melts_domain_composition(),
        fO2_log=-12.0, pressure_bar=1.0,
    )
    assert native_inputs[-1] == -12.0
    assert backend._vapor_transport_pO2_bar == 1e-6
    assert backend._vapor_transport_pO2_admission == 'environment'
    if requests:
        request, result = requests[-1]
        assert request.control_inputs['pO2_admission'] == 'environment'
        assert result.diagnostic['pO2_bar'] == 1e-6
    else:
        assert helper.calls[-1]['fO2_log'] == pytest.approx(-6.0)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
@pytest.mark.parametrize('gas_bar', [0.0, -1.0, float('nan'), float('inf')])
def test_battery_melts_invalid_observation_refuses_before_native(
    backend_cls, gas_bar, monkeypatch,
):
    from simulator.diagnostic_helpers.binary_pot_battery import (
        BinaryPot, EngineHandle, Po2Request, equilibrate_cell,
    )

    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(backend, monkeypatch, {})

    def unexpected_native(**_kwargs):
        pytest.fail('invalid observation reached native MELTS')

    monkeypatch.setattr(backend, '_equilibrate_prepared', unexpected_native)
    args = (
        EngineHandle(backend.backend_name, backend, True, None, True, False),
        BinaryPot('invalid', None, 'invalid oxygen', _melts_domain_composition()),
    )
    kwargs = dict(temperature_K=1873.15, po2=Po2Request('commanded', gas_bar), isolated=False)
    if gas_bar <= 0:
        with pytest.raises(ValueError):
            equilibrate_cell(*args, **kwargs)
    else:
        cell = equilibrate_cell(*args, **kwargs)
        assert cell.status == 'refusal'
        assert cell.engine_status == 'ValueError'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
@pytest.mark.parametrize('route', ['direct', 'kernel'])
def test_live_lunar_transport_input_reaches_vaporock(backend_cls, route, monkeypatch):
    from simulator.environment import vacuum_floor_bar_for_environment
    from simulator.state import Atmosphere

    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(
        backend, monkeypatch, {'vapor_transport_pO2_bar': 1e-6},
    )
    helper = _vaporock_helper_returning({'SiO': 0.4})
    backend._vaporock_helper = helper
    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.backend = backend
    sim.melt = types.SimpleNamespace(
        body='moon', ambient_pressure_mbar=0.0,
        atmosphere=Atmosphere.HARD_VACUUM,
        temperature_C=1600.0, p_total_mbar=1000.0,
        oxygen_reservoir=types.SimpleNamespace(
            headspace_transport_pO2_bar=0.0, melt_intrinsic_fO2_log=-12.0,
        ),
    )
    floor = vacuum_floor_bar_for_environment(body=sim.melt.body)
    sim.melt.oxygen_reservoir.headspace_transport_pO2_bar = (
        sim._headspace_transport_pO2_bar_from_ledger(0.0, head_o2_mol=0.0)
    )
    live = sim._vapor_pressure_dispatch_pO2_bar()
    assert live == floor
    assert sim._backend_accepts_kwarg('vapor_transport_pO2_bar')
    assert sim._backend_accepts_kwarg('vapor_transport_floor_bar')

    def native_solve(**kwargs):
        assert kwargs['fO2_log'] == -12.0
        assert backend._vapor_transport_pO2_admission == 'environment'
        backend._vapor_pressures_via_vaporock_or_antoine(
            T_C=kwargs['temperature_C'],
            solved_melt_wt_pct=kwargs['comp_wt'],
            liquid_fraction=1.0,
            fO2_log=kwargs['fO2_log'],
            pressure_bar=kwargs['pressure_bar'],
            activities={},
        )
        return EquilibriumResult(
            status='ok', liquid_fraction=1.0,
            phase_masses_kg={'liquid': 100.0} if route == 'kernel' else {},
            vapor_pressures_Pa={'SiO': 777.0},
        )

    monkeypatch.setattr(backend, '_equilibrate_prepared', native_solve)
    melt_mol = {
        s: w / resolve_species_formula(s).molar_mass_kg_per_mol()
        for s, w in _melts_domain_composition().items()
    }
    sim._backend_failed = False
    sim.species_formula_registry = {}
    sim._chem_registry = types.SimpleNamespace(authoritative_for=lambda _intent: None)
    if route == 'kernel':
        from engines.alphamelts.provider import AlphaMELTSProvider
        from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView

        provider = AlphaMELTSProvider(backend)
        sim._chem_registry = types.SimpleNamespace(authoritative_for=lambda _intent: provider)

        def dispatch(intent, **kwargs):
            return provider.dispatch(IntentRequest(
                intent=intent,
                account_view=ProviderAccountView(
                    accounts={'process.cleaned_melt': melt_mol},
                    species_formula_registry={},
                ),
                temperature_C=sim.melt.temperature_C,
                pressure_bar=sim.melt.p_total_mbar / 1000.0,
                **kwargs,
            ))

        monkeypatch.setattr(sim, '_dispatch_only', dispatch)
    monkeypatch.setattr(sim, '_backend_composition_mol', lambda: melt_mol)
    monkeypatch.setattr(sim, '_backend_composition_mol_by_account', lambda: {
        'process.cleaned_melt': melt_mol,
    })
    monkeypatch.setattr(sim, '_validate_backend_account_scope_support', lambda _view: None)
    monkeypatch.setattr(sim, '_sync_oxygen_reservoir_mirror', lambda: None)
    monkeypatch.setattr(
        sim,
        '_record_equilibrium_status',
        lambda result, *, run_post_equilibrium_sulfsat=True: result,
    )
    result = sim._get_equilibrium()
    if route == 'kernel':
        # Diagnostic MELTS vapour is discarded before the builtin refresh.
        assert result.vapor_pressures_Pa == {}
    assert helper.calls[-1]['fO2_log'] == pytest.approx(math.log10(floor))
    backend.equilibrate(
        temperature_C=1600.0,
        composition_kg={'SiO2': 49.0, 'Al2O3': 15.0, 'FeO': 10.0,
                        'Fe2O3': 1.0, 'MgO': 10.0, 'CaO': 10.0, 'Na2O': 5.0},
        fO2_log=-12.0, pressure_bar=1.0,
    )
    assert helper.calls[-1]['fO2_log'] == pytest.approx(-6.0)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
def test_live_transport_predicts_below_active_environment_floor(backend_cls, monkeypatch):
    from simulator.environment import vacuum_floor_bar_for_environment

    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(backend, monkeypatch, {})
    floor = vacuum_floor_bar_for_environment(body='moon')
    captured = {}

    def native_solve(**kwargs):
        captured.update(kwargs)
        return EquilibriumResult(
            status='ok',
            liquid_fraction=1.0,
            temperature_C=kwargs['temperature_C'],
            pressure_bar=kwargs['pressure_bar'],
            fO2_log=kwargs['fO2_log'],
            requested_fO2_log=kwargs['fO2_log'],
            liquid_composition_wt_pct=kwargs['comp_wt'],
        )

    monkeypatch.setattr(backend, '_equilibrate_prepared', native_solve)
    result = backend.equilibrate(
        temperature_C=1600.0,
        composition_kg=_melts_domain_composition(),
        fO2_log=-12.0,
        pressure_bar=1.0,
        vapor_transport_pO2_bar=floor / 2,
        vapor_transport_floor_bar=floor,
    )

    assert result.status == 'ok'
    assert captured['fO2_log'] == -12.0
    assert backend._vapor_transport_pO2_bar == floor / 2
    assert backend._vapor_transport_floor_bar == floor
    expected = _expected_transport_oxygen_notice(floor / 2, floor)
    assert expected is not None
    assert 'authority_level=extrapolated' in expected
    assert 'certified_band=none' in expected
    assert 'actual pO2 retained' in expected
    assert backend._transport_pO2_extrapolation_notice == expected
    assert result.diagnostics.get('transport_pO2_extrapolation_notice') == expected
    _pressures, _sources, diagnostic = (
        backend._builtin_vapor_projection_for_subprocess(result)
    )
    assert expected in diagnostic['control_audit']['notes']


def test_core_direct_alphamelts_dispatch_keeps_isothermal(monkeypatch):
    from functools import wraps

    calls = []
    equilibrate = AlphaMELTSBackend.equilibrate

    @wraps(equilibrate)
    def record_call(self, *args, **kwargs):
        calls.append(kwargs.get('subprocess_run_mode'))
        return equilibrate(self, *args, **kwargs)

    monkeypatch.setattr(AlphaMELTSBackend, 'equilibrate', record_call)
    test_live_lunar_transport_input_reaches_vaporock(AlphaMELTSBackend, 'direct', monkeypatch)
    assert calls == ['isothermal', None]


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
@pytest.mark.parametrize('gas_bar', [0.0, -1.0, float('nan'), float('inf')])
def test_live_transport_refuses_nonpositive_or_nonfinite_oxygen(
    backend_cls, monkeypatch, gas_bar,
):
    from simulator.environment import vacuum_floor_bar_for_environment

    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(backend, monkeypatch, {})
    with pytest.raises(ValueError):
        backend.equilibrate(
            temperature_C=1600.0, fO2_log=-12.0,
            vapor_transport_pO2_bar=gas_bar,
            vapor_transport_floor_bar=vacuum_floor_bar_for_environment(body='moon'),
        )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
def test_configured_lunar_transport_floor_reaches_vaporock(backend_cls, monkeypatch):
    from simulator.environment import vacuum_floor_bar_for_environment

    floor = vacuum_floor_bar_for_environment(body='moon')
    backend = backend_cls()
    assert _initialize_melts_transport_for_oxygen_test(backend, monkeypatch, {
        'vapor_transport_pO2_bar': floor, 'vapor_transport_floor_bar': floor,
    })
    helper = _vaporock_helper_returning({'SiO': 0.4})
    backend._vaporock_helper = helper
    backend._vapor_pressures_via_vaporock_or_antoine(
        T_C=1600.0, solved_melt_wt_pct={'SiO2': 100.0}, liquid_fraction=1.0,
        fO2_log=-12.0, pressure_bar=1e-6, activities={},
    )
    assert helper.calls[-1]['fO2_log'] == pytest.approx(math.log10(floor))


@pytest.mark.parametrize('backend_cls', [AlphaMELTSBackend, ThermoEngineBackend])
def test_vapor_bridge_uses_same_gas_oxygen_as_shadow(backend_cls):
    from engines.vaporock import VapoRockProvider
    from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView

    backend = backend_cls()
    backend._vapor_transport_pO2_bar = 1e-6
    helper = _vaporock_helper_returning({'SiO': 0.4})
    backend._vaporock_helper = helper
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={'process.cleaned_melt': {'SiO2': 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1600.0,
        pressure_bar=1e-6,
        fO2_log=-12.0,
        control_inputs={'pO2_bar': 1e-6},
    )
    shadow = VapoRockProvider(backend=helper, vapor_pressure_data={})
    shadow.dispatch(request)
    backend._vapor_pressures_via_vaporock_or_antoine(
        T_C=1600.0,
        solved_melt_wt_pct={'SiO2': 100.0},
        liquid_fraction=1.0,
        fO2_log=-12.0,
        pressure_bar=1e-6,
        activities={'SiO2': 1.0},
    )
    assert helper.calls[0]['fO2_log'] == pytest.approx(-6.0)
    assert helper.calls[1]['fO2_log'] == helper.calls[0]['fO2_log']


def test_vapor_bridge_happy_path_labels_source_vaporock_and_passes_solved_comp():
    backend = AlphaMELTSBackend()
    backend._vaporock_available = True
    helper = _vaporock_helper_returning({'Na': 11.5, 'SiO': 0.4, 'Fe': 1.57})
    backend._vaporock_helper = helper
    backend._vapor_transport_pO2_bar = 1e-6

    solved = {'SiO2': 45.0, 'FeO': 18.0, 'Na2O': 0.4}
    pressures, source = backend._vapor_pressures_via_vaporock_or_antoine(
        T_C=1600.0,
        solved_melt_wt_pct=solved,
        liquid_fraction=1.0,
        fO2_log=-7.96,
        pressure_bar=1e-6,
        activities={'Na2O': 0.1},
    )

    # vapor_pressures_Pa is ALREADY Pa -> returned verbatim, no 1e5 rescale.
    assert source == 'vaporock'
    assert pressures == {'Na': 11.5, 'SiO': 0.4, 'Fe': 1.57}
    # The SOLVED equilibrium liquid was fed to VapoRock, not the fallback.
    assert helper.calls[0]['composition_kg'] == solved
    # Gas oxygen follows transport pO2, independently of intrinsic melt redox.
    assert helper.calls[0]['fO2_log'] == pytest.approx(-6.0)


def test_vapor_bridge_no_liquid_phase_returns_physical_zero_without_helper():
    backend = AlphaMELTSBackend()
    backend._vaporock_available = True
    helper = _vaporock_helper_returning({'Na': 5.0})
    backend._vaporock_helper = helper

    pressures, source = backend._vapor_pressures_via_vaporock_or_antoine(
        T_C=1600.0,
        solved_melt_wt_pct={},
        liquid_fraction=0.0,
        fO2_log=-8.0,
        pressure_bar=1e-6,
        activities={},
    )

    assert source == 'no_liquid_phase'
    assert pressures == {}
    assert helper.calls == []

    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.melt = types.SimpleNamespace(temperature_C=1600.0)
    flux = sim._calculate_evaporation(EquilibriumResult(
        status='ok',
        liquid_fraction=0.0,
        vapor_pressures_Pa=pressures,
    ))
    assert flux.species_kg_hr == {}


def test_vapor_bridge_liquid_present_empty_solved_comp_fails_loud():
    backend = AlphaMELTSBackend()
    backend._vaporock_available = True
    helper = _vaporock_helper_returning({'Na': 5.0})
    backend._vaporock_helper = helper

    with pytest.raises(
        RuntimeError,
        match='missing_solved_liquid_composition.*bulk-composition',
    ):
        backend._vapor_pressures_via_vaporock_or_antoine(
            T_C=1600.0,
            solved_melt_wt_pct={},
            liquid_fraction=0.25,
            fO2_log=-8.0,
            pressure_bar=1e-6,
            activities={},
        )

    assert helper.calls == []


def test_vapor_bridge_helper_unavailable_uses_explicit_antoine_fallback_nonempty():
    backend = AlphaMELTSBackend()
    backend._vaporock_available = True

    class _Down:
        def is_available(self):
            return False

        def equilibrate(self, **_kw):  # pragma: no cover - must not be called
            raise AssertionError('unavailable helper must not be called')

    backend._vaporock_helper = _Down()

    # Full activities for every melt-present vapor precursor (partial maps
    # refuse — silent Na/K drop is the A2 fail-closed class).
    pressures, source = backend._vapor_pressures_via_vaporock_or_antoine(
        T_C=1600.0,
        solved_melt_wt_pct={'SiO2': 45.0, 'Na2O': 4.0, 'K2O': 1.0, 'MgO': 10.0},
        liquid_fraction=1.0,
        fO2_log=-8.0,
        pressure_bar=1e-6,
        activities={'Na2O': 0.2, 'SiO2': 0.4, 'K2O': 0.05, 'MgO': 0.1352},
    )

    # t-383: Na high-T rail is L&H liquid-NaO0.5 standard_reaction_term
    # (coherent pair), not inactive pseudo-Antoine backsolve provenance.
    assert source["Na"] == (
        "antoine_fallback_from_vaporock:standard_reaction_term"
    )
    # B1 vapor package: the SiO fallback row now carries the calibrated
    # standard_reaction_term (melt-activity + pO2 context), and the
    # provenance token reports it.
    assert source["SiO"] == (
        "antoine_fallback_from_vaporock:standard_reaction_term"
    )
    # Mg's pure-component sidecar routes pressure through Ellingham's
    # gas-reaction rail here; provenance must follow that selected rail.
    assert source["Mg"] == (
        "antoine_fallback_from_vaporock:standard_reaction_term"
    )
    # FAIL-LOUD: the fallback is a real Antoine dict, NOT a silent {} that
    # would zero the evaporation flux.
    assert pressures != {}
    assert 'Na' in pressures and pressures['Na'] > 0.0


def test_t162_missing_mgo_activity_uses_melt_ladder_and_report_notice():
    from simulator.chemistry.ellingham_graph import (
        effective_equilibrium_pressure_Pa,
    )
    from simulator.chemistry.melt_activity import melt_oxide_activity
    from simulator.runner import PyrolysisRun, _vapor_pressure_source_report

    backend = AlphaMELTSBackend()
    backend._vaporock_available = True

    class _Down:
        def is_available(self):
            return False

        def equilibrate(self, **_kw):  # pragma: no cover - must not be called
            raise AssertionError('unavailable helper must not be called')

    backend._vaporock_helper = _Down()
    comp_wt = {'MgO': 30.0, 'SiO2': 70.0}
    activities = {'Mg2SiO4': 0.0676}
    pressures, source = backend._vapor_pressures_via_vaporock_or_antoine(
        T_C=1600.0,
        solved_melt_wt_pct=comp_wt,
        liquid_fraction=1.0,
        fO2_log=-8.0,
        pressure_bar=1e-6,
        activities=activities,
    )

    # wt% are relative masses, so wt/M converts to mole amounts up to a
    # shared scale. The single-cation resolver normalizes that scale away;
    # its activity and the resulting pressure are dimensionless/Pa. In the
    # pure-MgO limit its endmember-continuity shell gives a(MgO)->1.
    account_mol = {
        oxide: wt_pct / resolve_species_formula(oxide).molar_mass_kg_per_mol()
        for oxide, wt_pct in comp_wt.items()
    }
    expected_mgo = melt_oxide_activity('MgO', account_mol)
    assert expected_mgo is not None
    p_o2_bar = backend._vapor_transport_pO2_bar
    expected_pressure = effective_equilibrium_pressure_Pa(
        'Mg',
        1600.0 + 273.15,
        p_o2_bar,
        a_oxide=expected_mgo.activity,
        vapor_pressure_data=backend._vapor_pressure_catalog_payload,
    )
    assert pressures['Mg'] == pytest.approx(expected_pressure)

    run = PyrolysisRun(
        feedstock_id='lunar_mare_low_ti',
        campaign='C0',
        hours=0,
        allow_fallback_vapor=True,
    )
    assert run.allow_fallback_vapor is True
    diagnostics = backend._vapor_pressure_diagnostics({}, pressures, source)
    sim = run._start_session().simulator
    assert sim._allow_fallback_vapor is True
    sim._last_vapor_pressures_source = {'Mg': source['Mg']}
    sim._last_backend_diagnostics = diagnostics
    report = _vapor_pressure_source_report(sim)
    assert report['species']['Mg'] == source['Mg']
    assert report['activity_sources']['Mg'] == {
        'rung': 'published_gamma',
        'source': expected_mgo.citation,
        'x': expected_mgo.x_single_cation,
        'reason': 'alphaMELTS supplied no oxide-component activity',
    }


def test_vapor_bridge_empty_vaporock_result_falls_back_to_antoine_with_label():
    backend = AlphaMELTSBackend()
    backend._vaporock_available = True
    # Helper available but returns out_of_domain + empty pressures.
    backend._vaporock_helper = _vaporock_helper_returning(
        {}, status='out_of_domain')

    with pytest.warns(UserWarning):
        pressures, source = backend._vapor_pressures_via_vaporock_or_antoine(
            T_C=1600.0,
            solved_melt_wt_pct={'SiO2': 45.0, 'Na2O': 4.0},
            liquid_fraction=1.0,
            fO2_log=-8.0,
            pressure_bar=1e-6,
            activities={'Na2O': 0.2, 'SiO2': 0.4},
        )

    # t-383: Na provenance token follows standard_reaction_term after the
    # coherent-pair rail flip (was backsolved_vaporock_curve_fit under Chase
    # pseudo-Antoine inactive provenance).
    assert source["Na"] == (
        "antoine_fallback_from_vaporock:standard_reaction_term"
    )
    assert pressures != {}  # not a silent zero


def test_vapor_bridge_reraises_library_exception_as_labelled_runtime_error():
    backend = AlphaMELTSBackend()
    backend._vaporock_available = True

    class _Boom:
        def is_available(self):
            return True

        def equilibrate(self, **_kw):
            raise ValueError('upstream blew up')

    backend._vaporock_helper = _Boom()

    with pytest.raises(RuntimeError, match='VapoRock vapor bridge failed'):
        backend._vapor_pressures_via_vaporock_or_antoine(
            T_C=1600.0,
            solved_melt_wt_pct={'SiO2': 45.0},
            liquid_fraction=1.0,
            fO2_log=-8.0,
            pressure_bar=1e-6,
            activities={},
        )


def test_thermoengine_callsite_wires_vaporock_source_and_solved_liquid(monkeypatch):
    from engines.alphamelts.thermoengine import ThermoEnginePayload

    solved_liquid = {'SiO2': 44.0, 'FeO': 17.0, 'Na2O': 0.5}

    class FakeTransport:
        def equilibrate(self, *, temperature_C, pressure_bar, comp_wt,
                        fO2_log, warnings):
            return ThermoEnginePayload(
                phases_present=('liquid',),
                phase_masses_kg={'liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct=dict(solved_liquid),
                activity_coefficients={'Na2O': 0.1},
                fe_redox_split={},
                solved_fO2_log=fO2_log,
            )

    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    backend._thermoengine_transport = FakeTransport()
    backend._vaporock_available = True
    helper = _vaporock_helper_returning({'Na': 9.9, 'SiO': 0.3})
    backend._vaporock_helper = helper

    eq = backend._equilibrate_thermoengine(
        1600.0,
        {'SiO2': 45.0, 'FeO': 18.0, 'MgO': 9.0,
         'CaO': 11.0, 'Al2O3': 12.0, 'Na2O': 4.0, 'K2O': 1.0},
        -7.96,
        1e-6,
    )

    assert eq.vapor_pressures_Pa == {'Na': 9.9, 'SiO': 0.3}
    assert set(eq.vapor_pressures_source.values()) == {'vaporock'}
    assert eq.diagnostics['melt_model_id'] == 'MELTS-v1.0'
    assert eq.diagnostics['melt_extrap_status'] == 'extrapolated'
    assert eq.diagnostics['melt_extrap_sigma_mu_J_mol'] > 0.0
    assert (
        eq.diagnostics['instrument_status']
        == 'status_bearing_non_authoritative'
    )
    # The post-equilibrium SOLVED liquid (not the pre-equilibrium input)
    # is what reached the VapoRock helper.
    assert helper.calls[0]['composition_kg'] == solved_liquid


def test_thermoengine_vaporock_empty_fallback_marks_vapor_facet_degraded():
    from engines.alphamelts.thermoengine import ThermoEnginePayload

    solved_liquid = {'SiO2': 44.0, 'FeO': 17.0, 'Na2O': 0.5}

    class FakeTransport:
        def equilibrate(self, *, temperature_C, pressure_bar, comp_wt,
                        fO2_log, warnings):
            return ThermoEnginePayload(
                phases_present=('liquid',),
                phase_masses_kg={'liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct=dict(solved_liquid),
                activity_coefficients={'Na2O': 0.2},
                fe_redox_split={},
                solved_fO2_log=fO2_log,
            )

    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    backend._thermoengine_transport = FakeTransport()
    backend._vaporock_available = True
    backend._vaporock_helper = _vaporock_helper_returning(
        {},
        status='non_authoritative',
    )
    backend._vapor_pressure_table = {
        'Na': {
            'fit_target': 'pure_component_psat',
            'residual_dex': 0.01,
            'confidence_tier': 'high',
            'antoine': {'A': 4.0, 'B': 0.0, 'C': 0.0},
        },
    }

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        eq = backend._equilibrate_thermoengine(
            1600.0,
            {
                'SiO2': 45.0,
                'FeO': 18.0,
                'MgO': 9.0,
                'CaO': 11.0,
                'Al2O3': 12.0,
                'Na2O': 4.0,
                'K2O': 1.0,
            },
            -7.96,
            1e-6,
        )

    assert any(
        'VapoRock returned no usable vapor pressures' in str(item.message)
        for item in caught
    )
    assert eq.vapor_pressures_Pa == {'Na': pytest.approx(2000.0)}
    # Parent status stays 'ok': the equilibrium solve answered the requested
    # conditions; only the vapor-pressure facet lost VapoRock authority
    # (SC-39 honesty is facet-scoped — parent out_of_domain is reserved for
    # clamped operating points per the magemin 5786d1f precedent).
    assert eq.status == 'ok'
    assert eq.diagnostics.get('backend_status') != 'out_of_domain'
    assert eq.diagnostics['vapor_pressure_backend_status'] == 'fallback'
    assert (
        eq.diagnostics['vapor_pressure_backend_status_reason']
        == 'vaporock_to_antoine_fallback'
    )
    assert (
        eq.diagnostics['vapor_pressure_fallback_source']
        == 'antoine_fallback_from_vaporock'
    )
    assert eq.diagnostics['authoritative_for_requested_vapor_pressure'] is False
    assert eq.vapor_pressures_source == {
        'Na': 'antoine_fallback_from_vaporock:legacy_pure_component_estimate',
    }
    assert eq.vapor_pressures_source['Na'].startswith(
        'antoine_fallback_from_vaporock:'
    )
    assert set(eq.vapor_pressures_source.values()) != {'vaporock'}


def test_thermoengine_vaporock_unavailable_marks_not_attempted_without_churn():
    from engines.alphamelts.thermoengine import ThermoEnginePayload

    solved_liquid = {'SiO2': 44.0, 'FeO': 17.0, 'Na2O': 0.5}

    class FakeTransport:
        def equilibrate(self, *, temperature_C, pressure_bar, comp_wt,
                        fO2_log, warnings):
            return ThermoEnginePayload(
                phases_present=('liquid',),
                phase_masses_kg={'liquid': 1.0},
                liquid_fraction=1.0,
                liquid_composition_wt_pct=dict(solved_liquid),
                activity_coefficients={'Na2O': 0.2},
                fe_redox_split={},
                solved_fO2_log=fO2_log,
            )

    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    backend._thermoengine_transport = FakeTransport()
    backend._vaporock_available = False
    backend._vapor_pressure_table = {
        'Na': {
            'fit_target': 'pure_component_psat',
            'residual_dex': 0.01,
            'confidence_tier': 'high',
            'antoine': {'A': 4.0, 'B': 0.0, 'C': 0.0},
        },
    }

    eq = backend._equilibrate_thermoengine(
        1600.0,
        {
            'SiO2': 45.0,
            'FeO': 18.0,
            'MgO': 9.0,
            'CaO': 11.0,
            'Al2O3': 12.0,
            'Na2O': 4.0,
            'K2O': 1.0,
        },
        -7.96,
        1e-6,
    )

    assert eq.status == 'ok'
    assert eq.diagnostics.get('backend_status') != 'out_of_domain'
    assert eq.diagnostics['vapor_pressure_backend_status'] == 'not_attempted'
    assert (
        eq.diagnostics['vapor_pressure_backend_status_reason']
        == 'vaporock_unavailable_not_attempted'
    )
    assert 'vapor_pressure_fallback_source' not in eq.diagnostics
    assert 'authoritative_for_requested_vapor_pressure' not in eq.diagnostics
    assert eq.vapor_pressures_Pa == {'Na': pytest.approx(2000.0)}
    assert eq.vapor_pressures_source == {
        'Na': 'thermoengine:legacy_pure_component_estimate',
    }


def test_vapor_pressure_diagnostics_marks_not_attempted_on_empty_pressures():
    # t-121 empty-pressures gap: when VapoRock is unavailable AND pressures come out empty,
    # the facet backend_status must STILL be 'not_attempted' so the operator panel is not
    # stuck at 'n/a' (indistinguishable from an authoritative VapoRock-succeeded result).
    backend = AlphaMELTSBackend()
    backend._vaporock_available = False

    payload = backend._vapor_pressure_diagnostics(
        diagnostics={},
        pressures={},                    # empty — e.g. no volatile species in the melt
        source='antoine_internal',       # NOT an antoine_fallback_from_vaporock source
    )

    assert payload['vapor_pressure_backend_status'] == 'not_attempted'
    assert (
        payload['vapor_pressure_backend_status_reason']
        == 'vaporock_unavailable_not_attempted'
    )


def test_imposed_fo2_failed_status_reaches_typed_not_converged(monkeypatch):
    from engines.alphamelts.thermoengine import ThermoEngineNotConvergedError
    from simulator.engine_pool import EngineWorkerRemoteError
    from simulator.melt_backend.thermoengine import ThermoEngineBackend
    import tests.test_alphamelts_provider as provider_tests

    monkeypatch.setattr(
        'simulator.fe_redox.kress91_split',
        lambda **_kwargs: {'fe3': 0.2},
    )

    class Model:
        def set_bulk_composition(self, _bulk):
            return None

        def equilibrate_tp(self, *_args, **_kwargs):
            return [('failed', 1400.0, 0.1, None)]

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )
    transport._new_melts_model = lambda: Model()
    transport._track_operation_root = lambda *_args: None
    bulk = {'SiO2': 50.0, 'FeO': 10.0, 'Fe2O3': 1.0}
    solve_kwargs = dict(
        temperature_C=1400.0,
        pressure_bar=1.0,
        pressure_mpa=0.1,
        bulk_wt=bulk,
        target_fO2_log=-9.0,
    )

    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='equilibrium status: failed',
    ) as native:
        transport._solve_imposed_fO2(**solve_kwargs)
    assert type(native.value) is ThermoEngineNotConvergedError

    class EmptyModel(Model):
        def equilibrate_tp(self, *_args, **_kwargs):
            return []

    transport._new_melts_model = lambda: EmptyModel()
    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='no equilibration result',
    ) as empty:
        transport._solve_imposed_fO2(**solve_kwargs)
    assert type(empty.value) is ThermoEngineNotConvergedError

    class RaisingModel(Model):
        def equilibrate_tp(self, *_args, **_kwargs):
            raise RuntimeError('native equilibrate failed')

    transport._new_melts_model = lambda: RaisingModel()
    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='RuntimeError: native equilibrate failed',
    ):
        transport._solve_imposed_fO2(**solve_kwargs)

    transport._new_melts_model = lambda: Model()

    class Worker:
        process = object()
        start_count = 1

        def call(self, kwargs):
            try:
                return transport._solve_imposed_fO2(
                    temperature_C=kwargs['temperature_C'],
                    pressure_bar=kwargs['pressure_bar'],
                    pressure_mpa=kwargs['pressure_bar'] / 10.0,
                    bulk_wt=kwargs['comp_wt'],
                    target_fO2_log=kwargs['fO2_log'],
                )
            except Exception as exc:
                raise EngineWorkerRemoteError(
                    type(exc).__name__,
                    str(exc),
                    'native status traceback',
                ) from exc

        def close(self):
            raise AssertionError(
                'row-local nonconvergence must keep the handle'
            )

    transport._worker = Worker()
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    backend._thermoengine_transport = transport
    result = backend.find_liquidus_solidus(
        composition_mol=provider_tests._basalt_species_mol(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=1400.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
    )
    assert result.status == 'not_converged'
    assert any(
        'ThermoEngine equilibrium status: failed' in warning
        for warning in result.warnings
    )
    assert backend._thermoengine_transport is transport
    assert backend.transport_close_count() == 0


def test_echo_conversion_remote_failure_reaches_liquidus_as_not_converged(
    monkeypatch,
):
    from simulator.engine_pool import EngineWorkerRemoteError
    from simulator.melt_backend.thermoengine import ThermoEngineBackend
    import tests.test_alphamelts_provider as provider_tests

    monkeypatch.setattr(
        'simulator.fe_redox.kress91_split',
        lambda **_kwargs: {'fe3': 0.2},
    )

    class Model:
        def set_bulk_composition(self, _bulk):
            return None

        def equilibrate_tp(self, *_args, **_kwargs):
            return [('success', 1400.0, 0.1, object())]

        def get_list_of_phases_in_assemblage(self, _root):
            return ('Liquid',)

        def get_composition_of_phase(self, _root, _phase, _basis):
            return {'SiO2': 50.0, 'FeO': 10.0, 'Fe2O3': 1.0}

    class Chem:
        OXIDE_ORDER = ('SiO2', 'FeO', 'Fe2O3')

        def wt_to_mol_oxide(self, _values):
            raise RuntimeError('review-external-wt-to-mol-failure')

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )
    transport._chem = Chem()
    transport._database = object()
    transport._new_melts_model = lambda: Model()
    transport._track_operation_root = lambda *_args: None

    class Worker:
        process = object()
        start_count = 1

        def call(self, kwargs):
            try:
                return transport._solve_imposed_fO2(
                    temperature_C=kwargs['temperature_C'],
                    pressure_bar=kwargs['pressure_bar'],
                    pressure_mpa=kwargs['pressure_bar'] / 10.0,
                    bulk_wt=kwargs['comp_wt'],
                    target_fO2_log=kwargs['fO2_log'],
                )
            except Exception as exc:
                raise EngineWorkerRemoteError(
                    type(exc).__name__,
                    str(exc),
                    'native conversion traceback',
                ) from exc

        def close(self):
            raise AssertionError(
                'row-local nonconvergence must keep the handle'
            )

    transport._worker = Worker()
    backend = ThermoEngineBackend()
    backend._mode = 'thermoengine'
    backend._thermoengine_transport = transport
    result = backend.find_liquidus_solidus(
        composition_mol=provider_tests._basalt_species_mol(),
        fO2_log=-9.0,
        pressure_bar=1.0,
        min_T_C=1400.0,
        max_T_C=1500.0,
        scan_step_C=100.0,
    )

    assert result.status == 'not_converged'
    assert any(
        'RuntimeError: review-external-wt-to-mol-failure' in warning
        for warning in result.warnings
    )
    assert backend._thermoengine_transport is transport
    assert backend.transport_close_count() == 0


@pytest.mark.parametrize(
    'method_name',
    [
        'get_oxide_names',
        'set_bulk_composition',
        'equilibrate_tp',
        'get_list_of_phases_in_assemblage',
        'get_mass_of_phase',
        'get_composition_of_phase',
        'get_property_of_phase',
        'get_dictionary_of_affinities',
        'get_phase_names',
    ],
)
def test_unconstrained_native_library_failure_is_typed(
    monkeypatch,
    method_name,
):
    from engines.alphamelts.thermoengine import ThermoEngineNotConvergedError

    class FakeMelts:
        def _maybe(self, name):
            if name == method_name:
                raise RuntimeError(f'library failed in {name}')

        def get_oxide_names(self):
            self._maybe('get_oxide_names')
            return ('SiO2', 'Al2O3')

        def set_bulk_composition(self, bulk_wt):
            self._maybe('set_bulk_composition')
            self.bulk_wt = dict(bulk_wt)

        def equilibrate_tp(self, temperature_C, pressure_mpa, *, initialize):
            self._maybe('equilibrate_tp')
            return [('success', temperature_C, pressure_mpa, self)]

        def get_list_of_phases_in_assemblage(self, root):
            self._maybe('get_list_of_phases_in_assemblage')
            return ('Liquid',)

        def get_mass_of_phase(self, root, phase):
            self._maybe('get_mass_of_phase')
            return 1000.0

        def get_composition_of_phase(self, root, phase, basis):
            self._maybe('get_composition_of_phase')
            if basis == 'oxide_wt':
                return {'SiO2': 70.0, 'Al2O3': 30.0}
            return {'SiO2': 0.7, 'Al2O3': 0.3}

        def get_property_of_phase(self, root, phase, property_name):
            self._maybe('get_property_of_phase')
            return 1.0

        def get_dictionary_of_affinities(self, root, sort=False):
            self._maybe('get_dictionary_of_affinities')
            return {}

        def get_phase_names(self):
            self._maybe('get_phase_names')
            return ('Liquid',)

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )
    transport._equilibrate = object()
    transport._liq_phase = object()
    transport._operation_parent = 'parent'
    monkeypatch.setattr(transport, '_new_melts_model', lambda: FakeMelts())
    monkeypatch.setattr(transport, '_clear_operation_palette', lambda: None)
    monkeypatch.setattr(transport, '_echo_log_fO2', lambda *_args, **_kwargs: -9.0)
    monkeypatch.setattr(
        transport,
        '_chemical_potentials_for_phase',
        lambda *_args, **_kwargs: {'SiO2': -1000.0},
    )
    monkeypatch.setattr(
        transport,
        '_activities_from_chemical_potentials',
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(transport, '_fe_redox_split', lambda _comp: {})

    with pytest.raises(
        ThermoEngineNotConvergedError,
        match=f'RuntimeError: library failed in {method_name}',
    ):
        transport._equilibrate_in_process(
            temperature_C=1400.0,
            pressure_bar=1.0,
            comp_wt={'SiO2': 70.0, 'Al2O3': 30.0},
            fO2_log=None,
        )


def test_native_call_preserves_declared_failure():
    from engines.alphamelts.thermoengine import (
        ThermoEngineNotConvergedError,
        _thermoengine_native_call,
    )

    original = ThermoEngineNotConvergedError('already typed')
    with pytest.raises(ThermoEngineNotConvergedError) as captured:
        _thermoengine_native_call(
            lambda: (_ for _ in ()).throw(original)
        )
    assert captured.value is original


def test_thermoengine_model_constructor_failure_is_typed():
    from engines.alphamelts.thermoengine import ThermoEngineNotConvergedError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )
    transport._operation_parent = 'parent'
    transport._equilibrate = types.SimpleNamespace(
        MELTSmodel=lambda **_kwargs: (_ for _ in ()).throw(
            RuntimeError('model init failed')
        )
    )
    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='RuntimeError: model init failed',
    ):
        transport._new_melts_model()


def test_operation_parent_absence_propagates():
    class SealedPhase:
        @property
        def operationParent(self):
            return None

        @operationParent.setter
        def operationParent(self, _value):
            raise AttributeError('sealed')

    phase_wrapper = types.SimpleNamespace(phaseClassInstance=SealedPhase())
    native = types.SimpleNamespace(
        dictionaryOfPhasesInSystem={'Augite': phase_wrapper},
    )
    model = types.SimpleNamespace(melts=native)
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )
    transport._equilibrate = types.SimpleNamespace(
        MELTSmodel=lambda **_kwargs: model,
    )
    transport._operation_parent = 'parent'
    with pytest.raises(RuntimeError, match='operationParent') as captured:
        transport._new_melts_model()
    assert type(captured.value) is RuntimeError


def test_retained_solution_failures_are_typed():
    from engines.alphamelts.thermoengine import ThermoEngineNotConvergedError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )

    def missing_state(_key):
        raise RuntimeError('state lookup failed')

    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='RuntimeError: state lookup failed',
    ):
        transport._retained_solution_chemical_potentials(
            types.SimpleNamespace(
                melts=types.SimpleNamespace(valueForKey_=missing_state),
            ),
            'Spinel',
            expected_components={'chromite': 0.0},
        )

    empty_state = types.SimpleNamespace(phasesInSystem={})
    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='lacks solution phase',
    ):
        transport._retained_solution_chemical_potentials(
            types.SimpleNamespace(
                melts=types.SimpleNamespace(
                    valueForKey_=lambda _key: empty_state,
                ),
            ),
            'Spinel',
            expected_components={'chromite': 0.0},
        )


def test_echo_and_activity_library_failures_are_typed():
    from engines.alphamelts.thermoengine import ThermoEngineNotConvergedError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )
    transport._database = object()
    transport._chem = types.SimpleNamespace(OXIDE_ORDER=('SiO2',))

    class EchoMelts:
        def get_list_of_phases_in_assemblage(self, _root):
            raise RuntimeError('echo phases failed')

    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='RuntimeError: echo phases failed',
    ):
        transport._echo_log_fO2(
            EchoMelts(),
            object(),
            temperature_C=1400.0,
            pressure_bar=1.0,
        )

    class LiquidPhase:
        endmember_names = ('SiO2',)

        def chem_potential(self, *_args, **_kwargs):
            raise RuntimeError('chem potential failed')

    transport._liq_phase = LiquidPhase()
    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='RuntimeError: chem potential failed',
    ):
        transport._activities_from_chemical_potentials(
            temperature_C=1400.0,
            pressure_bar=1.0,
            component_mole_fraction={'SiO2': 1.0},
            comp_wt={'SiO2': 100.0},
        )


def test_cold_worker_missing_loader_is_typed_absence(monkeypatch):
    import simulator.melt_backend.alphamelts as alphamelts_module
    from engines.alphamelts.petthermo import _PetThermoToolsUnavailable
    from simulator.engine_pool import EngineWorkerRemoteError

    monkeypatch.setattr(
        alphamelts_module.importlib,
        'import_module',
        lambda _name: types.SimpleNamespace(),
    )
    sent = []

    class Connection:
        def send(self, message):
            sent.append(message)

        def close(self):
            return None

    alphamelts_module._run_petthermotools_worker(
        Connection(),
        'equilibrate_MELTS',
        1,
        (),
        {},
    )
    assert sent[0][0] == 'error'
    assert sent[0][1] == '_PetThermoToolsUnavailable'
    assert 'MELTSdynamic loader not found' in sent[0][2]

    backend = AlphaMELTSBackend()
    _select_python_api_for_test(backend)

    class Worker:
        def call(self, _request, **_kwargs):
            raise EngineWorkerRemoteError(
                '_PetThermoToolsUnavailable',
                'MELTSdynamic loader not found',
                'child traceback',
            )

    backend._pet_worker = Worker()
    with pytest.raises(
        _PetThermoToolsUnavailable,
        match='loader not found',
    ):
        backend._run_petthermotools_isolated('equilibrate_MELTS')


def test_chemical_potential_library_failure_and_missing_components_are_typed():
    from engines.alphamelts.thermoengine import ThermoEngineNotConvergedError

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )

    class Melts:
        def get_thermo_properties_of_phase_components(self, *_args, **_kwargs):
            raise RuntimeError('mu lookup failed')

    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='RuntimeError: mu lookup failed',
    ):
        transport._chemical_potentials_for_phase(Melts(), 'root', 'Spinel')

    class Vector:
        def __init__(self, values):
            self.values = values

        def pointerToDouble(self):
            return self.values

    class Component:
        def __init__(self, name):
            self.phaseName = name

    class Phase:
        phaseName = 'Spinel'

        def convertElementsToMoles_(self, _elements):
            return Vector([1.0])

        def getChemicalPotentialFromMolesOfComponents_andT_andP_(
            self, _moles, _temperature, _pressure,
        ):
            return Vector([-1.0])

        def numberOfSolutionComponents(self):
            return 1

        def componentAtIndex_(self, _index):
            return Component('chromite')

    phase = Phase()
    wrapper = types.SimpleNamespace(
        phaseClassInstance=phase,
        bulkCompositionInElements=Vector([1.0]),
    )
    state = types.SimpleNamespace(
        phasesInSystem={'Spinel': wrapper},
        T=1400.0,
        P=1.0,
    )
    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='lack: hercynite',
    ):
        transport._retained_solution_chemical_potentials(
            types.SimpleNamespace(
                melts=types.SimpleNamespace(
                    valueForKey_=lambda _key: state,
                ),
            ),
            'Spinel',
            expected_components={'chromite': 0.0, 'hercynite': 0.0},
        )


def test_redox_state_library_failure_is_typed():
    from engines.alphamelts.thermoengine import ThermoEngineNotConvergedError

    class Chem:
        OXIDE_ORDER = ('Fe2O3',)

        def wt_to_mol_oxide(self, values):
            return values

    class Database:
        def redox_state(self, *_args, **_kwargs):
            raise RuntimeError('redox failed')

    class Melts:
        def get_list_of_phases_in_assemblage(self, _root):
            return ('Liquid',)

        def get_composition_of_phase(self, _root, _phase, _basis):
            return {'Fe2O3': 1.0}

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )
    transport._database = Database()
    transport._chem = Chem()
    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='RuntimeError: redox failed',
    ):
        transport._echo_log_fO2(
            Melts(),
            object(),
            temperature_C=1400.0,
            pressure_bar=1.0,
        )


def test_gibbs_energy_library_failure_is_typed():
    from engines.alphamelts.thermoengine import ThermoEngineNotConvergedError

    class LiquidPhase:
        endmember_names = ('SiO2',)

        def chem_potential(self, *_args, **_kwargs):
            return [[-1000.0]]

        def gibbs_energy(self, *_args, **_kwargs):
            raise RuntimeError('gibbs failed')

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=lambda *_args: 1.0,
    )
    transport._liq_phase = LiquidPhase()
    with pytest.raises(
        ThermoEngineNotConvergedError,
        match='RuntimeError: gibbs failed',
    ):
        transport._activities_from_chemical_potentials(
            temperature_C=1400.0,
            pressure_bar=1.0,
            component_mole_fraction={'SiO2': 1.0},
            comp_wt={'SiO2': 100.0},
        )


def test_thermoengine_activity_matches_native_morita_and_pure_limits():
    import numpy as np

    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._initialize_in_process()
    phase = transport._liq_phase
    names = tuple(str(name) for name in phase.endmember_names)
    temperature_K = 1823.0
    pressure_bar = 1.0
    # The oxide-to-MELTS component composition of Morita's 1823 K SiO2 row.
    composition = {
        'SiO2': 0.9112683723462167,
        'CaSiO3': 0.042460533478497556,
        'Al2O3': 0.04627109417528579,
    }
    mol = [composition.get(name, 0.0) for name in names]
    observed = transport._activities_from_chemical_potentials(
        temperature_C=temperature_K - 273.15,
        pressure_bar=pressure_bar,
        component_mole_fraction=composition,
        comp_wt={},
    )['SiO2']
    mu = np.asarray(
        phase.chem_potential(temperature_K, pressure_bar, mol=[mol]), dtype=float
    ).reshape(-1)[names.index('SiO2')]
    pure = [0.0 for _ in names]
    pure[names.index('SiO2')] = 1.0
    mu0 = np.asarray(
        phase.gibbs_energy(temperature_K, pressure_bar, mol=[pure]), dtype=float
    ).reshape(-1)[0]
    direct = activity_from_chem_potential(float(mu), float(mu0), temperature_K)
    assert observed == pytest.approx(direct, rel=1e-9)
    assert observed == pytest.approx(0.908291549557732, rel=1e-9)

    pure_activity = transport._activities_from_chemical_potentials(
        temperature_C=temperature_K - 273.15,
        pressure_bar=pressure_bar,
        component_mole_fraction={'SiO2': 1.0},
        comp_wt={'SiO2': 100.0},
    )['SiO2']
    # MELTS v1 returns 1.00003004 (1.3e-5 dex) at the pure limit; VapoRock's
    # independent MELTS-v1 path gives 1.0000301. This is engine numerics, so
    # do not normalize through a second reference path. A 1e-4 dex tolerance
    # is negligible beside the 0.1-0.8 dex residuals measured on this rail.
    assert pure_activity == pytest.approx(1.00003004283758, rel=1e-8)
    assert abs(math.log10(pure_activity)) <= 1e-4


@pytest.mark.parametrize(
    ('fraction', 'error_type', 'message'),
    (
        (float('nan'), ThermoEngineNonFiniteField, 'fractions are not finite'),
        (-0.01, thermoengine_module.ThermoEngineNotConvergedError, 'negative value'),
    ),
)
def test_thermoengine_activity_rejects_invalid_endmember_fractions(
    fraction, error_type, message
):
    transport = ThermoEngineTransport(
        model_name='MELTSv1.0.2',
        activity_converter=activity_from_chem_potential,
    )
    transport._liq_phase = types.SimpleNamespace(endmember_names=('SiO2',))
    with pytest.raises(error_type, match=message):
        transport._activities_from_chemical_potentials(
            temperature_C=1400.0,
            pressure_bar=1.0,
            component_mole_fraction={'SiO2': fraction},
            comp_wt={'SiO2': 100.0},
        )


def test_thermoengine_wrong_backend_name_propagates():
    from engines.alphamelts.thermoengine import equilibrate_via_thermoengine

    with pytest.raises(RuntimeError, match='thermoengine'):
        equilibrate_via_thermoengine(
            types.SimpleNamespace(backend_name='alphamelts'),
            temperature_C=1400.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
            composition_mol_by_account={},
            species_formula_registry={},
        )


def test_dead_uppercase_vaporock_stub_is_gone_from_source():
    import simulator.melt_backend.alphamelts as mod

    src = Path(mod.__file__).read_text()
    # The never-worked stub: an uppercase-module import statement and the
    # nonexistent calc_vapor entry point + the old method name.
    assert 'import VapoRock\n' not in src
    assert 'VapoRock.calc_vapor' not in src
    assert 'calc_vapor' not in src
    assert '_get_vaporock_pressures' not in src
