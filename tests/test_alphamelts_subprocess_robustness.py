from __future__ import annotations

import hashlib
import math
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from engines.alphamelts.subprocess_runner import equilibrate_via_subprocess
from simulator.diagnostic_helpers.binary_pot_battery import (
    _OxygenBalanceRefusal,
    _solve_vapor_engine_cell_oxygen_balance,
    classify_equilibrate_outcome,
)
from simulator.melt_backend.alphamelts import (
    ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH,
    ALPHAMELTS_REASON_FO2_CONSTRAINT_INVALID,
    ALPHAMELTS_REASON_SUBPROCESS_DIED,
    ALPHAMELTS_REASON_TIMEOUT,
    AlphaMELTSBackend,
    AlphaMELTSSubprocessContractError,
    AlphaMELTSSubprocessRunMode,
)


def _composition_mol_by_account() -> dict[str, dict[str, float]]:
    return {
        'process.cleaned_melt': {
            'SiO2': 1.0,
            'Al2O3': 0.2,
            'FeO': 0.15,
            'MgO': 0.2,
            'CaO': 0.15,
            'Na2O': 0.05,
        }
    }


def _backend(binary: Path, *, timeout_s: float) -> AlphaMELTSBackend:
    backend = AlphaMELTSBackend()
    backend._mode = 'subprocess'
    backend._binary_path = binary
    backend._timeout_s = timeout_s
    backend._engine_version = 'alphamelts-test-stub'
    return backend


def _run(
    backend: AlphaMELTSBackend,
    composition_mol_by_account: dict[str, dict[str, float]] | None = None,
):
    return equilibrate_via_subprocess(
        backend,
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
        composition_mol_by_account=(
            composition_mol_by_account or _composition_mol_by_account()
        ),
        species_formula_registry={},
        run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
    )


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.skipif(os.name != 'posix', reason='process-group contract is POSIX')
def test_hanging_alphamelts_times_out_kills_group_and_reaps(tmp_path, monkeypatch):
    pid_file = tmp_path / 'alphamelts-pids'
    stub = tmp_path / 'alphamelts'
    stub.write_text(
        '#!/bin/sh\n'
        'sleep 60 &\n'
        'child=$!\n'
        'printf "%s %s\\n" "$$" "$child" > "$ALPHAMELTS_TEST_PID_FILE"\n'
        'wait "$child"\n'
    )
    stub.chmod(0o755)
    monkeypatch.setenv('ALPHAMELTS_TEST_PID_FILE', str(pid_file))
    backend = _backend(stub, timeout_s=1.0)

    started = time.monotonic()
    result = _run(backend)
    elapsed = time.monotonic() - started

    assert elapsed < 1.2
    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == ALPHAMELTS_REASON_TIMEOUT
    failure = result.diagnostics['subprocess_failure']
    assert failure['timeout_s'] == pytest.approx(1.0)
    assert failure['process_group_killed'] is True
    assert failure['launcher_reaped'] is True
    assert pid_file.is_file()
    pids = [int(value) for value in pid_file.read_text().split()]
    deadline = time.monotonic() + 1.0
    while any(_pid_exists(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not any(_pid_exists(pid) for pid in pids)


@pytest.mark.skipif(os.name != 'posix', reason='signal contract is POSIX')
def test_sigsegv_alphamelts_returns_composition_and_crash_point(tmp_path):
    stub = tmp_path / 'alphamelts'
    stub.write_text('#!/bin/sh\nkill -SEGV $$\n')
    stub.chmod(0o755)
    backend = _backend(stub, timeout_s=1.0)

    result = _run(backend)

    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == (
        ALPHAMELTS_REASON_SUBPROCESS_DIED
    )
    assert result.diagnostics['backend_failure_category'] == 'engine_crash'
    failure = result.diagnostics['subprocess_failure']
    assert failure['stage'] == 'alphamelts_subprocess_execute'
    assert failure['command'] == [str(stub), '1']
    assert failure['returncode'] == -11
    assert failure['signal'] == 'SIGSEGV'
    assert set(failure) <= {
        'stage',
        'command',
        'returncode',
        'signal',
        'stderr_tail',
        'melts_sha256',
        'melts_path',
    }
    try:
        crash_point = result.diagnostics['out_of_domain_crash_point']
        assert crash_point['stage'] == 'alphamelts_subprocess_execute'
        assert crash_point['composition_mol_by_account'] == (
            _composition_mol_by_account()
        )
        assert any('SIGSEGV' in warning for warning in result.warnings)
    finally:
        retained = failure.get('melts_path')
        if isinstance(retained, str):
            Path(retained).unlink(missing_ok=True)


def test_known_crashing_alkali_silica_binary_launches_without_fo2_path(tmp_path):
    """Absolute fO2 on Na2O-SiO2 is gas-only: the binary starts with no path.

    The old pre-launch crash token applied when the resolver wrote
    ``log fo2 path``. High-SiO2 alkali is above the crash floor, so the
    melt calculation is the unconstrained one. Empty stdout then fails
    the parse, which is after launch.
    """
    marker = tmp_path / 'invoked'
    melts_copy = tmp_path / 'input.melts'
    stub = tmp_path / 'alphamelts'
    stub.write_text(
        '#!/bin/sh\n'
        f'cp input.melts "{melts_copy}"\n'
        f'printf invoked > "{marker}"\n'
    )
    stub.chmod(0o755)
    backend = _backend(stub, timeout_s=1.0)
    composition = {
        'process.cleaned_melt': {
            'Na2O': 0.247,
            'SiO2': 0.753,
        }
    }

    with pytest.raises(AlphaMELTSSubprocessContractError) as caught:
        _run(backend, composition)

    assert marker.is_file()
    melts_text = melts_copy.read_text(encoding='utf-8')
    assert 'Log fO2 Path' not in melts_text
    assert 'Log fO2 Offset' not in melts_text
    assert 'Initial Composition: Na2O' in melts_text
    assert 'Initial Composition: SiO2' in melts_text
    assert caught.value.backend_status_reason == 'parse_empty_output'
    assert caught.value.backend_status_reason != (
        ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH
    )


def _assert_k2o_sio2_melt_refusal(result, *, components):
    from simulator.melt_backend.alphamelts import (
        ALPHAMELTS_REASON_K2O_SIO2_MELT_ABORTS,
        _K2O_SIO2_MELT_ABORT_MIN_WT_PCT,
        _K2O_SIO2_MELT_ABORT_PROBE,
    )

    assert result.status == ALPHAMELTS_REASON_K2O_SIO2_MELT_ABORTS
    assert result.diagnostics['backend_status_reason'] == (
        ALPHAMELTS_REASON_K2O_SIO2_MELT_ABORTS
    )
    assert result.diagnostics['backend_failure_category'] == 'out_of_domain'
    assert result.diagnostics['backend_failure_category'] != 'engine_crash'
    guard = result.diagnostics['subprocess_input_guard']
    assert guard['predicate'] == 'k2o_plus_sio2_written_wt_pct'
    assert guard['threshold_wt_pct'] == _K2O_SIO2_MELT_ABORT_MIN_WT_PCT
    assert guard['k2o_plus_sio2_wt_pct'] >= _K2O_SIO2_MELT_ABORT_MIN_WT_PCT
    assert guard['k2o_wt_pct'] > 0.0
    assert guard['sio2_wt_pct'] > 0.0
    assert guard['probe'] == _K2O_SIO2_MELT_ABORT_PROBE
    assert guard['active_components'] == components
    classified, refusal, _engine_reason = classify_equilibrate_outcome(result)
    assert classified == 'refusal'
    assert refusal == ALPHAMELTS_REASON_K2O_SIO2_MELT_ABORTS


def test_k2o_sio2_figure1_moles_refuse_before_subprocess(tmp_path):
    """Figure 1 moles are K2O 0.0722 + SiO2 0.8556. The stub must not start.

    The written melt is 100 wt% K2O+SiO2. The studio-3 probe aborted on
    that file. classify must keep the token.
    """
    marker = tmp_path / 'invoked'
    stub = tmp_path / 'alphamelts'
    stub.write_text(f'#!/bin/sh\nprintf invoked > "{marker}"\n')
    stub.chmod(0o755)
    backend = _backend(stub, timeout_s=1.0)
    composition = {
        'process.cleaned_melt': {
            'K2O': 0.0722,
            'SiO2': 0.8556,
        }
    }

    result = _run(backend, composition)

    assert not marker.exists()
    _assert_k2o_sio2_melt_refusal(result, components=['K2O', 'SiO2'])
    guard = result.diagnostics['subprocess_input_guard']
    assert guard['k2o_plus_sio2_wt_pct'] == pytest.approx(100.0)


@pytest.mark.parametrize(
    ('dopant', 'components'),
    (
        ('Al2O3', ['Al2O3', 'K2O', 'SiO2']),
        ('FeO', ['FeO', 'K2O', 'SiO2']),
    ),
)
def test_k2o_sio2_near_binary_refuses_before_subprocess(
    tmp_path, dopant, components
):
    """Probe cases 3 and 4: 0.5 wt% of a third oxide still aborts.

    K2O 11.6254 + SiO2 87.8746 is 99.5 wt% of the written file. The
    two-oxide guard let these launch.
    """
    marker = tmp_path / 'invoked'
    stub = tmp_path / 'alphamelts'
    stub.write_text(f'#!/bin/sh\nprintf invoked > "{marker}"\n')
    stub.chmod(0o755)
    backend = _backend(stub, timeout_s=1.0)
    composition_kg = {
        'K2O': 11.6254,
        'SiO2': 87.8746,
        dopant: 0.5,
    }

    result = _equilibrate_kg(backend, composition_kg, fO2_log=-9.0)

    assert not marker.exists()
    _assert_k2o_sio2_melt_refusal(result, components=components)
    guard = result.diagnostics['subprocess_input_guard']
    assert guard['k2o_wt_pct'] == pytest.approx(11.6254)
    assert guard['sio2_wt_pct'] == pytest.approx(87.8746)
    assert guard['k2o_plus_sio2_wt_pct'] == pytest.approx(99.5)


def test_k2o_sio2_with_alumina_still_launches(tmp_path):
    """Al2O3 at 0.05 mol is below 99 wt% K2O+SiO2. The stub must start."""
    marker = tmp_path / 'invoked'
    stub = tmp_path / 'alphamelts'
    stub.write_text(f'#!/bin/sh\nprintf invoked > "{marker}"\n')
    stub.chmod(0o755)
    backend = _backend(stub, timeout_s=1.0)
    composition = {
        'process.cleaned_melt': {
            'K2O': 0.0722,
            'SiO2': 0.8556,
            'Al2O3': 0.05,
        }
    }

    with pytest.raises(AlphaMELTSSubprocessContractError) as caught:
        _run(backend, composition)

    assert marker.is_file()
    assert caught.value.backend_status_reason == 'parse_empty_output'


def test_real_subprocess_projection_closes_dry_alkali_silica_oxygen_balance(
    monkeypatch,
):
    import simulator.diagnostic_helpers.binary_pot_battery as battery

    _solve_cell_oxygen_balance = battery._solve_cell_oxygen_balance
    owner_calls = []

    def capture_owner_call(pressure_model, species_metadata, **kwargs):
        result = _solve_cell_oxygen_balance(
            pressure_model,
            species_metadata,
            **kwargs,
        )
        owner_calls.append(
            (pressure_model, species_metadata, dict(kwargs), result)
        )
        return result

    monkeypatch.setattr(
        battery,
        '_solve_cell_oxygen_balance',
        capture_owner_call,
    )

    backend = AlphaMELTSBackend()
    solved_liquid_wt_pct = {'Na2O': 20.0, 'K2O': 20.0, 'SiO2': 60.0}
    temperature_K = 1800.0
    temperature_C = temperature_K - 273.15
    parsed_cells = {}

    def cell_at_po2(pO2_bar: float):
        if pO2_bar in parsed_cells:
            return parsed_cells[pO2_bar]
        requested_fO2_log = math.log10(pO2_bar)
        printed_echo_log = float(f'{requested_fO2_log:.3f}')
        system_output = (
            'System Thermodynamic Data:\n'
            'index Pressure Temperature mass fO2(absolute)\n'
            f'1 1.0 {temperature_C:.6f} 100.0 {printed_echo_log:.3f}\n'
        )
        table_outputs = {
            'System_main_tbl.txt': system_output,
            'Phase_main_tbl.txt': (
                'index 1 Pressure 1.00 Temperature 1526.85 Na2O K2O SiO2\n'
                'liquid1 100.0 0.0 0.0 1.0 0.0 Liquid 20.0 20.0 60.0\n'
            ),
            'Solid_comp_tbl.txt': (
                'Solid Composition:\n'
                'index Pressure Temperature mass Na2O K2O SiO2\n'
                '1 1.00 1526.85 0.000000 ---\n'
            ),
            'Bulk_comp_tbl.txt': (
                'Bulk Composition:\n'
                'index Pressure Temperature mass Na2O K2O SiO2\n'
                '1 1.00 1526.85 100.0 20.0 20.0 60.0\n'
            ),
            'Liquid_comp_tbl.txt': (
                'Liquid Composition:\n'
                'index Pressure Temperature mass Na2O K2O SiO2\n'
                '1 1.00 1526.85 100.0 20.0 20.0 60.0\n'
            ),
        }
        stdout = (
            '<> Stable liquid assemblage achieved.\n'
            'Initial alphaMELTS calculation at: P 1.000000 (bars), '
            f'T {temperature_C:.6f} (C)\n'
            'liquid: Na2O K2O SiO2\n'
            '100.0 g 20.0 20.0 60.0\n'
            'Melt fraction = 1.0\n'
        )
        eq = backend._parse_single_point_stdout(
            stdout,
            requested_temperature_C=temperature_C,
            pressure_bar=1.0,
            fO2_log=requested_fO2_log,
            total_input_kg=0.1,
            run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
            system_output=system_output,
            fO2_constraint={
                'path': 'Absolute',
                'offset': float(f'{requested_fO2_log:.12g}'),
            },
            table_outputs=table_outputs,
        )
        assert eq.status == 'ok'
        assert eq.liquid_composition_wt_pct == pytest.approx(
            solved_liquid_wt_pct
        )
        pressures_pa, sources, _diagnostic = (
            backend._builtin_vapor_projection_for_subprocess(eq)
        )
        assert pressures_pa['O'] > 0.0
        assert sources['O'] == 'NASA_CEA_O2_dissociation_equilibrium'
        cell = SimpleNamespace(
            status='ok',
            gas_partial_pressures_Pa=pressures_pa,
            invalid_gas_partial_pressure_components=(),
            requested_fO2_log=getattr(eq, 'requested_fO2_log', None),
            printed_fO2_echo_log=getattr(
                eq,
                'printed_fO2_echo_log',
                eq.fO2_log,
            ),
        )
        parsed_cells[pO2_bar] = cell
        return cell

    pO2_bar, pressures_bar, balance, _cell_fraction, _cell_info = (
        _solve_vapor_engine_cell_oxygen_balance(
            cell_at_po2,
            temperature_K=temperature_K,
            cell_material=None,
            fixed_point_activities=True,
        )
    )

    assert 0.0 < pO2_bar < 1.0
    assert pressures_bar['O'] > 0.0
    assert balance['residual'] < 1e-8

    fresh_cell = cell_at_po2(pO2_bar)
    requested_po2_bar = 10.0 ** float(
        f'{fresh_cell.requested_fO2_log:.12g}'
    )
    printed_echo_po2_bar = 10.0 ** fresh_cell.printed_fO2_echo_log
    assert fresh_cell.gas_partial_pressures_Pa['O2'] / 1.0e5 == pytest.approx(
        requested_po2_bar,
        rel=1e-12,
    )
    assert abs(math.log10(requested_po2_bar) - fresh_cell.printed_fO2_echo_log) > 0.0
    assert fresh_cell.gas_partial_pressures_Pa['O2'] / 1.0e5 != pytest.approx(
        printed_echo_po2_bar,
        rel=1e-10,
    )
    assert owner_calls
    fresh_pressure_model, fresh_metadata, fresh_kwargs, _last_owner_result = (
        owner_calls[-1]
    )
    fresh_po2, fresh_pressures, fresh_balance, fresh_wall_fraction, _fresh_info = (
        _solve_cell_oxygen_balance(
            fresh_pressure_model,
            fresh_metadata,
            **fresh_kwargs,
        )
    )

    assert abs(math.log10(fresh_po2) - math.log10(pO2_bar)) <= 1e-12
    assert pressures_bar == fresh_pressures
    assert balance == fresh_balance
    assert _cell_fraction == fresh_wall_fraction
    assert balance['residual'] == fresh_balance['residual']
    assert balance['dominant_O_carriers'] == fresh_balance['dominant_O_carriers']
    assert balance['dominant_metal_carriers'] == fresh_balance[
        'dominant_metal_carriers'
    ]


# t-1469 crash families. Reason strings are the adapter constants' values.
# getattr falls back to that value until the constant exists, so this module
# still collects; the launch assertion is what fails while the guard is absent.
_CAO_SIO2_BINARY_CRASH = 'subprocess_cao_sio2_binary_crash'
_FE_FREE_SILICATE_IMPOSED_FO2_CRASH = (
    'subprocess_fe_free_silicate_imposed_fo2_crash'
)


def _crash_reason(constant_name: str, value: str) -> str:
    import simulator.melt_backend.alphamelts as alphamelts

    published = getattr(alphamelts, constant_name, value)
    assert published == value
    return str(published)


def _marker_backend(tmp_path: Path):
    marker = tmp_path / 'invoked'
    stub = tmp_path / 'alphamelts'
    stub.write_text(f'#!/bin/sh\nprintf invoked > "{marker}"\n')
    stub.chmod(0o755)
    return _backend(stub, timeout_s=1.0), marker


def _launched_then_signaled_backend(tmp_path: Path):
    """Record that the binary started, then die with SIGSEGV.

    A zero-exit stub with empty stdout raises parse_empty_output after
    launch. Positive controls claim the launch-or-refusal boundary, the
    same marker-plus-signal contract as the existing crash test, not a
    parsed assemblage.
    """
    marker = tmp_path / 'invoked'
    stub = tmp_path / 'alphamelts'
    stub.write_text(
        '#!/bin/sh\n'
        f'printf invoked > "{marker}"\n'
        'kill -SEGV $$\n'
    )
    stub.chmod(0o755)
    return _backend(stub, timeout_s=1.0), marker


def _assert_launched_then_signaled(result, marker: Path) -> None:
    assert marker.is_file()
    assert result.diagnostics['backend_status_reason'] == (
        ALPHAMELTS_REASON_SUBPROCESS_DIED
    )
    failure = result.diagnostics['subprocess_failure']
    assert failure['returncode'] == -11
    assert failure['signal'] == 'SIGSEGV'


def _melt(moles: dict[str, float]) -> dict[str, dict[str, float]]:
    return {'process.cleaned_melt': dict(moles)}


def test_cao_sio2_binary_refuses_before_launch_with_imposed_fo2(tmp_path):
    """Ledger family CaO+SiO2 (76 rows). SIGABRT with absolute fO2 imposed.

    Reproduction composition is the lunar row kems-053-stolyarova-1991 at
    1993 K, mole CaO 0.51 / SiO2 0.49 (ledger line 4013276).
    """
    backend, marker = _marker_backend(tmp_path)
    composition = _melt({'CaO': 0.51, 'SiO2': 0.49})

    result = _run(backend, composition)

    assert not marker.exists()
    assert result.status == 'not_converged'
    reason = _crash_reason(
        'ALPHAMELTS_REASON_CAO_SIO2_BINARY_CRASH',
        _CAO_SIO2_BINARY_CRASH,
    )
    assert result.diagnostics['backend_status_reason'] == reason
    assert result.diagnostics['backend_status_reason'] != (
        ALPHAMELTS_REASON_FE_FREE_ABSOLUTE_FO2_CRASH
    )
    assert result.diagnostics['backend_failure_category'] == 'engine_crash'
    guard = result.diagnostics['subprocess_input_guard']
    assert guard['predicate'] == 'two_component_cao_sio2'
    assert guard['matching_scope'] == 'cao_sio2_binary'
    assert guard['independent_of_imposed_fo2'] is True
    assert guard['resolved_fo2_path'] == 'Absolute'
    assert guard['resolved_fo2_offset'] == -9.0
    assert guard['measured_signal'] == 'SIGABRT'
    assert guard['active_components'] == ['CaO', 'SiO2']
    assert 'CaO-SiO2' in result.warnings[0]


def test_cao_sio2_binary_refuses_at_first_oxygen_balance_trial(tmp_path):
    backend, marker = _marker_backend(tmp_path)
    composition = _melt({'CaO': 0.51, 'SiO2': 0.49})
    trials = []

    def trial(po2_bar: float) -> SimpleNamespace:
        trials.append(po2_bar)
        result = equilibrate_via_subprocess(
            backend,
            temperature_C=1993.0 - 273.15,
            pressure_bar=1.0,
            fO2_log=math.log10(po2_bar),
            composition_mol_by_account=composition,
            species_formula_registry={},
            run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
        )
        status, refusal_reason, engine_reason = classify_equilibrate_outcome(result)
        return SimpleNamespace(
            status=status, refusal_reason=refusal_reason, engine_reason=engine_reason,
        )

    with pytest.raises(_OxygenBalanceRefusal) as exc:
        _solve_vapor_engine_cell_oxygen_balance(
            trial, temperature_K=1993.0, cell_material=None, fixed_point_activities=True,
        )

    assert exc.value.reason_code == 'oxygen_balance_no_admitted_bracket:engine_domain_crash'
    assert str(exc.value).endswith(
        f'starting-cell guard refusals: engine_crash: {_CAO_SIO2_BINARY_CRASH}: 31'
    )
    assert trials == [1e-6]
    assert not marker.exists()


@pytest.mark.parametrize('noise', [
    # Every round moves on by a little more than the old limit.
    (0.0, 4e-12, 8e-12, 1.2e-11, 1.6e-11, 2e-11, 2.4e-11, 2.8e-11, 3.2e-11),
    # The second bracket ends on the first root; the fresh root lies just past
    # it, and the next round finds it from the other side.
    (0.0, -8e-13, 1e-13, 1e-13),
])
def test_oxygen_balance_rounds_settle_at_the_inner_solver_precision(monkeypatch, noise):
    """DeMaria 1971 Al2O at 2180 K was lost to both, with a root known to 1e-11 dex."""
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    rounds = []

    def inner(
        pressure_model, species_metadata, *, temperature_K, cell_material,
        oxygen_balance_from_pressure_model=None, bracket=(-30.0, 0.0),
    ):
        low, high = bracket
        root = -4.0545956558 + noise[len(rounds)]
        if not low < root <= high:
            raise _OxygenBalanceRefusal(
                'imcc_gas_oxygen_balance_failed',
                f'oxygen-balance root is not bracketed on ({low}, {high}): '
                'F(low)=-7.2e-05, F(high)=-7.5e-16',
            )
        rounds.append(bracket)
        return 10.0**root, {}, {'bracket': bracket}, 0.0, {}

    monkeypatch.setattr(battery, '_solve_cell_oxygen_balance', inner)
    pO2_bar, *_ = _solve_vapor_engine_cell_oxygen_balance(
        lambda pO2_bar: SimpleNamespace(
            status='ok', gas_partial_pressures_Pa={'O2': pO2_bar * 1e5},
            invalid_gas_partial_pressure_components=(),
        ),
        temperature_K=2180.0, cell_material=None, fixed_point_activities=True,
    )
    assert math.log10(pO2_bar) == pytest.approx(-4.0545956558, abs=1e-10)
    # Rounds until two agree, then a fresh solve confirms the root.
    assert len(rounds) in (3, 4)
    low, high = rounds[-1]
    assert low < math.log10(pO2_bar) < high


def test_cao_sio2_binary_refuses_before_launch_without_imposed_fo2(tmp_path):
    """Same binary SIGABRTs when absolute fO2 is omitted."""
    from simulator.melt_backend.base import REDOX_MODE_NOT_AN_INPUT

    backend, marker = _marker_backend(tmp_path)

    result = backend.equilibrate(
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=None,
        composition_mol={'CaO': 0.51, 'SiO2': 0.49},
        redox_mode=REDOX_MODE_NOT_AN_INPUT,
        subprocess_run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
    )

    assert not marker.exists()
    assert result.status == 'not_converged'
    assert result.diagnostics['backend_status_reason'] == _crash_reason(
        'ALPHAMELTS_REASON_CAO_SIO2_BINARY_CRASH',
        _CAO_SIO2_BINARY_CRASH,
    )
    assert result.diagnostics['backend_failure_category'] == 'engine_crash'
    assert result.diagnostics['subprocess_input_guard']['active_components'] == [
        'CaO',
        'SiO2',
    ]
    assert result.diagnostics['subprocess_input_guard']['resolved_fo2_path'] is None
    assert result.diagnostics['subprocess_input_guard']['resolved_fo2_offset'] is None


@pytest.mark.parametrize(
    ('label', 'moles'),
    (
        ('mullite', {'Al2O3': 0.6, 'SiO2': 0.4}),
        (
            'cas',
            {
                'Al2O3': 0.125891472868,
                'CaO': 0.434108527132,
                'SiO2': 0.44,
            },
        ),
        (
            'hastie',
            {
                'Na2O': 0.1642467099008939,
                'CaO': 0.12814024887559882,
                'SiO2': 0.7076130412235073,
            },
        ),
    ),
)
def test_measured_fe_free_silicate_absolute_fo2_launches_without_path(
    tmp_path,
    label: str,
    moles: dict[str, float],
):
    """Absolute fO2 on these sets is gas-only, so no fO2 path is written.

    mullite: shornikov-1994 / shults-1994, 34 rows.
    cas: stolyarova-1996, 142 rows.
    hastie: kems-020, 3 rows, inside the certified T and SiO2 band.
    A named buffer still refuses before launch; this is the absolute case.
    """
    del label
    melts_copy = tmp_path / 'input.melts'
    marker = tmp_path / 'invoked'
    stub = tmp_path / 'alphamelts'
    stub.write_text(
        '#!/bin/sh\n'
        f'cp input.melts "{melts_copy}"\n'
        f'printf invoked > "{marker}"\n'
    )
    stub.chmod(0o755)
    backend = _backend(stub, timeout_s=1.0)

    with pytest.raises(AlphaMELTSSubprocessContractError) as caught:
        _run(backend, _melt(moles))

    assert marker.is_file()
    melts_text = melts_copy.read_text(encoding='utf-8')
    assert 'Log fO2 Path' not in melts_text
    assert 'Log fO2 Offset' not in melts_text
    for oxide in moles:
        assert f'Initial Composition: {oxide}' in melts_text
    assert caught.value.backend_status_reason == 'parse_empty_output'
    assert caught.value.backend_status_reason != _crash_reason(
        'ALPHAMELTS_REASON_FE_FREE_SILICATE_IMPOSED_FO2_CRASH',
        _FE_FREE_SILICATE_IMPOSED_FO2_CRASH,
    )


@pytest.mark.skipif(os.name != 'posix', reason='signal contract is POSIX')
def test_mgo_sio2_absolute_fo2_is_outside_the_new_matching_scope(tmp_path):
    """Same SIGSEGV trigger, not one of the measured 414 sets, so it still launches."""
    backend, marker = _launched_then_signaled_backend(tmp_path)

    result = _run(backend, _melt({'MgO': 0.5, 'SiO2': 0.5}))

    _assert_launched_then_signaled(result, marker)


@pytest.mark.skipif(os.name != 'posix', reason='signal contract is POSIX')
def test_fe_bearing_control_with_imposed_fo2_still_launches(tmp_path):
    backend, marker = _launched_then_signaled_backend(tmp_path)

    result = _run(backend)

    _assert_launched_then_signaled(result, marker)


@pytest.mark.skipif(os.name != 'posix', reason='signal contract is POSIX')
def test_fe_free_silicate_without_imposed_fo2_still_launches(tmp_path):
    """CAS with absolute fO2 omitted is outside the guard, so it still launches."""
    from simulator.melt_backend.base import REDOX_MODE_NOT_AN_INPUT

    backend, marker = _launched_then_signaled_backend(tmp_path)

    result = backend.equilibrate(
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=None,
        composition_mol={
            'Al2O3': 0.125891472868,
            'CaO': 0.434108527132,
            'SiO2': 0.44,
        },
        redox_mode=REDOX_MODE_NOT_AN_INPUT,
        subprocess_run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
    )

    _assert_launched_then_signaled(result, marker)


_GUARDED_CONTRACT_COMPOSITIONS = (
    ('cas', {'SiO2': 0.5, 'Al2O3': 0.25, 'CaO': 0.25}),
    ('cao_sio2', {'CaO': 0.5, 'SiO2': 0.5}),
)


def _equilibrate_kg(backend, composition_kg, *, fO2_log):
    return backend.equilibrate(
        temperature_C=1400.0,
        composition_kg=composition_kg,
        fO2_log=fO2_log,
        pressure_bar=1.0,
        subprocess_run_mode=AlphaMELTSSubprocessRunMode.ISOTHERMAL,
    )


@pytest.mark.parametrize(
    ('label', 'composition_kg'),
    _GUARDED_CONTRACT_COMPOSITIONS,
)
def test_nonfinite_absolute_fo2_on_guarded_composition_stays_contract_error(
    tmp_path,
    label: str,
    composition_kg: dict[str, float],
):
    """nan absolute fO2 is the existing constraint error, not a native crash."""
    del label
    backend, marker = _marker_backend(tmp_path)

    with pytest.raises(AlphaMELTSSubprocessContractError) as caught:
        _equilibrate_kg(backend, composition_kg, fO2_log=float('nan'))

    assert not marker.exists()
    assert caught.value.backend_status_reason == (
        ALPHAMELTS_REASON_FO2_CONSTRAINT_INVALID
    )
    assert 'absolute fO2_log' in str(caught.value)


@pytest.mark.parametrize(
    ('label', 'composition_kg'),
    _GUARDED_CONTRACT_COMPOSITIONS,
)
def test_fo2_offset_without_buffer_on_guarded_composition_stays_contract_error(
    tmp_path,
    label: str,
    composition_kg: dict[str, float],
):
    """An offset without a buffer stays the existing constraint error."""
    del label
    backend, marker = _marker_backend(tmp_path)
    backend._fo2_offset = 1.0

    with pytest.raises(AlphaMELTSSubprocessContractError) as caught:
        _equilibrate_kg(backend, composition_kg, fO2_log=-9.0)

    assert not marker.exists()
    assert caught.value.backend_status_reason == (
        ALPHAMELTS_REASON_FO2_CONSTRAINT_INVALID
    )
    assert 'fO2_offset requires fO2_buffer' in str(caught.value)


@pytest.mark.parametrize(
    ('buffer', 'resolved_path'),
    (
        ('QFM', 'FMQ'),
        ('NNO', 'NNO'),
    ),
)
def test_resolved_buffer_on_measured_fe_free_silicate_refuses_before_launch(
    tmp_path,
    buffer: str,
    resolved_path: str,
):
    """A resolved buffer is imposed fO2. The same sets SIGSEGV on that path."""
    backend, marker = _marker_backend(tmp_path)
    backend._redox_buffer = buffer
    backend._fo2_offset = 0.0

    result = _equilibrate_kg(
        backend,
        {'SiO2': 0.5, 'CaO': 0.25, 'Al2O3': 0.25},
        fO2_log=-9.0,
    )

    assert not marker.exists()
    reason = _crash_reason(
        'ALPHAMELTS_REASON_FE_FREE_SILICATE_IMPOSED_FO2_CRASH',
        'subprocess_fe_free_silicate_imposed_fo2_crash',
    )
    assert result.diagnostics['backend_status_reason'] == reason
    assert result.diagnostics['backend_failure_category'] == 'engine_crash'
    guard = result.diagnostics['subprocess_input_guard']
    assert guard['predicate'] == 'fe_free_silicate_and_imposed_fo2'
    assert guard['resolved_fo2_path'] == resolved_path
    assert guard['resolved_fo2_offset'] == 0.0
    assert guard['measured_signal'] == 'SIGSEGV'


def test_resolved_buffer_on_cao_sio2_stays_cao_sio2_crash(tmp_path):
    """CaO-SiO2 dies with a resolved buffer too. Invalid fO2 still raises first."""
    backend, marker = _marker_backend(tmp_path)
    backend._redox_buffer = 'QFM'
    backend._fo2_offset = 0.0

    result = _equilibrate_kg(
        backend,
        {'CaO': 0.5, 'SiO2': 0.5},
        fO2_log=-9.0,
    )

    assert not marker.exists()
    assert result.diagnostics['backend_status_reason'] == _crash_reason(
        'ALPHAMELTS_REASON_CAO_SIO2_BINARY_CRASH',
        _CAO_SIO2_BINARY_CRASH,
    )
    guard = result.diagnostics['subprocess_input_guard']
    assert guard['resolved_fo2_path'] == 'FMQ'
    assert guard['resolved_fo2_offset'] == 0.0
    assert guard['independent_of_imposed_fo2'] is True


def _qualification_handle(tmp_path: Path):
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle

    backend, marker = _marker_backend(tmp_path)
    handle = EngineHandle(
        name='alphamelts',
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )
    return handle, marker


def test_qualification_k2o_sio2_keeps_domain_token(tmp_path):
    """Figure 1 SiO2 is outside the certified band. The token must survive."""
    from simulator.diagnostic_helpers.binary_pot_battery import (
        REFUSAL_ENGINE_CRASH,
        REFUSAL_GATE_REFUSED_IN_ADAPTER,
        BinaryPot,
        Po2Request,
        equilibrate_cell,
    )
    from simulator.melt_backend.alphamelts import (
        ALPHAMELTS_REASON_K2O_SIO2_MELT_ABORTS,
    )

    handle, marker = _qualification_handle(tmp_path)
    pot = BinaryPot(
        pot_id='eliezer-figure1',
        kato_1993_table4_system=None,
        why='K2O-SiO2 Figure 1 bulk',
        composition_wt_pct={'K2O': 11.7, 'SiO2': 88.3},
    )

    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1876.17,
        po2=Po2Request(mode='commanded', po2_bar=1.0e-6),
        qualification=True,
        isolated=False,
    )

    assert not marker.exists()
    assert cell.status == 'refusal'
    assert cell.refusal_reason == ALPHAMELTS_REASON_K2O_SIO2_MELT_ABORTS
    assert cell.refusal_reason != REFUSAL_GATE_REFUSED_IN_ADAPTER
    assert cell.refusal_reason != REFUSAL_ENGINE_CRASH
    assert cell.exit_code is None
    assert cell.exit_signal is None
    notice = next(
        item for item in cell.notices if item.get('kind') == 'melts_domain_gate'
    )
    assert 'alphamelts_aborts_k2o_sio2_melt' in ' '.join(
        notice['not_bypassable_from_harness']
    )


def test_qualification_cao_sio2_crash_stays_engine_crash(tmp_path):
    """Lunar T makes the battery set qualification. The crash category must stay."""
    from simulator.diagnostic_helpers.binary_pot_battery import (
        REFUSAL_ENGINE_CRASH,
        BinaryPot,
        Po2Request,
        equilibrate_cell,
    )

    handle, marker = _qualification_handle(tmp_path)
    pot = BinaryPot(
        pot_id='stolyarova-1991-1993k',
        kato_1993_table4_system=None,
        why='lunar CaO-SiO2 oxygen-closure start cell',
        composition_wt_pct={'CaO': 49.2752, 'SiO2': 50.7248},
    )

    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=1993.0,
        po2=Po2Request(mode='commanded', po2_bar=1.0e-6),
        qualification=True,
        isolated=False,
    )

    assert not marker.exists()
    assert cell.status == 'refusal'
    assert cell.refusal_reason == REFUSAL_ENGINE_CRASH
    assert cell.engine_reason == _crash_reason(
        'ALPHAMELTS_REASON_CAO_SIO2_BINARY_CRASH',
        _CAO_SIO2_BINARY_CRASH,
    )
    assert cell.exit_code is None
    assert cell.exit_signal is None


@pytest.mark.parametrize(
    ('pot_id', 'composition_wt_pct'),
    (
        ('cao-tio2', {'CaO': 53.4883, 'TiO2': 46.5117}),
        ('alumina-cao', {'Al2O3': 50.0, 'CaO': 50.0}),
        ('spinel', {'Al2O3': 71.8, 'MgO': 28.2}),
        ('alumina', {'Al2O3': 100.0}),
        ('lime', {'CaO': 100.0}),
    ),
)
def test_qualification_does_not_launch_sio2_free_melt(
    tmp_path,
    pot_id: str,
    composition_wt_pct: dict[str, float],
):
    """SiO2=0 is the basis gate. Qualification must not replace that gate."""
    from engines.domain_reason import OutOfDomainReason
    from simulator.diagnostic_helpers.binary_pot_battery import (
        REFUSAL_GATE_REFUSED_IN_ADAPTER,
        BinaryPot,
        Po2Request,
        equilibrate_cell,
    )

    handle, marker = _qualification_handle(tmp_path)
    pot = BinaryPot(
        pot_id=pot_id,
        kato_1993_table4_system=None,
        why='SiO2-free oxygen-closure start cell',
        composition_wt_pct=composition_wt_pct,
    )

    cell = equilibrate_cell(
        handle,
        pot,
        temperature_K=2278.0,
        po2=Po2Request(mode='commanded', po2_bar=1.0e-6),
        qualification=True,
        isolated=False,
    )

    assert not marker.exists()
    assert cell.status == 'refusal'
    assert cell.refusal_reason == REFUSAL_GATE_REFUSED_IN_ADAPTER
    assert cell.engine_reason == OutOfDomainReason.SILICATE_WINDOW.value
    notice = next(
        item for item in cell.notices if item.get('kind') == 'melts_domain_gate'
    )
    assert 'AlphaMELTSBackend._domain_gate' not in ' '.join(
        notice['bypassable_from_harness']
    )
    assert '_domain_gate' in ' '.join(notice['not_bypassable_from_harness'])


def test_qualification_worker_does_not_launch_sio2_free_melt(tmp_path):
    import json

    from simulator.diagnostic_helpers.binary_pot_battery import (
        run_isolated_cell_worker,
    )

    handle, marker = _qualification_handle(tmp_path)
    payload = run_isolated_cell_worker(
        {
            'pot_id': 'cao-tio2-worker',
            'composition_wt_pct': {'CaO': 53.4883, 'TiO2': 46.5117},
            'why': 'isolated qualification must keep the basis gate',
            'po2': {'mode': 'commanded', 'po2_bar': 1.0e-6},
            'engine': 'alphamelts',
            'qualification': True,
            'temperature_K': 2278.0,
            'timeout_s': 5.0,
            'arm': 'qualification',
        },
        handle=handle,
    )

    rendered = json.dumps(payload, default=str)
    assert not marker.exists()
    assert 'silicate_window' in rendered
    assert 'subprocess_died' not in rendered


def test_qualification_band_miss_with_iron_still_launches(tmp_path):
    """SiO2 outside [30, 80] is notice+run. Removing the bypass must not refuse it."""
    from simulator.diagnostic_helpers.binary_pot_battery import (
        BinaryPot,
        Po2Request,
        equilibrate_cell,
    )

    handle, marker = _qualification_handle(tmp_path)
    pot = BinaryPot(
        pot_id='qual-sio2-20',
        kato_1993_table4_system=None,
        why='band miss that the domain gate admits',
        composition_wt_pct={'SiO2': 20.0, 'FeO': 48.0, 'MgO': 32.0},
    )

    equilibrate_cell(
        handle,
        pot,
        temperature_K=1700.0,
        po2=Po2Request(mode='commanded', po2_bar=1.0e-6),
        qualification=True,
        isolated=False,
    )

    assert marker.exists()


# Last 4000 characters, the isolated-worker signal-death bound
# (simulator/diagnostic_helpers/binary_pot_battery.py crash cell).
_ISOLATED_WORKER_STDERR_TAIL_CHARS = 4000
_CRASH_INPUT_DIR_NAME = 'alphamelts-crash-inputs'


def _aborting_stderr_backend(tmp_path: Path, stderr_text: str):
    """Fake alphaMELTS: record input.melts, write stderr, die with SIGABRT."""
    witness = tmp_path / 'witness.melts'
    stub = tmp_path / 'alphamelts'
    stub.write_text(
        '#!/usr/bin/env python3\n'
        'import os\n'
        'import signal\n'
        'import sys\n'
        'from pathlib import Path\n'
        'Path(os.environ["ALPHAMELTS_TEST_MELTS_WITNESS"]).write_bytes(\n'
        '    Path("input.melts").read_bytes()\n'
        ')\n'
        'sys.stderr.write(os.environ["ALPHAMELTS_TEST_STDERR"])\n'
        'sys.stderr.flush()\n'
        'os.kill(os.getpid(), signal.SIGABRT)\n'
    )
    stub.chmod(0o755)
    return _backend(stub, timeout_s=5.0), stub, witness


def _run_aborting_stub(tmp_path: Path, monkeypatch, stderr_text: str):
    backend, stub, witness = _aborting_stderr_backend(tmp_path, stderr_text)
    monkeypatch.setenv('ALPHAMELTS_TEST_MELTS_WITNESS', str(witness))
    monkeypatch.setenv('ALPHAMELTS_TEST_STDERR', stderr_text)
    result = _run(backend)
    return result, stub, witness


def _assert_subprocess_died_values(result, stub: Path) -> dict:
    assert result.status == 'out_of_domain'
    assert result.diagnostics['backend_status_reason'] == (
        ALPHAMELTS_REASON_SUBPROCESS_DIED
    )
    assert result.diagnostics['backend_failure_category'] == 'engine_crash'
    failure = result.diagnostics['subprocess_failure']
    assert failure['stage'] == 'alphamelts_subprocess_execute'
    assert failure['command'] == [str(stub), '1']
    assert failure['returncode'] == -6
    assert failure['signal'] == 'SIGABRT'
    warning_text = '\n'.join(result.warnings)
    assert 'SIGABRT (returncode -6)' in warning_text
    assert 'TAILMARK' not in warning_text
    return failure


@pytest.mark.skipif(os.name != 'posix', reason='signal contract is POSIX')
def test_negative_returncode_keeps_stderr_tail_and_melts_input(
    tmp_path,
    monkeypatch,
    crash_input_root,
):
    """A signal death keeps a 4000-character stderr tail and the .melts input."""
    stderr_text = 'prefix' + ('x' * 5000) + 'TAILMARK'
    assert len(stderr_text) > _ISOLATED_WORKER_STDERR_TAIL_CHARS
    retained_path = None
    try:
        result, stub, witness = _run_aborting_stub(
            tmp_path,
            monkeypatch,
            stderr_text,
        )
        failure = _assert_subprocess_died_values(result, stub)
        expected_tail = stderr_text[-_ISOLATED_WORKER_STDERR_TAIL_CHARS:]
        assert failure['stderr_tail'] == expected_tail
        assert len(failure['stderr_tail']) == _ISOLATED_WORKER_STDERR_TAIL_CHARS
        assert 'prefix' not in failure['stderr_tail']
        assert witness.is_file()
        witness_bytes = witness.read_bytes()
        digest = hashlib.sha256(witness_bytes).hexdigest()
        assert failure['melts_sha256'] == digest
        retained_path = Path(failure['melts_path'])
        assert retained_path.is_file()
        assert retained_path.read_bytes() == witness_bytes
        assert retained_path.name == f'{digest}.melts'
        assert retained_path.parent == (
            crash_input_root / _CRASH_INPUT_DIR_NAME
        )
    finally:
        if retained_path is not None:
            retained_path.unlink(missing_ok=True)


@pytest.mark.skipif(os.name != 'posix', reason='signal contract is POSIX')
def test_melts_copy_failure_leaves_subprocess_died_refusal_unchanged(
    tmp_path,
    monkeypatch,
):
    """A failed .melts copy must not replace the signal-death refusal."""
    real_mkdir = Path.mkdir

    def refuse_crash_input_dir(self, *args, **kwargs):
        if self.name == _CRASH_INPUT_DIR_NAME:
            raise OSError(13, 'retention disabled')
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', refuse_crash_input_dir)
    stderr_text = 'aborted near the silica-poor corner TAILMARK\n'
    assert len(stderr_text) < _ISOLATED_WORKER_STDERR_TAIL_CHARS
    result, stub, _witness = _run_aborting_stub(
        tmp_path,
        monkeypatch,
        stderr_text,
    )
    failure = _assert_subprocess_died_values(result, stub)
    assert failure['stderr_tail'] == stderr_text
    assert 'melts_sha256' not in failure
    assert 'melts_path' not in failure
    assert 'retention disabled' not in '\n'.join(result.warnings)


@pytest.mark.skipif(os.name != 'posix', reason='signal contract is POSIX')
def test_crash_input_store_keeps_the_two_newest_of_three(
    tmp_path,
    monkeypatch,
    crash_input_root,
):
    """A count cap drops the oldest retained input and leaves the refusal."""
    import simulator.melt_backend.alphamelts as alphamelts

    monkeypatch.setattr(
        alphamelts,
        '_ALPHAMELTS_CRASH_INPUT_MAX_FILES',
        2,
        raising=False,
    )
    stderr_text = 'bounded store\n'
    backend, stub, witness = _aborting_stderr_backend(tmp_path, stderr_text)
    monkeypatch.setenv('ALPHAMELTS_TEST_MELTS_WITNESS', str(witness))
    monkeypatch.setenv('ALPHAMELTS_TEST_STDERR', stderr_text)
    compositions = (
        _melt({
            'SiO2': 1.0, 'Al2O3': 0.2, 'FeO': 0.15,
            'MgO': 0.2, 'CaO': 0.15, 'Na2O': 0.05,
        }),
        _melt({
            'SiO2': 1.1, 'Al2O3': 0.2, 'FeO': 0.15,
            'MgO': 0.2, 'CaO': 0.15, 'Na2O': 0.05,
        }),
        _melt({
            'SiO2': 1.2, 'Al2O3': 0.2, 'FeO': 0.15,
            'MgO': 0.2, 'CaO': 0.15, 'Na2O': 0.05,
        }),
    )
    identities = []
    digests = []
    for index, composition in enumerate(compositions):
        result = _run(backend, composition)
        failure = _assert_subprocess_died_values(result, stub)
        digest = failure['melts_sha256']
        path = Path(failure['melts_path'])
        assert path.is_file()
        digests.append(digest)
        identities.append((
            result.status,
            result.diagnostics['backend_status_reason'],
            result.diagnostics['backend_failure_category'],
            failure['stage'],
            tuple(failure['command']),
            failure['returncode'],
            failure['signal'],
            failure['stderr_tail'],
        ))
        if index < 2:
            stamp = 1_700_000_000 + index
            os.utime(path, (stamp, stamp))
    assert identities[0] == identities[1] == identities[2]
    assert len(set(digests)) == 3
    remaining = {
        path.name
        for path in (crash_input_root / _CRASH_INPUT_DIR_NAME).glob('*.melts')
    }
    assert remaining == {f'{digests[1]}.melts', f'{digests[2]}.melts'}


@pytest.mark.skipif(os.name != 'posix', reason='flock contract is POSIX')
def test_crash_input_publish_and_prune_hold_exclusive_lock(
    tmp_path,
    monkeypatch,
    crash_input_root,
):
    """Pruning runs while the crash-input store's exclusive lock is held."""
    import fcntl

    import simulator.melt_backend.alphamelts as alphamelts

    source = tmp_path / 'input.melts'
    source.write_bytes(b'crash input for lock regression\n')
    directory = crash_input_root / _CRASH_INPUT_DIR_NAME
    lock_path = directory / '.retention.lock'
    real_prune = alphamelts._prune_crash_melt_inputs
    observed = {}

    def check_lock_then_prune(directory_arg, protected):
        assert directory_arg == directory
        with lock_path.open('a+b') as contender:
            try:
                fcntl.flock(
                    contender.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
            except BlockingIOError:
                observed['held'] = True
            else:
                observed['held'] = False
                fcntl.flock(contender.fileno(), fcntl.LOCK_UN)
        real_prune(directory_arg, protected)

    monkeypatch.setattr(
        alphamelts,
        '_prune_crash_melt_inputs',
        check_lock_then_prune,
    )
    digest, retained = alphamelts._retain_crash_melts_input(source)

    assert observed['held'] is True
    assert lock_path.is_file()
    assert not lock_path.match('*.melts')
    assert Path(retained).name == f'{digest}.melts'
    assert Path(retained).is_file()
