"""Absolute fO2 must be certified by native oxygen potential, not argv algebra."""

from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from simulator.engine_local_config import configured_magemin_binary_path
from simulator.melt_backend.magemin import MAGEMinBackend
import simulator.melt_backend.magemin as magemin_module
from tests.chemistry.conftest import vapor_pressure_data, feedstocks_data, setpoints_data


# t-1561's archived h97 C5 *projected* dispatch, not its earlier bulk snapshot.
_C5 = dict(zip(MAGEMinBackend._IG_BULK_ORDER, (
    55.26659765380637, 16.925820590782514, 13.791407875375269,
    11.278768891141643, 0.0010413653423760171, 0.057574531497528336,
    0.000004786816995217007, 1.8803600403714642, 0.00013047955667813124,
    0.42734694006419893, 0.0,
)))
_BASALT = dict(zip(MAGEMinBackend._IG_BULK_ORDER, (
    49, 14, 11, 9, 11, 0.8, 2.5, 1.5, 2, 0.2, 0,
)))


@pytest.fixture
def live_backend(request):
    binary = configured_magemin_binary_path() or MAGEMinBackend._locate_binary(None)
    if binary is None:
        pytest.skip('compiled MAGEMin unavailable')
    backend = MAGEMinBackend()
    request.addfinalizer(backend.close)
    assert backend.initialize({'binary_path': str(binary), 'warm_worker': False})
    return backend


def _solve(backend, bulk, requested, temperature_C=1500.0):
    return backend.equilibrate(
        temperature_C, composition_kg={'SiO2': 1.0},
        projected_oxide_wt_pct=bulk, fO2_log=requested, pressure_bar=0.05,
    )


@pytest.mark.parametrize('temperature_K', [1200.0, 1723.0, 2273.0])
@pytest.mark.parametrize('pressure_bar', [1.0, 1e-6])
def test_live_absolute_target_uses_independent_native_readback(
    live_backend, monkeypatch, temperature_K, pressure_bar,
):
    native_reads = []
    run = magemin_module.subprocess.run

    def record(*args, **kwargs):
        completed = run(*args, **kwargs)
        path = Path(kwargs['cwd']) / 'output' / '_matlab_output.txt'
        if path.exists():
            match = re.search(r'^log10\(fO2\)\s+(\S+)', path.read_text(), re.M)
            if match:
                native_reads.append(float(match[1]))
        return completed

    monkeypatch.setattr(magemin_module.subprocess, 'run', record)
    result = live_backend.equilibrate(
        temperature_K - 273.15, composition_kg={'SiO2': 1.0},
        projected_oxide_wt_pct=_BASALT, fO2_log=-9.0, pressure_bar=pressure_bar,
    )
    assert native_reads, 'every solve must request native output'
    assert result.diagnostics['solved_fO2_log'] == native_reads[-1]
    assert native_reads[-1] == pytest.approx(-9.0, abs=1e-5)
    assert result.diagnostics['authoritative_for_requested_conditions'] is True
    assert result.diagnostics['fO2_clamped'] is False
    assert result.temperature_C == temperature_K - 273.15
    if temperature_K > 1420:
        assert result.diagnostics['qfm_reference_notice']['kind'] == 'out_of_certified_band'
        assert any('out_of_certified_band' in warning for warning in result.warnings)


@pytest.mark.parametrize('requested', [-8.0, -12.0])
def test_live_c5_nonfinite_native_readback_is_invalid_output(live_backend, requested):
    result = _solve(live_backend, _C5, requested)
    assert result.status == 'unavailable'
    assert result.diagnostics['buffer_phase_present'] is False
    assert result.diagnostics['solved_fO2_log'] is None
    assert result.diagnostics['authoritative_for_requested_conditions'] is False
    assert result.diagnostics['backend_status_reason'] == 'invalid_native_fo2_readback'
    assert result.diagnostics['backend_failure_disposition'] == 'invalid_output'
    assert result.phase_masses_kg == {}
    token = result.diagnostics['native_readback_token']
    notice = result.diagnostics['fO2_control_notice']
    assert token
    assert token in notice['reason']
    assert 'nonfinite' in notice['reason']


def test_fe_free_native_fo2_is_indeterminate_and_successful(monkeypatch):
    from simulator.diagnostic_helpers.binary_pot_battery import (
        load_binary_pots,
    )

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    backend._database = 'ig'
    backend._config = {}
    pots, _metadata = load_binary_pots()
    pot = next(item for item in pots if item.pot_id == 'mgo_sio2_40_60')
    projection = backend._build_db_bulk_projection(pot.composition_wt_pct)
    redox_carriers = backend._DB_FO2_REDOX_CARRIERS[projection.database]
    assert not any(
        projection.composition_wt_pct.get(name, 0.0) > 0.0
        for name in redox_carriers
    )
    native_readback = 12.25

    def run(_args, *, cwd, **kwargs):
        output = Path(cwd) / 'output'
        output.mkdir(exist_ok=True)
        (output / '_matlab_output.txt').write_text(
            f'log10(fO2) {native_readback}\n'
        )
        return SimpleNamespace(returncode=0, stderr='', stdout=(
            'Status : 0 [success]\nPhase : liq\nMode : 1.0\n'
        ))

    monkeypatch.setattr(magemin_module.subprocess, 'run', run)
    temperature_C = 1426.85
    requested = -9.0
    kwargs = {
        'temperature_C': temperature_C,
        'composition_kg': dict(pot.composition_wt_pct),
        'projected_oxide_wt_pct': projection.composition_wt_pct,
        'fO2_log': requested,
        'pressure_bar': 0.05,
    }

    raw = backend.equilibrate(**kwargs)
    assert raw.status == 'ok'
    assert raw.fO2_log is None
    assert 'solved_fO2_log' not in raw.diagnostics
    assert raw.diagnostics['qfm_reference_notice']['kind'] == 'out_of_certified_band'
    notice = raw.diagnostics['fo2_indeterminate_no_redox_carrier']
    assert notice == {
        'database': projection.database,
        'requested_fO2_log': requested,
        'native_readback_fO2_log': native_readback,
        'buffer_phase_present': False,
    }



def test_fe_bearing_native_fo2_buffer_loss_is_out_of_domain_with_phases(
    monkeypatch,
):
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    backend._database = 'ig'
    backend._config = {}
    projection = backend._build_db_bulk_projection(_BASALT)
    redox_carriers = backend._DB_FO2_REDOX_CARRIERS[projection.database]
    assert any(
        projection.composition_wt_pct.get(name, 0.0) > 0.0
        for name in redox_carriers
    )
    native_readback = 12.25

    def run(_args, *, cwd, **kwargs):
        output = Path(cwd) / 'output'
        output.mkdir(exist_ok=True)
        (output / '_matlab_output.txt').write_text(
            f'log10(fO2) {native_readback}\n'
        )
        return SimpleNamespace(returncode=0, stderr='', stdout=(
            'Status : 0 [success]\nPhase : liq\nMode : 1.0\n'
        ))

    monkeypatch.setattr(magemin_module.subprocess, 'run', run)
    result = _solve(backend, projection.composition_wt_pct, -9.0, 1426.85)
    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == 'clamped_operating_point'
    assert 'backend_failure_disposition' not in result.diagnostics
    assert result.diagnostics['buffer_phase_present'] is False
    assert result.phase_masses_kg == {'liq': 1.0}
    notice = result.diagnostics['fO2_control_notice']
    assert notice['requested_fO2_log'] == -9.0
    assert notice['native_fO2_log'] == native_readback


def test_live_liquid_control_keeps_finite_native_value(live_backend):
    result = _solve(live_backend, _C5, -2.0)
    assert result.diagnostics['solved_fO2_log'] == pytest.approx(-5.467, abs=0.01)
    assert result.diagnostics['authoritative_for_requested_conditions'] is False
    notice = result.diagnostics['fO2_control_notice']
    assert notice['requested_fO2_log'] == -2.0
    assert notice['native_fO2_log'] == result.diagnostics['solved_fO2_log']
    assert notice['delta_log10'] == pytest.approx(notice['native_fO2_log'] + 2.0)
    assert result.status != 'ok'


@pytest.mark.parametrize('native', [None, 'nan', '+inf', '-inf', '-8.5'])
def test_subprocess_readback_cannot_self_confirm(monkeypatch, native):
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')

    def run(_args, *, cwd, **kwargs):
        output = Path(cwd) / 'output'
        output.mkdir(exist_ok=True)
        (output / '_matlab_output.txt').write_text(
            '' if native is None else f'log10(fO2) {native}\n'
        )
        return SimpleNamespace(returncode=0, stderr='', stdout=(
            'Status : 0 [success]\nPhase : liq qfm\nMode : 0.99 0.01\n'
        ))

    monkeypatch.setattr(magemin_module.subprocess, 'run', run)
    result = _solve(backend, _BASALT, -9.0, 1449.85)
    assert result.diagnostics['authoritative_for_requested_conditions'] is False
    if native == '-8.5':
        assert result.diagnostics['solved_fO2_log'] == -8.5
        assert result.status == 'out_of_domain'
        assert result.diagnostics['fO2_control_notice']['delta_log10'] == 0.5
        assert result.phase_masses_kg == {'liq': 0.99}
    else:
        assert result.status == 'unavailable'
        assert result.diagnostics['solved_fO2_log'] is None
        expected_reason = (
            'missing_native_fo2_evidence'
            if native is None else 'invalid_native_fo2_readback'
        )
        assert result.diagnostics['backend_status_reason'] == expected_reason
        assert result.phase_masses_kg == {}
        notice = result.diagnostics['fO2_control_notice']
        if native is None:
            assert 'omitted native log10(fO2)' in notice['reason']
        else:
            assert notice['native_readback_token'] == native
            assert 'nonfinite' in notice['reason']
            assert native in notice['reason']


@pytest.mark.parametrize(
    ('native', 'expected_status', 'expected_reason'),
    [
        (None, 'unavailable', 'missing_native_fo2_evidence'),
        ('nan', 'unavailable', 'invalid_native_fo2_readback'),
        ('+inf', 'unavailable', 'invalid_native_fo2_readback'),
        ('-inf', 'unavailable', 'invalid_native_fo2_readback'),
        (-8.5, 'out_of_domain', 'clamped_operating_point'),
    ],
    ids=[
        'missing-native-evidence', 'nan-native-evidence', 'positive-infinity',
        'negative-infinity', 'finite-readback-buffer-loss',
    ],
)
def test_stubbed_equilibrate_splits_missing_evidence_from_buffer_loss(
    monkeypatch, native, expected_status, expected_reason,
):
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    backend._database = 'ig'
    backend._config = {}

    def run(_args, *, cwd, **kwargs):
        output = Path(cwd) / 'output'
        output.mkdir(exist_ok=True)
        if native is not None:
            (output / '_matlab_output.txt').write_text(
                f'log10(fO2) {native}\n'
            )
        return SimpleNamespace(returncode=0, stderr='', stdout=(
            'Status : 0 [success]\nPhase : liq\nMode : 1.0\n'
        ))

    monkeypatch.setattr(magemin_module.subprocess, 'run', run)
    result = _solve(backend, _BASALT, -9.0)

    assert result.status == expected_status
    assert result.diagnostics['backend_status_reason'] == expected_reason
    if expected_status == 'unavailable':
        if native is None:
            assert result.diagnostics['backend_failure_disposition'] == 'missing_evidence'
        else:
            assert result.diagnostics['backend_failure_disposition'] == 'invalid_output'
            assert result.diagnostics['fO2_control_notice']['native_readback_token'] == native
            assert 'nonfinite' in result.diagnostics['fO2_control_notice']['reason']
        assert result.phase_masses_kg == {}
    else:
        assert 'backend_failure_disposition' not in result.diagnostics
        assert result.phase_masses_kg == {'liq': 1.0}
        notice = result.diagnostics['fO2_control_notice']
        assert notice['requested_fO2_log'] == -9.0
        assert notice['native_fO2_log'] == native


@pytest.mark.parametrize('bridge', ['pymagemin', 'julia'])
@pytest.mark.parametrize('native', [None, 'nan', '+inf', '-inf', -8.5, -9.0])
def test_optional_bridge_uses_native_struct_fields(bridge, native):
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = bridge
    raw = dict(fO2=native, ph=['liq', 'qfm'], phases={'liq': {'mass_kg': 1.0}})
    if bridge == 'pymagemin':
        backend._magemin_module = SimpleNamespace(minimize=lambda **kwargs: raw)
    else:
        backend._magemin_module = SimpleNamespace(Main=SimpleNamespace(
            MAGEMin=SimpleNamespace(single_point_minimization=lambda *args: SimpleNamespace(**raw)),
        ))
    result = _solve(backend, _BASALT, -9.0)
    assert result.diagnostics['authoritative_for_requested_conditions'] is (native == -9.0)
    assert result.status == ('ok' if native == -9.0 else (
        'out_of_domain' if native == -8.5 else 'unavailable'
    ))
    if native == -8.5:
        assert result.phase_masses_kg == {'liq': 1.0}
    elif native is None or native in {'nan', '+inf', '-inf'}:
        expected_reason = (
            'missing_native_fo2_evidence'
            if native is None else 'invalid_native_fo2_readback'
        )
        assert result.diagnostics['backend_status_reason'] == expected_reason
        assert result.phase_masses_kg == {}
        if native is not None:
            notice = result.diagnostics['fO2_control_notice']
            assert notice['native_readback_token'] == native
            assert 'nonfinite' in notice['reason']


@pytest.mark.parametrize('bridge', ['pymagemin', 'julia'])
@pytest.mark.parametrize(
    ('bulk', 'expected_status'),
    [
        pytest.param(_BASALT, 'unavailable', id='fe-bearing'),
        pytest.param({'SiO2': 50.0, 'MgO': 50.0}, 'ok', id='fe-free'),
    ],
)
def test_optional_bridge_without_native_fields_still_validates_redox_control(
    bridge, bulk, expected_status,
):
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = bridge
    phases = {'liq': {'mass_kg': 1.0}}
    if bridge == 'pymagemin':
        backend._magemin_module = SimpleNamespace(
            minimize=lambda **kwargs: {'phases': phases},
        )
    else:
        backend._magemin_module = SimpleNamespace(Main=SimpleNamespace(
            MAGEMin=SimpleNamespace(
                single_point_minimization=lambda *args: SimpleNamespace(
                    phases=phases,
                ),
            ),
        ))

    result = _solve(backend, bulk, -9.0)

    assert result.status == expected_status
    if expected_status == 'ok':
        assert result.fO2_log is None
        assert result.diagnostics['fo2_indeterminate_no_redox_carrier'] == {
            'database': 'ig',
            'requested_fO2_log': -9.0,
            'native_readback_fO2_log': None,
            'buffer_phase_present': False,
        }
    else:
        assert result.diagnostics['backend_status_reason'] == 'missing_native_fo2_evidence'
        assert result.diagnostics['backend_failure_disposition'] == 'missing_evidence'
        assert result.diagnostics['solved_fO2_log'] is None
        assert result.diagnostics['authoritative_for_requested_conditions'] is False
        assert result.phase_masses_kg == {}


@pytest.mark.parametrize('second_readback', [-9.0, None])
def test_corrective_resolve_shares_budget_and_requires_fresh_output(
    monkeypatch, second_readback,
):
    backend = MAGEMinBackend()
    backend._binary_path = Path('/fake/MAGEMin')
    clock = [0.0]
    timeouts = []

    def run(_args, *, cwd, timeout, **kwargs):
        timeouts.append(timeout)
        clock[0] += 0.4
        output = Path(cwd) / 'output'
        output.mkdir(exist_ok=True)
        readback = -9.05 if len(timeouts) == 1 else second_readback
        if readback is not None:
            (output / '_matlab_output.txt').write_text(f'log10(fO2) {readback}\n')
        return SimpleNamespace(returncode=0, stderr='', stdout=(
            'Phase : liq qfm\nMode : 0.99 0.01\n'
        ))

    monkeypatch.setattr(magemin_module.subprocess, 'run', run)
    # Patch a module-local clock namespace, never the shared ``time`` module
    # (tests/test_time_patch_isolation.py): other threads read time.monotonic.
    local_time = SimpleNamespace(
        **{name: getattr(magemin_module.time, name)
           for name in dir(magemin_module.time) if not name.startswith('_')}
    )
    local_time.monotonic = lambda: clock[0]
    monkeypatch.setattr(magemin_module, 'time', local_time)
    raw = backend._call_magemin_subprocess(
        bulk_projection=backend._build_db_bulk_projection(_BASALT),
        temperature_C=1449.85, pressure_kbar=0.001, fO2_log=-9.0,
        call_timeout_s=1.0,
    )
    assert timeouts == pytest.approx([1.0, 0.6])
    diagnostics = raw['operating_point_diagnostics']
    assert diagnostics['solved_fO2_log'] == second_readback
    assert diagnostics['authoritative_for_requested_conditions'] is (second_readback is not None)


@pytest.mark.parametrize('prior_good', [False, True])
@pytest.mark.parametrize('requested,native,phases,modes,expected_reason', [
    (-8.0, None, 'liq', '1.0', 'missing_native_fo2_evidence'),
    (-12.0, None, 'liq', '1.0', 'missing_native_fo2_evidence'),
    (-9.0, '-inf', 'liq', '0.9', 'invalid_native_fo2_readback'),
    (-9.0, 'nan', 'liq', '0.9', 'invalid_native_fo2_readback'),
    (-9.0, '+inf', 'liq', '0.9', 'invalid_native_fo2_readback'),
    (-9.0, '-8.5', 'liq qfm', '0.89 0.01', 'clamped_operating_point'),
])
def test_control_readback_status_reaches_gate_hold_or_domain_floor(
    live_backend, monkeypatch, prior_good, requested, native, phases, modes,
    expected_reason,
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from tests.chemistry.test_declared_liquid_fraction_provider import _sim
    from tests.binding_admission_fixtures import register_synthetic_gate_curve_producer
    from engines.magemin.provider import MAGEMinShadowProvider

    sim = _sim('magemin', vapor_pressure_data, feedstocks_data, setpoints_data)
    register_synthetic_gate_curve_producer(sim)

    def run(_args, *, cwd, **kwargs):
        output = Path(cwd) / 'output'
        output.mkdir(exist_ok=True)
        if native is not None:
            (output / '_matlab_output.txt').write_text(f'log10(fO2) {native}\n')
        return SimpleNamespace(returncode=0, stderr='', stdout=(
            f'Status : 0 [success]\nPhase : {phases}\nMode : {modes}\n'
        ))

    monkeypatch.setattr(magemin_module.subprocess, 'run', run)
    failed = live_backend.find_liquidus_solidus(
        projected_oxide_wt_pct=_C5, fO2_log=requested, pressure_bar=0.05,
        min_T_C=1500.0, max_T_C=1550.0, scan_step_C=50.0,
    )
    good = prior_good
    projected = MAGEMinShadowProvider._project_equilibrium(
        failed, mode='subprocess', engine_version='test',
    ).as_diagnostic()

    def dispatch(*_args, **_kwargs):
        if good:
            return SimpleNamespace(status='ok', diagnostic={
                'solidus_T_C': 1000.0, 'liquidus_T_C': 1300.0,
            }, warnings=())
        return SimpleNamespace(status=failed.status, diagnostic=projected,
                               warnings=tuple(failed.warnings))

    monkeypatch.setattr(sim, '_dispatch_only', dispatch)
    if prior_good:
        assert sim._melt_redox_liquidus_gate_curve()['source'] == 'gate_liquid_fraction'
        good = False
        sim.melt.hour += 1
        sim.melt.p_total_mbar += 100.0
    curve = sim._melt_redox_liquidus_gate_curve()
    notice = curve['gate_provider_refusal']
    if expected_reason == 'clamped_operating_point':
        assert notice['qualification'] == 'out_of_domain_kress91_floor_prediction'
    else:
        assert notice['outcome'] == 'failed'
        assert notice['qualification'] == (
            'held_last_good_curve'
            if prior_good
            else 'first_call_kress91_floor_prediction'
        )
        assert notice['reason'] == expected_reason
    diagnostics = failed.diagnostics
    assert diagnostics['backend_status_reason'] == expected_reason
    if expected_reason == 'clamped_operating_point':
        assert failed.status == 'out_of_domain'
    else:
        assert failed.status == 'unavailable'
    if expected_reason == 'invalid_native_fo2_readback':
        control_notice = diagnostics['fO2_control_notice']
        assert control_notice['native_readback_token'] == native
        assert 'nonfinite' in control_notice['reason']
    if native is not None:
        assert diagnostics['magemin_mode_vector_mass_deficit'] is True
        assert diagnostics['magemin_mode_vector_deficit'] == pytest.approx(0.1)
        assert diagnostics['authoritative_for_requested_conditions'] is False
        assert diagnostics['solved_fO2_log'] == (
            None if expected_reason == 'invalid_native_fo2_readback' else -8.5
        )
        assert any('mass deficit=' in warning for warning in failed.warnings)
