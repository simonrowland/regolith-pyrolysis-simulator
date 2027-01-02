"""The real child protocol, with only the native operations replaced."""
import os
import signal

import pytest

from engines.alphamelts import thermoengine as te
from openvapour.runner.failures import ProtocolError
from simulator.engine_pool import EngineWorkerDied, EngineWorkerTimeout
from simulator.melt_backend.alphamelts import activity_from_chem_potential
from simulator.melt_backend.pure_phase import PurePhaseAccessError, PurePhaseUnknownSymbolError
from simulator.melt_backend.runner_worker import RunnerWorker
from tests.thermoengine_double import empty_registry, install_child

pytestmark = pytest.mark.engine_cache_off
POINT = dict(temperature_C=1200., comp_wt={'SiO2': 50., 'FeO': 10.}, pressure_bar=1.)


@pytest.fixture
def transport(tmp_path):
    adapter = te.ThermoEngineTransport(
        model_name='MELTSv1.0.2', activity_converter=activity_from_chem_potential,
        diagnostic_log_dir=tmp_path,
    )
    assert isinstance(adapter._worker, RunnerWorker)
    yield adapter
    adapter.close()


def test_unregistered(monkeypatch, transport, tmp_path):
    from simulator.backends import BackendSelectionPolicy, BackendUnavailableError, resolve_backend
    from simulator.diagnostic_helpers.binary_pot_battery import open_battery_engine

    empty_registry(monkeypatch, tmp_path)
    command = 'python -m openvapour install thermoengine'
    with pytest.raises(ImportError, match=command):
        transport.initialize()
    ok, message = transport.health_check()
    assert not ok and command in message
    assert transport._worker.process is None
    for policy in BackendSelectionPolicy:
        with pytest.raises(BackendUnavailableError, match=command) as caught:
            resolve_backend('thermoengine', policy)
        assert isinstance(caught.value.__cause__, ImportError)
    handle = open_battery_engine('thermoengine')
    assert not handle.available and command in handle.unavailable_reason


def test_wrong_identity_is_initialization_failure(monkeypatch, transport):
    install_child(monkeypatch, """
from unittest.mock import create_autospec
verify.identity = create_autospec(identity, side_effect=ValueError('engine files differ from the build record'))
""")
    with pytest.raises(RuntimeError, match='ThermoEngine initialization failed'):
        transport.initialize()


@pytest.mark.parametrize('kind', [
    te.ThermoEngineFO2UndefinedError, te.ThermoEngineFO2OmittedError,
    te.ThermoEngineNotConvergedError, te.ThermoEngineNonFiniteField,
    ImportError, ValueError, TimeoutError, RuntimeError,
])
def test_remote_error(monkeypatch, transport, kind):
    install_child(monkeypatch, f"""
def fail(self, **kwargs):
    exc = {'native.' if kind.__name__.startswith('ThermoEngine') else ''}{kind.__name__}('invalid row')
    exc.add_note('last trial')
    exc.evidence = [['FeO', 10.]]
    exc.failure_disposition = 'refused'
    raise exc
native.ThermoEngineSession._equilibrate_in_process = fail
""")
    transport.initialize()
    process = transport._worker.process
    with pytest.raises(kind, match='invalid row') as caught:
        transport.equilibrate(**POINT)
    error = caught.value
    assert type(error) is kind
    assert error.__notes__ == ['last trial']
    assert error.evidence == [['FeO', 10.]]
    assert error.failure_disposition == 'refused'
    assert 'in fail' in error.remote_traceback
    assert process.returncode is not None and transport._worker.process is None


@pytest.mark.parametrize('cause, bounded', [
    *((cause, False) for cause in te.ThermoEngineRefusalCause),
    (te.ThermoEngineRefusalCause.FO2_REQUIRES_IRON, True),
])
def test_refusal(monkeypatch, transport, cause, bounded):
    install_child(monkeypatch, f"""
from functools import partial
serve = partial(serve, max_line_bytes=8192)

def fail(self, *, temperature_C, pressure_bar, comp_wt, fO2_log=None, warnings=()):
    error = native.ThermoEngineOutOfDomainError(
        {cause.value!r}, requested=-8.123456789, solved=-8.234567891,
    )
    if {bounded}:
        error.add_note('x' * 8192)
    raise error
native.ThermoEngineSession._equilibrate_in_process = fail
""")
    transport.initialize()
    with pytest.raises(te.ThermoEngineOutOfDomainError) as caught:
        transport.equilibrate(**POINT)
    error = caught.value
    assert error.cause is cause
    if bounded:
        assert error.remote_traceback == ''
    else:
        assert error.details['requested'] == -8.123456789 and error.details['solved'] == -8.234567891
    legacy = te.reconstruct_thermoengine_out_of_domain_error(str(error))
    assert (error.requested, error.solved) == (legacy.requested, legacy.solved)
    assert te.thermoengine_failure_disposition_from_exception(error).status == te.STATUS_BY_REFUSAL_CAUSE[cause]


def test_inconsistent_status(monkeypatch, transport):
    install_child(monkeypatch, """
def fail(self, **kwargs):
    error = native.ThermoEngineOutOfDomainError('fo2_requires_iron')
    native.STATUS_BY_REFUSAL_CAUSE[error.cause] = 'unavailable'
    raise error
native.ThermoEngineSession._equilibrate_in_process = fail
""")
    transport.initialize()
    with pytest.raises(ProtocolError, match='failure status'):
        transport.equilibrate(**POINT)


@pytest.mark.parametrize('kind', [PurePhaseUnknownSymbolError, PurePhaseAccessError])
def test_pure_phase_error(monkeypatch, transport, kind):
    install_child(monkeypatch, f"""
def fail(self, **kwargs):
    raise native.{kind.__name__}('bad symbol')
native.ThermoEngineSession._pure_phase_values = fail
""")
    transport.initialize()
    with pytest.raises(kind, match='bad symbol'):
        transport.pure_phase_properties('bad', temperature_K=1200., pressure_bar=1.)


@pytest.mark.parametrize('crash', [False, True])
def test_reap_and_restart(monkeypatch, transport, crash):
    install_child(monkeypatch, f"""
def solve(self, **kwargs):
    if kwargs['temperature_C'] == 1200.:
        {'native.os._exit(17)' if crash else 'time.sleep(60)'}
    assert self._seed is None
    return native.ThermoEnginePayload(phases_present=('Liquid',), warnings=kwargs['warnings'])
native.ThermoEngineSession._equilibrate_in_process = solve
""")
    transport.initialize()
    process = transport._worker.process
    with pytest.raises(EngineWorkerDied if crash else EngineWorkerTimeout):
        transport.equilibrate(**POINT, call_timeout_s=1., fO2_log=-8.)
    assert process.returncode == (17 if crash else -signal.SIGKILL)
    with pytest.raises(ChildProcessError):
        os.waitpid(process.pid, os.WNOHANG)
    if not crash:
        assert 'in solve' in transport.diagnostic_log_path.read_text()
    reply = transport.equilibrate(**dict(POINT, temperature_C=1300.), warnings=('input',))
    assert reply.phases_present == ('Liquid',) and reply.warnings == ('input',)
    assert transport._worker.start_count == 2
    process = transport._worker.process
    transport.close()
    transport.close()
    assert process.returncode is not None
