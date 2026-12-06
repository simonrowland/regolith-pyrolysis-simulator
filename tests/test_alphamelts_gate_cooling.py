"""Continuation contracts; native bracket evidence is t-1560 step 1."""
from types import SimpleNamespace
import json
import os
from pathlib import Path
import signal
import subprocess
import time

import pytest

from engines.alphamelts import AlphaMELTSProvider
from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
from simulator.chemistry.kernel.config import normalize_chemistry_kernel_config
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.melt_backend.alphamelts import AlphaMELTSBackend
from simulator.melt_backend.alphamelts import (
    _alphamelts_backend_failure_error,
    _gate_phase_block_for_system_row,
    _require_live_gate_worker,
    ALPHAMELTS_REASON_CALC_MODE_MISMATCH,
)
from simulator.gate_engine import (
    _GateEngineCpuBudgetExceeded,
    _GateEngineEnvironmentRefusal,
    _GateEngineWatchdogTimeout,
)
from simulator.melt_backend.liquidus import EquilibriumCrystallizationPathResult
from simulator.chemistry.kernel import IntentResult
from simulator.accounting.formulas import resolve_species_formula
from simulator.evaporation import EvaporationFluxRefusal
from tests.chemistry.conftest import vapor_pressure_data, feedstocks_data, setpoints_data


def test_alphamelts_is_a_declared_gate_provider():
    assert normalize_chemistry_kernel_config({
        'liquid_fraction_provider': 'alphamelts',
    })['liquid_fraction_provider'] == 'alphamelts'


def _tables(temperature, fraction, *, enthalpy='-100', liquid=True):
    system = ('index Pressure Temperature mass F H S fO2(absolute)\n'
              f'1 1 {temperature} 100 {fraction} {enthalpy} 10 -2\n')
    phases = f'index 1 Pressure 1 Temperature {temperature} SiO2 MgO\n'
    if liquid:
        phases += f'liquid1 {100 * fraction} -100 10 40 1 0 50 50\n'
    if fraction < 1:
        phases += f'olivine1 {100 * (1-fraction)} -100 10 40 1 Mg2SiO4 50 50\n'
    return system, phases


def _write_gate_tables(root, rows):
    system = ['index Pressure Temperature mass F H S fO2(absolute)']
    phases = []
    for row_id, temperature, fraction in rows:
        system.append(
            f'{row_id} 1 {temperature} 100 {fraction} -100 10 -2'
        )
        phases.append(
            f'index {row_id} Pressure 1 Temperature {temperature} SiO2 MgO'
        )
        if fraction > 0:
            phases.append(
                f'liquid1 {100 * fraction} -100 10 40 1 0 50 50'
            )
        if fraction < 1:
            phases.append(
                f'olivine1 {100 * (1 - fraction)} -100 10 40 1 Mg2SiO4 50 50'
            )
    (root / 'System_main_tbl.txt').write_text('\n'.join(system) + '\n')
    (root / 'Phase_main_tbl.txt').write_text('\n'.join(phases) + '\n')


class _FakeGatePipe:
    def __init__(self, fd):
        self._fd = fd

    def fileno(self):
        return self._fd


class _FakeGateStdin:
    def __init__(self, process):
        self.process = process

    def write(self, command):
        self.process.handle_command(command)

    def flush(self):
        pass


class _FakeGateProcess:
    def __init__(self, root, *, mode, clock):
        stdout_read, self._stdout_write = os.pipe()
        stderr_read, self._stderr_write = os.pipe()
        self.stdout = _FakeGatePipe(stdout_read)
        self.stderr = _FakeGatePipe(stderr_read)
        self._stdout_read = stdout_read
        self._stderr_read = stderr_read
        self.stdin = _FakeGateStdin(self)
        self.pid = 991337
        self.returncode = None
        self.root = root
        self.mode = mode
        self.clock = clock
        self.cooling_steps = 0
        self.pending_marker = False
        self._stdout_closed = False
        self._stderr_closed = False
        self.write_stdout('Your choice:')

    def write_stdout(self, value):
        if not self._stdout_closed:
            os.write(self._stdout_write, value.encode())

    def close_stdout(self):
        if not self._stdout_closed:
            os.close(self._stdout_write)
            self._stdout_closed = True

    def release_pending_marker(self):
        self.write_stdout('Successful return from alphamelts\nYour choice:')
        self.pending_marker = False

    def handle_command(self, command):
        if command == '1\ninput.melts\n' and self.mode == 'setup_cpu_runaway':
            self.clock.advance(0.006)
            return
        if command == '1\ninput.melts\n':
            self.write_stdout('Your choice:')
            return
        if command.startswith('4\n'):
            self.cooling_steps += 1
            if self.mode in {'native_signal', 'native_fpe'}:
                native_signal = (
                    signal.SIGFPE
                    if self.mode == 'native_fpe'
                    else signal.SIGABRT
                )
                self.returncode = -native_signal
                self.write_stdout('Your choice:')
                self.close_stdout()
                return
            if self.mode == 'empty_signal':
                self.returncode = -9
                self.close_stdout()
                return
            if self.cooling_steps == 1:
                _write_gate_tables(self.root, [(1, 2200, 1.0)])
                self.write_stdout('Successful return from alphamelts\nYour choice:')
                return
            _write_gate_tables(self.root, [
                (1, 2200, 1.0), (2, 2200, 1.0), (3, 2190, 0.0),
            ])
            if (
                self.mode == 'sub_budget_select_wait'
                and self.cooling_steps == 2
            ):
                self.pending_marker = True
                return
            if self.mode in {
                'completed_marker_over_budget',
                'normal_exit_missing_sample',
            } and self.cooling_steps == 2:
                self.pending_marker = True
                self.clock.advance(
                    0.01 if self.mode == 'normal_exit_missing_sample' else 1.0,
                )
            else:
                self.write_stdout('Successful return from alphamelts\nYour choice:')
            return
        if command == 'x\n':
            if self.mode == 'final_signal':
                self.returncode = -9
            elif self.mode == 'final_native_signal':
                self.returncode = -signal.SIGABRT
            else:
                self.returncode = 0

    def poll(self):
        return self.returncode

    def communicate(self, timeout=None):
        if self.mode == 'normal_exit_missing_sample':
            return 'Successful return from alphamelts\nYour choice:', ''
        return '', ''

    def close(self):
        if not self._stdout_closed:
            self.close_stdout()
        if not self._stderr_closed:
            os.close(self._stderr_write)
            self._stderr_closed = True
        os.close(self._stdout_read)
        os.close(self._stderr_read)


class _FakeGateClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        self.now += 0.001
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _fake_gate_subprocess(monkeypatch, *, mode, clock):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._timeout_s = 0.005
    monkeypatch.setattr(
        backend, '_composition_for_liquidus_finder',
        lambda **_: {'SiO2': 50, 'MgO': 50},
    )
    monkeypatch.setattr(backend, '_apply_engine_commissioning', lambda *a, **k: {})
    active = {
        'process': None,
        'cpu_sample_calls': [],
        'run_calls': [],
        'select_sample_counts': [],
    }

    def process_cpu_seconds(_pid):
        active['cpu_sample_calls'].append(_pid)
        process = active['process']
        if process is None:
            return 0.0
        if process.mode == 'setup_cpu_runaway':
            return 0.006 if len(active['cpu_sample_calls']) > 3 else 0.0
        if process.mode == 'live_missing_sample':
            return None
        if process.pending_marker:
            if process.mode == 'normal_exit_missing_sample':
                process.returncode = 0
                return None
            process.release_pending_marker()
            return 0.006
        return 0.006 if process.cooling_steps >= 2 else 0.0

    def fake_run(args, *, cwd, timeout, interact, **kwargs):
        active['run_calls'].append(args)
        process = _FakeGateProcess(Path(cwd), mode=mode, clock=clock)
        active['process'] = process
        try:
            stdout, stderr = interact(process, clock.monotonic() + timeout)
            return subprocess.CompletedProcess(
                args, process.returncode or 0, stdout, stderr,
            )
        finally:
            process.close()

    monkeypatch.setattr('simulator.melt_backend.alphamelts.time', clock)
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.process_cpu_seconds',
        process_cpu_seconds,
    )
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.ALPHAMELTS_GATE_STEP_WATCHDOG_S',
        0.01,
    )
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.ALPHAMELTS_GATE_PATH_WATCHDOG_S',
        0.02,
    )
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        fake_run,
    )
    backend._test_process_cpu_sample_calls = active['cpu_sample_calls']
    backend._test_gate_run_calls = active['run_calls']
    backend._test_gate_active = active
    return backend


@pytest.mark.parametrize('temperature,fraction,enthalpy,liquid', [
    (950, 0, 'nan', False), (950, 0, '-100', True),
    (960, .1, '-100', False),
])
def test_cooling_row_refuses_nan_or_inconsistent_phases(
    temperature, fraction, enthalpy, liquid,
):
    backend = AlphaMELTSBackend()
    system, phases = _tables(temperature, fraction, enthalpy=enthalpy, liquid=liquid)
    with pytest.raises(ValueError):
        backend._parse_gate_cooling_row(system, phases, temperature_C=temperature,
                                       pressure_bar=1, fO2_log=-2)


def test_cooling_row_keeps_a_checked_zero():
    system, phases = _tables(950, 0, liquid=False)
    point = AlphaMELTSBackend()._parse_gate_cooling_row(
        system, phases, temperature_C=950, pressure_bar=1, fO2_log=-2,
    )
    assert point.temperature_C == 950
    assert point.liquid_fraction == 0


@pytest.mark.parametrize('native_fraction,phase_fraction', [
    (0.0, 0.0), (0.333333, 1 / 3), (1.0, 1.0),
])
def test_cooling_row_native_fraction_numeric_pin(native_fraction, phase_fraction):
    system, phases = _tables(1200, phase_fraction, liquid=phase_fraction > 0)
    system = system.replace(f'100 {phase_fraction} ', f'100 {native_fraction} ')
    point = AlphaMELTSBackend()._parse_gate_cooling_row(
        system, phases, temperature_C=1200, pressure_bar=1, fO2_log=-2,
    )
    # Preserve native table rounding even when phase masses imply more digits.
    assert point.liquid_fraction.hex() == native_fraction.hex()


def test_cooling_row_requires_system_and_finite_phase_thermodynamics():
    backend = AlphaMELTSBackend()
    with pytest.raises(ValueError, match='system header'):
        backend._parse_gate_cooling_row('', '', temperature_C=950, pressure_bar=1, fO2_log=-2)
    system, phases = _tables(950, 0, liquid=False)
    phases = phases.replace('olivine1 100 -100 10', 'olivine1 100 nan 10')
    with pytest.raises(ValueError, match='phase thermodynamics'):
        backend._parse_gate_cooling_row(system, phases, temperature_C=950, pressure_bar=1, fO2_log=-2)


def test_cooling_row_rejects_an_adjacent_printed_fo2_value():
    system, phases = _tables(950, 0, liquid=False)
    system = system.replace('10 -2\n', '10 -2.001\n')
    with pytest.raises(ValueError, match='fO2'):
        AlphaMELTSBackend()._parse_gate_cooling_row(
            system, phases, temperature_C=950, pressure_bar=1, fO2_log=-2,
        )


@pytest.mark.parametrize('reason', [
    'missing_input', 'invalid_input', 'invalid_fo2_log',
    'invalid_pressure_bar', 'non_finite_composition',
])
def test_terminal_input_outcome_pin_before_owner_reuse(reason):
    from simulator.reduced_real_determinism import gate_curve_provider_outcome_for_status

    assert gate_curve_provider_outcome_for_status('ok', {'reason': reason}).value == 'failed'


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize('returncode', (0, 2))
def test_nonnegative_exit_without_rows_is_engine_reported_failure(
    monkeypatch, returncode,
):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._timeout_s = 20
    monkeypatch.setattr(backend, '_composition_for_liquidus_finder', lambda **_: {'SiO2': 50, 'MgO': 50})
    monkeypatch.setattr('simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
                        lambda *a, **kw: subprocess.CompletedProcess(a, returncode, '', ''))
    result = backend.gate_cooling_path(
        pressure_bar=1, fO2_log=-2, composition_mol_by_account={}, species_formula_registry={},
    )
    assert result.status == 'not_converged'
    assert result.diagnostics['reason'] == 'incomplete_cooling_path'
    assert result.solidus_T_C is None
    assert not result.liquid_fraction_path


@pytest.mark.engine_cache_off
def test_completed_prompt_wins_over_cpu_and_step_deadline(monkeypatch):
    clock = _FakeGateClock()
    backend = _fake_gate_subprocess(
        monkeypatch, mode='completed_marker_over_budget', clock=clock,
    )
    result = backend.gate_cooling_path(
        pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
        species_formula_registry={},
    )

    assert result.status == 'ok'
    assert result.solidus_T_C == 2190
    assert result.liquid_fraction_path[0].liquid_fraction == 0


@pytest.mark.engine_cache_off
def test_normal_exit_with_missing_cpu_sample_keeps_completed_path(monkeypatch):
    backend = _fake_gate_subprocess(
        monkeypatch,
        mode='normal_exit_missing_sample',
        clock=_FakeGateClock(),
    )
    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts.reaped_child_cpu_seconds_since',
        lambda _usage_before: 0.001,
    )

    result = backend.gate_cooling_path(
        pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
        species_formula_registry={},
    )

    assert result.status == 'ok'
    assert result.solidus_T_C == 2190
    assert len(backend._test_gate_run_calls) == 1


@pytest.mark.engine_cache_off
def test_live_missing_cpu_sample_is_an_environment_stop(monkeypatch):
    backend = _fake_gate_subprocess(
        monkeypatch, mode='live_missing_sample', clock=_FakeGateClock(),
    )

    with pytest.raises(_GateEngineEnvironmentRefusal) as caught:
        backend.gate_cooling_path(
            pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
            species_formula_registry={},
        )

    assert caught.value.reason == 'gate_engine_cpu_measurement_unavailable'
    assert caught.value.attempt_count == 1
    assert len(backend._test_gate_run_calls) == 1


@pytest.mark.engine_cache_off
def test_setup_menu_cpu_runaway_is_not_converged_without_retry(monkeypatch):
    backend = _fake_gate_subprocess(
        monkeypatch, mode='setup_cpu_runaway', clock=_FakeGateClock(),
    )

    result = backend.gate_cooling_path(
        pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
        species_formula_registry={},
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['reason'] == 'gate_engine_cpu_budget_exceeded'
    assert result.diagnostics['call_kind'] == 'gate_step'
    assert len(backend._test_gate_run_calls) == 1
    assert not {
        'cpu_seconds_consumed', 'call_cpu_seconds', 'call_wall_seconds',
    } & set(result.diagnostics)


@pytest.mark.engine_cache_off
def test_sub_budget_steps_sample_cpu_only_at_step_start(monkeypatch):
    import simulator.melt_backend.alphamelts as alphamelts_module

    backend = _fake_gate_subprocess(
        monkeypatch, mode='sub_budget_select_wait', clock=_FakeGateClock(),
    )
    clock = alphamelts_module.time
    backend._timeout_s = 20.0
    original_selector = alphamelts_module.selectors.DefaultSelector

    class SelectorWithSubBudgetWait(original_selector):
        def select(self, timeout=None):
            process = backend._test_gate_active['process']
            if process is not None and process.pending_marker:
                active = backend._test_gate_active
                active['select_sample_counts'].append(
                    len(active['cpu_sample_calls']),
                )
                clock.advance(0.001)
                if len(active['select_sample_counts']) == 3:
                    process.release_pending_marker()
                    return super().select(0)
                return []
            return super().select(timeout)

    monkeypatch.setattr(
        alphamelts_module.selectors, 'DefaultSelector',
        SelectorWithSubBudgetWait,
    )
    monkeypatch.setattr(
        alphamelts_module, 'range', lambda *_args: (2200, 2190), raising=False,
    )

    result = backend.gate_cooling_path(
        pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
        species_formula_registry={},
    )

    assert result.status == 'ok'
    # One path-start sample, two setup-menu baselines, and one baseline for
    # each execute step. The second step repeatedly waits in select while
    # both wall budgets remain unreachable, so no read-loop sample is needed.
    assert backend._test_process_cpu_sample_calls == [991337] * 5
    assert backend._test_gate_active['select_sample_counts'] == [5, 5, 5]
    assert clock.now < 20.0


@pytest.mark.engine_cache_off
@pytest.mark.parametrize(('mode', 'signal_name'), [
    ('native_signal', 'SIGABRT'),
    ('native_fpe', 'SIGFPE'),
    ('final_native_signal', 'SIGABRT'),
])
def test_native_binary_fault_is_engine_not_converged(
    monkeypatch, mode, signal_name,
):
    backend = _fake_gate_subprocess(
        monkeypatch, mode=mode, clock=_FakeGateClock(),
    )
    result = backend.gate_cooling_path(
        pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
        species_formula_registry={},
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['reason'] == 'incomplete_cooling_path'
    assert f'native {signal_name}' in result.warnings[-1]


def test_binary_fault_signal_set_excludes_external_stops():
    from simulator.melt_backend.base import signal_is_binary_fault

    assert all(signal_is_binary_fault(name) for name in (
        'SIGABRT', 'SIGSEGV', 'SIGBUS', 'SIGFPE', 'SIGILL',
    ))
    assert not any(signal_is_binary_fault(name) for name in (
        'SIGKILL', 'SIGTERM', 'SIGHUP', 'SIGINT', 'SIGPROF',
    ))


@pytest.mark.engine_cache_off
@pytest.mark.parametrize('mode', ('empty_signal', 'final_signal'))
def test_external_signal_is_environment_stop_without_fallback(monkeypatch, mode):
    from simulator.gate_engine import _GateEngineEnvironmentRefusal

    backend = _fake_gate_subprocess(
        monkeypatch, mode=mode, clock=_FakeGateClock(),
    )
    with pytest.raises(_GateEngineEnvironmentRefusal) as caught:
        backend.gate_cooling_path(
            pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
            species_formula_registry={},
        )

    assert caught.value.reason == 'gate_engine_worker_exited'
    assert caught.value.attempt_count == 1
    assert caught.value.cpu_seconds_consumed is None
    assert 'last_call_wall_seconds' not in caught.value.diagnostics
    assert 'last_call_cpu_seconds' not in caught.value.diagnostics


@pytest.mark.engine_cache_off
def test_gate_step_cpu_budget_overrun_returns_flagged_not_converged(monkeypatch):
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._timeout_s = 0.005
    monkeypatch.setattr(
        backend,
        '_composition_for_liquidus_finder',
        lambda **_: {'SiO2': 50, 'MgO': 50},
    )
    monkeypatch.setattr(backend, '_apply_engine_commissioning', lambda *a, **k: {})

    def cpu_overrun(*args, **kwargs):
        cpu_started = time.process_time()
        while time.process_time() - cpu_started < 0.02:
            pass
        raise _GateEngineCpuBudgetExceeded(
            'alphamelts', 0.005, time.process_time() - cpu_started,
            call_kind='gate_step',
        )

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        cpu_overrun,
    )
    result = backend.gate_cooling_path(
        pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
        species_formula_registry={},
    )

    assert result.status == 'not_converged'
    assert result.diagnostics['reason'] == 'gate_engine_cpu_budget_exceeded'
    assert result.diagnostics['backend_status_reason'] == (
        'gate_engine_cpu_budget_exceeded'
    )
    assert result.diagnostics['call_kind'] == 'gate_step'
    assert result.diagnostics['cpu_budget_s'] == pytest.approx(0.005)
    assert not {
        'cpu_seconds_consumed', 'call_cpu_seconds', 'call_wall_seconds',
    } & set(result.diagnostics)


@pytest.mark.engine_cache_off
def test_gate_watchdog_retries_same_alpha_call_then_refuses_environment(
    monkeypatch,
):
    from simulator.gate_engine import _GateEngineEnvironmentRefusal

    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._timeout_s = 0.005
    monkeypatch.setattr(
        backend,
        '_composition_for_liquidus_finder',
        lambda **_: {'SiO2': 50, 'MgO': 50},
    )
    monkeypatch.setattr(backend, '_apply_engine_commissioning', lambda *a, **k: {})
    attempts = []

    def watchdog(*args, **kwargs):
        attempts.append('same-input')
        raise subprocess.TimeoutExpired(args[0], kwargs['timeout'])

    monkeypatch.setattr(
        'simulator.melt_backend.alphamelts._run_alphamelts_subprocess',
        watchdog,
    )

    with pytest.raises(_GateEngineEnvironmentRefusal) as caught:
        backend.gate_cooling_path(
            pressure_bar=1, fO2_log=-2, composition_mol_by_account={},
            species_formula_registry={},
        )

    assert attempts == ['same-input'] * 3
    assert caught.value.attempt_count == 3
    assert caught.value.disposition == 'environment'


def test_killed_cooling_worker_cannot_reach_rh03_partial_table_keyerror():
    killed_process = SimpleNamespace(poll=lambda: -9)
    with pytest.raises(_GateEngineEnvironmentRefusal) as caught:
        _require_live_gate_worker(killed_process)
    assert caught.value.reason == 'gate_engine_worker_exited'
    assert caught.value.attempt_count == 1

    with pytest.raises(ValueError, match='phase block missing for system row 24'):
        _gate_phase_block_for_system_row({}, '24')


@pytest.mark.parametrize('contract_failure', [False, True])
def test_subprocess_gate_uses_reference_pressure(contract_failure):
    calls = []

    def cooling_path(**kw):
        calls.append(kw)
        if contract_failure:
            raise _alphamelts_backend_failure_error(
                ALPHAMELTS_REASON_CALC_MODE_MISMATCH, 'injected ambient mode mismatch',
            )
        return EquilibriumCrystallizationPathResult(
            status='not_converged', diagnostics={'reason': 'incomplete_cooling_path'},
            warnings=('stopped at 1170 C',),
        )

    backend = SimpleNamespace(
        _mode='subprocess', is_available=lambda: True,
        get_engine_version=lambda: 'test',
        gate_cooling_path=cooling_path,
    )
    request = IntentRequest(
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        account_view=ProviderAccountView(
            accounts={'process.cleaned_melt': {'SiO2': 1, 'MgO': 1, 'FeO': .1}},
            species_formula_registry={},
        ),
        temperature_C=1400, pressure_bar=.009, fO2_log=-2,
        control_inputs={},
    )
    result = AlphaMELTSProvider(backend).dispatch(request)
    assert result.status == ('unavailable' if contract_failure else 'not_converged')
    assert calls[0]['pressure_bar'] == 1
    assert result.diagnostic['backend_diagnostics'][
        'physical_overhead_pressure_bar'] == .009
    assert result.diagnostic['backend_diagnostics'][
        'condensed_phase_reference_pressure_bar'] == 1
    assert not result.diagnostic['liquid_fraction_path']
    assert result.diagnostic['solidus_T_C'] is None
    if contract_failure:
        assert result.diagnostic['backend_status_reason'] == ALPHAMELTS_REASON_CALC_MODE_MISMATCH


@pytest.mark.parametrize('bulk,pressure', [('s-type', .009), ('c5', .05)])
def test_live_cooling_bounds_or_incomplete_refusal(bulk, pressure):
    from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload

    backend = AlphaMELTSBackend()
    if not backend.initialize({'mode': 'subprocess'}):
        pytest.skip('live alphaMELTS subprocess unavailable')
    wt = json.loads((Path(__file__).parent / 'fixtures/alphamelts_gate' / f'{bulk}.json').read_text())
    mol = {oxide: value / resolve_species_formula(oxide, {}).molar_mass_g_mol
           for oxide, value in wt.items()}
    request = IntentRequest(
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        account_view=ProviderAccountView(
            accounts={'process.cleaned_melt': mol}, species_formula_registry={},
        ),
        temperature_C=1400, pressure_bar=pressure, fO2_log=-2, control_inputs={},
    )
    try:
        try:
            result = AlphaMELTSProvider(backend).dispatch(request)
        except Exception as exc:
            deterministic_gate_payload(exc)
            raise
    finally:
        backend.close()
    deterministic_gate_payload(result)
    diagnostic = result.diagnostic
    details = diagnostic['backend_diagnostics']
    assert details['physical_overhead_pressure_bar'] == pressure
    assert details['condensed_phase_reference_pressure_bar'] == 1
    if bulk == 's-type':
        assert result.status == 'ok', result
        assert details['solidus_bracket_C'] == [950, 960]
        # Current native continuation output: numeric identity pin before
        # moving boundary selection into its shared liquidus owner.
        assert (diagnostic['solidus_T_C'], diagnostic['liquidus_T_C']) == (950.0, 1630.0)
        assert 950 <= diagnostic['solidus_T_C'] <= 960
        assert diagnostic['liquid_fraction_path'][0]['liquid_fraction'] == 0
    else:
        assert result.status == 'not_converged', result
        assert details['last_completed_temperature_C'] == 1170
        assert details['reason'] == 'incomplete_cooling_path'
        assert diagnostic['solidus_T_C'] is None
        assert not diagnostic['liquid_fraction_path']


@pytest.mark.parametrize('alpha_ok,prior_good', [
    (True, False), (False, False), (False, True), (False, 'alphamelts'), (None, False),
])
def test_gate_order_steps_down_before_hold_or_floor(
    monkeypatch, alpha_ok, prior_good, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from tests.chemistry.test_declared_liquid_fraction_provider import _sim

    sim = _sim('magemin', vapor_pressure_data, feedstocks_data, setpoints_data)
    sim._register_freeze_gate_liquid_fraction_providers()
    magemin, alpha = sim._chem_registry.gate_provider_order
    calls = []

    def dispatch(provider, status, diagnostic):
        def run(request):
            calls.append(provider)
            return IntentResult(intent=request.intent, status=status, diagnostic=diagnostic)
        return run

    monkeypatch.setattr(magemin, 'dispatch', dispatch('magemin', 'not_converged', {
        'backend_status_reason': 'no_convergence',
    }))
    monkeypatch.setattr(alpha, 'dispatch', dispatch('alphamelts', (
        'ok' if alpha_ok else 'unavailable' if alpha_ok is None else 'not_converged'
    ), {
        'solidus_T_C': 950 if alpha_ok else None,
        'liquidus_T_C': 1630 if alpha_ok else None,
        'backend_status_reason': None if alpha_ok else 'incomplete_cooling_path',
        'backend_diagnostics': {'physical_overhead_pressure_bar': .009,
                                'condensed_phase_reference_pressure_bar': 1},
    }))
    if prior_good:
        sim._remember_freeze_gate_provider_curve({
            'source': 'gate_liquid_fraction:fallback:' + (
                'alphamelts-diagnostic' if prior_good == 'alphamelts' else 'magemin-shadow'
            ),
            'solidus_T_C': 1000, 'liquidus_T_C': 1300,
            **({'gate_provider_step_down': {'realized_provider': 'alphamelts-diagnostic'}}
               if prior_good == 'alphamelts' else {}),
            **({'alphamelts_reference_pressure': {
                'physical_overhead_pressure_bar': .05,
                'condensed_phase_reference_pressure_bar': 1,
                'solidus_bracket_C': [1000, 1010],
                'numerical_path_warning': 'original solved path warning',
            }} if prior_good == 'alphamelts' else {}),
        })
    curve = sim._freeze_gate_curve_from_gate_dispatch([], fO2_log=-2)
    assert calls == ['magemin', 'alphamelts']
    notice = curve['gate_provider_step_down']
    assert notice['failed_providers'][0]['provider'] == 'magemin-shadow'
    assert 'no_convergence' in notice['failed_providers'][0]['reason']
    if not prior_good:
        assert curve['alphamelts_reference_pressure']['physical_overhead_pressure_bar'] == .009
    if alpha_ok:
        from simulator.reduced_real_determinism import _is_cacheable_gate_curve

        assert curve['source'] == 'gate_liquid_fraction:fallback:alphamelts-diagnostic'
        assert curve['solidus_T_C'] == 950
        assert notice['realized_provider'] == 'alphamelts-diagnostic'
        assert not _is_cacheable_gate_curve(curve)
    else:
        assert len(notice['failed_providers']) == 2
        assert 'incomplete_cooling_path' in notice['failed_providers'][1]['reason']
        expected = 'held_last_good_curve' if prior_good else 'first_call_kress91_floor_prediction'
        assert curve['gate_provider_refusal']['qualification'] == expected
        assert curve['solidus_T_C'] == (1000 if prior_good else 1200)
        assert curve['gate_provider_refusal']['status'] == 'not_converged'
        if prior_good == 'alphamelts':
            assert notice['realized_provider'] == 'alphamelts-diagnostic'
            solved = curve['alphamelts_reference_pressure']
            assert solved['physical_overhead_pressure_bar'] == .05
            assert solved['solidus_bracket_C'] == [1000, 1010]
            assert solved['numerical_path_warning'] == 'original solved path warning'


def test_primary_gate_timeout_stops_before_provider_step_down(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from tests.chemistry.test_declared_liquid_fraction_provider import _sim

    sim = _sim('magemin', vapor_pressure_data, feedstocks_data, setpoints_data)
    sim._register_freeze_gate_liquid_fraction_providers()
    magemin, alpha = sim._chem_registry.gate_provider_order
    calls = []

    def primary(request):
        calls.append('magemin')
        return IntentResult(intent=request.intent, status='not_converged', diagnostic={
            'backend_status_reason': 'engine_worker_timeout',
        })

    def alternate(request):
        calls.append('alphamelts')
        return IntentResult(intent=request.intent, status='not_converged', diagnostic={
            'backend_status_reason': 'incomplete_cooling_path',
            'backend_diagnostics': {
                'physical_overhead_pressure_bar': .009,
                'condensed_phase_reference_pressure_bar': 1,
                'numerical_path_warning': 'incomplete native path',
            },
        })

    monkeypatch.setattr(magemin, 'dispatch', primary)
    monkeypatch.setattr(alpha, 'dispatch', alternate)
    with pytest.raises(EvaporationFluxRefusal) as caught:
        sim._freeze_gate_curve_from_gate_dispatch([], fO2_log=-2)
    assert calls == ['magemin']
    assert caught.value.reason == 'gate_engine_environment_refusal'
    assert caught.value.diagnostic['disposition'] == 'environment'


def test_magemin_success_does_not_call_alpha(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from tests.chemistry.test_declared_liquid_fraction_provider import _sim

    sim = _sim('magemin', vapor_pressure_data, feedstocks_data, setpoints_data)
    sim._register_freeze_gate_liquid_fraction_providers()
    magemin, alpha = sim._chem_registry.gate_provider_order
    monkeypatch.setattr(magemin, 'dispatch', lambda request: IntentResult(
        intent=request.intent, status='ok', diagnostic={'solidus_T_C': 1000, 'liquidus_T_C': 1300},
    ))
    monkeypatch.setattr(alpha, 'dispatch', lambda _: pytest.fail('MAGEMin success stepped down'))
    curve = sim._freeze_gate_curve_from_gate_dispatch([], fO2_log=-2)
    assert curve['source'] == 'gate_liquid_fraction:fallback:magemin-shadow'
    assert curve['solidus_T_C'] == 1000
    assert curve['liquidus_T_C'] == 1300
    assert 'gate_provider_step_down' not in curve
    assert alpha._backend is None



def test_engine_worker_timeout_outside_planner_stops_without_retry(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from simulator.engine_pool import EngineWorkerTimeout
    from tests.chemistry.test_declared_liquid_fraction_provider import _sim

    sim = _sim('magemin', vapor_pressure_data, feedstocks_data, setpoints_data)
    calls = []
    before = sim.atom_ledger.mol_by_account()

    def dispatch(intent, **kwargs):
        calls.append(intent)
        raise EngineWorkerTimeout('magemin', 150.0, phase='job')

    monkeypatch.setattr(sim, '_dispatch_only', dispatch)
    with pytest.raises(EvaporationFluxRefusal) as caught:
        sim._freeze_gate_curve_from_gate_dispatch([], fO2_log=-2)

    assert calls == [ChemistryIntent.GATE_LIQUID_FRACTION]
    assert caught.value.reason == 'gate_engine_environment_refusal'
    assert caught.value.diagnostic['disposition'] == 'environment'
    assert caught.value.diagnostic['attempt_count'] == 1
    assert sim._freeze_gate_last_good_curve is None
    assert sim.atom_ledger.mol_by_account() == before
