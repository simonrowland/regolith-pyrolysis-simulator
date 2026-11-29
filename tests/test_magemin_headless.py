"""MAGEMin launch isolation and captured numeric output contracts."""

import hashlib
import importlib
import multiprocessing
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from inspect import signature
from pathlib import Path

import pytest

import simulator.melt_backend.magemin as magemin
from simulator.melt_backend.base import EquilibriumResult
from simulator.melt_backend.magemin import MAGEMinBackend
from tests.magemin_slot_test_utils import FakeMageminSubprocessSlot


def test_captured_phase_assemblage_numeric_pin():
    stdout = (
        Path(__file__).parent / 'fixtures' / 'magemin'
        / 'lfdrop-diag-1-1700-phase-mode.stdout'
    ).read_text()
    phases = MAGEMinBackend._parse_subprocess_stdout(stdout)
    result = EquilibriumResult(liquid_fraction=0.0)
    MAGEMinBackend()._populate_result(result, {'phases': phases})

    # Pin the captured output before changing launch policy; no physics changes.
    assert result.phases_present == ['liq', 'fsp', 'crst', 'sph']
    assert result.liquid_fraction.hex() == '0x1.6f72127a6f8f9p-1'
    assert {key: value.hex() for key, value in result.phase_masses_kg.items()} == {
        'liq': '0x1.6f7121ab4b72cp-1',
        'fsp': '0x1.aee631f8a0903p-3',
        'crst': '0x1.43fe5c91d14e4p-5',
        'sph': '0x1.0941c8216c615p-5',
    }


@pytest.mark.parametrize('launch', ['version', 'equilibrium', 'pure_phase'])
def test_every_launch_uses_headless_env_and_slot(monkeypatch, tmp_path, launch):
    import simulator.engine_local_config as local_config

    monkeypatch.setenv('DISPLAY', ':99')
    monkeypatch.setenv('MPLBACKEND', 'MacOSX')
    monkeypatch.setenv('OMPI_MCA_btl', 'tcp')
    monkeypatch.setenv('KEEP_MAGEMIN_TEST_VALUE', 'inherited')
    monkeypatch.setattr(local_config, 'cache_version_for', lambda _: None)
    slot = FakeMageminSubprocessSlot()
    seen = []

    def run(args, **kwargs):
        assert slot.active == 1
        env = kwargs['env']
        assert env['OMPI_MCA_btl'] == 'self'
        assert env['OMPI_MCA_pml'] == 'ob1'
        loopback = 'lo0' if magemin.sys.platform == 'darwin' else 'lo'
        assert env['PMIX_MCA_ptl_base_if_include'] == loopback
        assert env['PRTE_MCA_prte_if_include'] == loopback
        assert env['HWLOC_COMPONENTS'] == '-opencl'
        assert env['MPLBACKEND'] == 'Agg'
        assert env['KEEP_MAGEMIN_TEST_VALUE'] == 'inherited'
        assert 'DISPLAY' not in env
        assert os.environ['DISPLAY'] == ':99'
        assert os.environ['OMPI_MCA_btl'] == 'tcp'
        seen.append(args)
        output = Path(kwargs['cwd']) / 'output'
        output.mkdir()
        (output / '_matlab_output.txt').write_text('captured matlab')
        return subprocess.CompletedProcess(
            args, 0, stdout='Phase : liq\nMode : 1.000\n', stderr=''
        )

    monkeypatch.setattr(magemin, '_magemin_subprocess_slot', slot)
    monkeypatch.setattr(magemin.subprocess, 'run', run)
    backend = MAGEMinBackend()
    backend._binary_path = tmp_path / 'MAGEMin'
    backend._config = {'timeout_s': 5}
    if launch == 'version':
        with pytest.warns(UserWarning, match='legacy MAGEMin'):
            backend.get_engine_version()
    elif launch == 'equilibrium':
        backend._call_magemin_subprocess(
            bulk_projection=backend._build_db_bulk_projection(
                {'SiO2': 60.0, 'MgO': 40.0}
            ),
            temperature_C=1200.0,
            pressure_kbar=0.001,
            fO2_log=-8.0,
        )
    else:
        backend._run_pure_phase_probe(
            bulk_wt_ig={'SiO2': 60.0, 'MgO': 40.0},
            temperature_C=1200.0,
            pressure_kbar=0.001,
        )
    assert len(seen) == 1
    assert slot.active == 0
    assert slot.engine_start_marks == [5.0]


def test_version_probe_is_cached_by_binary_and_slot_is_uncapped(
    monkeypatch, tmp_path,
):
    import simulator.engine_local_config as local_config

    monkeypatch.setattr(local_config, 'cache_version_for', lambda _: None)
    monkeypatch.setattr(local_config, 'warn_legacy_once', lambda *_args: None)
    run_calls = []
    slot = FakeMageminSubprocessSlot()

    def run(args, **kwargs):
        run_calls.append((args, kwargs))
        return subprocess.CompletedProcess(
            args, 0, stdout='MAGEMin 1.9.6\n', stderr=''
        )

    monkeypatch.setattr(magemin, '_magemin_subprocess_slot', slot)
    monkeypatch.setattr(magemin.subprocess, 'run', run)
    binary = tmp_path / 'MAGEMin'
    binary.write_bytes(b'fake MAGEMin executable')
    first = MAGEMinBackend()
    first._binary_path = binary
    second = MAGEMinBackend()
    second._binary_path = binary

    assert first.get_engine_version() == 'MAGEMin 1.9.6'
    assert second.get_engine_version() == 'MAGEMin 1.9.6'
    assert len(run_calls) == 1
    assert slot.acquisitions == 1
    assert slot.engine_start_marks == [5.0]


def test_failed_version_probe_is_cached_for_the_process(
    monkeypatch, tmp_path,
):
    import simulator.engine_local_config as local_config

    monkeypatch.setattr(local_config, 'cache_version_for', lambda _: None)
    monkeypatch.setattr(local_config, 'warn_legacy_once', lambda *_args: None)
    binary = tmp_path / 'MAGEMin'
    binary.write_bytes(b'fake MAGEMin executable')
    slot = FakeMageminSubprocessSlot()
    run_calls = []

    def run(args, **kwargs):
        run_calls.append((args, kwargs))
        raise subprocess.TimeoutExpired(args, 5)

    monkeypatch.setattr(magemin, '_magemin_subprocess_slot', slot)
    monkeypatch.setattr(magemin.subprocess, 'run', run)
    first = MAGEMinBackend()
    first._binary_path = binary
    second = MAGEMinBackend()
    second._binary_path = binary

    first_identity = first.get_engine_version()
    assert first_identity == f'MAGEMin subprocess ({binary.resolve()})'
    # A subprocess version-probe timeout is cached for the life of the
    # process. It must not be confused with a slot-acquisition failure.
    assert second.get_engine_version() == first_identity
    assert slot.acquisitions == 1
    assert slot.engine_start_marks == [5.0]
    assert len(run_calls) == 1

    stat = binary.stat()
    version_key = (
        str(binary.resolve()),
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
    )
    stored_identity, stored_failure = (
        magemin._MAGEMIN_ENGINE_VERSION_CACHE[version_key]
    )
    assert stored_identity == first_identity
    assert isinstance(stored_failure, subprocess.TimeoutExpired)


def test_shared_fake_slot_matches_production_contract(monkeypatch, tmp_path):
    fake_slot = FakeMageminSubprocessSlot()
    production_slot = magemin._magemin_subprocess_slot
    assert signature(fake_slot).parameters == signature(production_slot).parameters

    lock_dir = tmp_path / 'magemin-slots'
    lock_path = lock_dir / 'slot.lock'
    monkeypatch.setattr(magemin, '_MAGEMIN_SUBPROCESS_LOCK_DIR', lock_dir)
    monkeypatch.setattr(magemin, '_MAGEMIN_SUBPROCESS_LOCK', lock_path)
    monkeypatch.setattr(magemin, '_magemin_subprocess_slot_count', lambda: 1)

    with fake_slot() as fake_mark:
        assert callable(fake_mark)
        fake_mark(0.5)
    assert fake_slot.engine_start_marks == [0.5]

    with production_slot() as production_mark:
        assert callable(production_mark)
        assert signature(fake_mark).parameters == signature(
            production_mark
        ).parameters
        production_mark(0.75)

    with lock_path.open('a+b') as lock_file:
        metadata = magemin._read_magemin_slot_holder(lock_file)
    assert metadata is not None
    assert metadata['legitimate_envelope_s'] == 0.75


def test_version_probe_propagates_slot_acquire_failure_without_identity_fallback(
    monkeypatch, tmp_path,
):
    import simulator.engine_local_config as local_config

    monkeypatch.setattr(local_config, 'cache_version_for', lambda _: None)
    monkeypatch.setattr(local_config, 'warn_legacy_once', lambda *_args: None)
    binary = tmp_path / 'MAGEMin'
    binary.write_bytes(b'fake MAGEMin executable')
    run_calls = []

    @contextmanager
    def unavailable_slot():
        raise magemin._MAGEMinSubprocessSlotUnavailable(
            'MAGEMin subprocess slot is unavailable: permission denied',
        )
        yield

    def run(args, **kwargs):
        run_calls.append((args, kwargs))
        return subprocess.CompletedProcess(
            args, 0, stdout='MAGEMin 1.9.6\n', stderr=''
        )

    monkeypatch.setattr(magemin, '_magemin_subprocess_slot', unavailable_slot)
    monkeypatch.setattr(magemin.subprocess, 'run', run)
    backend = MAGEMinBackend()
    backend._binary_path = binary

    with pytest.raises(magemin._MAGEMinSubprocessSlotUnavailable) as error:
        backend.get_engine_version()

    assert error.value.exception_type == 'MAGEMinSubprocessSlotUnavailable'
    assert error.value.failure_disposition == 'environment'
    assert run_calls == []
    stat = binary.stat()
    version_key = (
        str(binary.resolve()),
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
    )
    assert version_key not in magemin._MAGEMIN_ENGINE_VERSION_CACHE


def test_version_probe_repeats_when_binary_changes_at_same_path(
    monkeypatch, tmp_path,
):
    import simulator.engine_local_config as local_config

    monkeypatch.setattr(local_config, 'cache_version_for', lambda _: None)
    monkeypatch.setattr(local_config, 'warn_legacy_once', lambda *_args: None)
    binary = tmp_path / 'MAGEMin'
    first_bytes = b'1.9.6'
    binary.write_bytes(first_bytes)
    initial_stat = binary.stat()
    run_calls = []

    def run(args, **kwargs):
        run_calls.append(args)
        runtime_bytes = Path(args[0]).read_bytes()
        version = runtime_bytes.decode('ascii')
        digest = hashlib.sha256(runtime_bytes).hexdigest()
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=f'MAGEMin {version} (runtime sha256={digest})\n',
            stderr='',
        )

    monkeypatch.setattr(magemin.subprocess, 'run', run)
    first = MAGEMinBackend()
    first._binary_path = binary
    second = MAGEMinBackend()
    second._binary_path = binary

    first_version = first.get_engine_version()
    assert second.get_engine_version() == first_version
    assert len(run_calls) == 1
    assert (
        f'runtime sha256={hashlib.sha256(first_bytes).hexdigest()}'
        in first_version
    )

    replacement_bytes = b'2.0.0'
    binary.write_bytes(replacement_bytes)
    # Keep the path, inode, and size fixed so the changed mtime proves re-probing.
    replacement_mtime = max(time.time(), initial_stat.st_mtime + 1)
    os.utime(binary, (replacement_mtime, replacement_mtime))
    replacement_stat = binary.stat()
    assert replacement_bytes != first_bytes
    assert replacement_stat.st_ino == initial_stat.st_ino
    assert replacement_stat.st_size == initial_stat.st_size
    assert replacement_stat.st_mtime_ns != initial_stat.st_mtime_ns

    third = MAGEMinBackend()
    third._binary_path = binary
    replacement_version = third.get_engine_version()

    assert replacement_version != first_version
    assert (
        f'runtime sha256={hashlib.sha256(replacement_bytes).hexdigest()}'
        in replacement_version
    )
    assert len(run_calls) == 2


@pytest.mark.parametrize('value, expected', [(None, 2), ('1', 1), ('4', 4),
                                             ('0', 2), ('bad', 2)])
def test_host_limit_default_and_override(monkeypatch, value, expected):
    monkeypatch.delenv('REGOLITH_MAGEMIN_SLOTS', raising=False)
    monkeypatch.delenv('REGOLITH_MAGEMIN_MAX_CONCURRENCY', raising=False)
    if value is not None:
        monkeypatch.setenv('REGOLITH_MAGEMIN_MAX_CONCURRENCY', value)
    assert magemin._magemin_subprocess_slot_count() == expected


def _parallel_slot_caller(scratch, locks, start, release, full, state, mutex):
    os.environ['TMPDIR'] = scratch
    tempfile.tempdir = None
    module = importlib.reload(magemin)
    # Reload under a different TMPDIR: production paths must still agree.
    assert module._MAGEMIN_SUBPROCESS_LOCK_DIR == Path(
        '/tmp/regolith-pyrolysis-simulator'
    )
    module._MAGEMIN_SUBPROCESS_LOCK_DIR = Path(locks)
    module._MAGEMIN_SUBPROCESS_LOCK = Path(locks) / 'magemin.lock'
    start.wait(timeout=30)
    with module._magemin_subprocess_slot():
        with mutex:
            state[0] += 1
            state[1] = max(state[1], state[0])
            state[2] += 1
            if state[0] == 2:
                full.set()
        try:
            assert release.wait(timeout=30)
        finally:
            with mutex:
                state[0] -= 1


def test_four_processes_share_two_slots_with_distinct_tmpdirs(monkeypatch, tmp_path):
    monkeypatch.delenv('REGOLITH_MAGEMIN_SLOTS', raising=False)
    monkeypatch.delenv('REGOLITH_MAGEMIN_MAX_CONCURRENCY', raising=False)
    ctx = multiprocessing.get_context('spawn')
    start = ctx.Barrier(5, timeout=30)
    release, full = ctx.Event(), ctx.Event()
    state, mutex = ctx.Array('i', [0, 0, 0]), ctx.Lock()
    workers = []
    for index in range(4):
        scratch = tmp_path / str(index)
        scratch.mkdir()
        workers.append(ctx.Process(target=_parallel_slot_caller, args=(
            str(scratch), str(tmp_path / 'locks'), start, release, full,
            state, mutex,
        )))
    try:
        for worker in workers:
            worker.start()
        start.wait()
        assert full.wait(timeout=30)
        time.sleep(0.1)
        with mutex:
            assert list(state) == [2, 2, 2]
        release.set()
        for worker in workers:
            worker.join(timeout=30)
            assert worker.exitcode == 0
        assert list(state) == [0, 2, 4]
    finally:
        release.set()
        for worker in workers:
            if worker.pid is not None:
                worker.join(timeout=5)
                if worker.is_alive():
                    worker.kill()
                    worker.join(timeout=5)


def test_live_phase_and_melt_output_identical_with_headless_env():
    from simulator.melt_backend.alphamelts import _run_alphamelts_subprocess

    backend = MAGEMinBackend()
    binary = backend._resolve_binary_path()
    if binary is None:
        pytest.skip('No compiled MAGEMin binary found')
    args = [str(binary), '--Verb=0', '--db=ig', '--Temp=1200',
            '--Pres=0.001', '--sys_in=wt',
            '--Bulk=49,14,11,9,10,0.8,2.5,1.5,0,0.2,0',
            '--buffer=qfm', '--buffer_n=0']
    outputs = []
    for env in (os.environ.copy(), magemin._magemin_subprocess_env()):
        with magemin._magemin_subprocess_slot():
            with tempfile.TemporaryDirectory() as cwd:
                completed = _run_alphamelts_subprocess(
                    args, cwd=cwd, timeout=30, env=env,
                )
        assert completed.returncode == 0, completed.stderr
        # Runtime timing fields vary; Phase/Mode are the native assemblage bytes.
        phase_bytes = b'\n'.join(
            line for line in completed.stdout.encode().splitlines()
            if line.strip().startswith((b'Phase :', b'Mode '))
        )
        assert phase_bytes
        result = EquilibriumResult(liquid_fraction=0.0)
        backend._populate_result(result, {'phases':
            backend._parse_subprocess_stdout(completed.stdout)})
        assert 'liq' in result.phases_present
        assert result.liquid_fraction > 0
        outputs.append((phase_bytes, result.phase_masses_kg,
                        result.liquid_fraction.hex()))
    assert outputs[0] == outputs[1]
