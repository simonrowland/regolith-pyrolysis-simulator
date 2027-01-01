"""Native alphaMELTS contract, without an engine installation."""
import fcntl
import os
import subprocess
import sys
import time

import pytest

from openvapour.engines import alphamelts as native


def test_captured_single_point():
    # Captured before extraction with PATH=/bin as the only inherited variable.
    temperature = native.serialize_melts_file_temperature_C(952.377371)
    text = native.melts_text(
        {'SiO2': 87.5, 'FeO': 12.5, 'MgO': .001}, temperature, 1,
        min_wt_pct=.001, fO2_path='Absolute', fO2_offset=-9.12345678901234,
    )
    assert text.encode() == b"""Title: regolith_pyrolysis_simulator
Initial Composition: FeO 12.5000
Initial Composition: SiO2 87.5000
Initial Temperature: 952.377380
Initial Pressure: 1
Log fO2 Path: Absolute
Log fO2 Offset: -9.12345678901
"""
    bound = native.temperature_text(temperature)
    env = {'PATH': '/bin'}
    env.update(native.run_env('MELTS', 0, bound, bound))
    assert list(env.items()) == [
        ('PATH', '/bin'),
        ('ALPHAMELTS_CALC_MODE', 'MELTS'),
        ('ALPHAMELTS_RUN_MODE', 'isobaric'),
        ('ALPHAMELTS_DELTAT', '0'),
        ('ALPHAMELTS_MINT', '952.377380'),
        ('ALPHAMELTS_MAXT', '952.377380'),
        ('ALPHAMELTS_CELSIUS_OUTPUT', 'true'),
    ]


def test_native_success(tmp_path):
    result = native._run_alphamelts_subprocess(
        [sys.executable, '-c', 'print(input())'], cwd=str(tmp_path),
        input='menu\n', timeout=5,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, 'menu\n', '')


def test_native_failure():
    result = native._run_alphamelts_subprocess(
        [sys.executable, '-c', 'import sys; print("failed", file=sys.stderr); sys.exit(7)'],
        timeout=5,
    )
    assert (result.returncode, result.stdout, result.stderr) == (7, '', 'failed\n')


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group contract')
def test_native_timeout_kills_child(tmp_path):
    # The child inherits a file lock. A zombie holds none, so a free lock
    # proves the kill even where init leaves orphans in the process table.
    launcher = """import fcntl, subprocess, sys, time
lock = open('lock', 'w')
fcntl.flock(lock, fcntl.LOCK_EX)
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], pass_fds=(lock.fileno(),))
open('started', 'w').close()
time.sleep(30)
"""
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        native._run_alphamelts_subprocess(
            [sys.executable, '-c', launcher], cwd=str(tmp_path), timeout=4,
        )
    error = caught.value
    assert error.timeout == 4
    assert error.launcher_reaped and error.process_group_killed
    assert error.descendant_containment == 'process_group'
    assert (tmp_path / 'started').exists()
    with (tmp_path / 'lock').open() as lock:
        until = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < until, 'child survived timeout cleanup'
                time.sleep(.02)
