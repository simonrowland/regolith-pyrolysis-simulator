"""Private API advertised by the test interpreter."""

from pathlib import Path
import sys
from types import SimpleNamespace

from openvapour.engines import petthermotools as pet
from openvapour.runner.process import Runner


def preload():
    methods = ("equilibrate_MELTS", "findLiq_MELTS", "isothermal_decompression")
    entry = SimpleNamespace(version="test api=" + ",".join(methods) + " 0.test",
                            executable=Path(sys.executable), datafile_fingerprint="fixture")
    return pet.Runtime("0.test", methods, Path(__file__), Path(__file__), entry)


CHILD = """
import os, sys, time
from types import SimpleNamespace
from openvapour.engines import petthermotools as pet
from openvapour.install import verify
from openvapour.runner.process import serve

case = sys.argv[1]

class Frame:
    columns = ['z', 'x', 'z']
    index = [7, 7]
    def itertuples(self, index=True, name='Pandas'):
        if case == 'key':
            raise KeyError('bad column')
        assert not index and name is None
        return [(1, -0., 3), (float('nan'), float('inf'), -float('inf'))]

def equilibrium(Model=None, P_bar=None, T_C=None, comp=None, fO2_buffer=None, fO2_offset=None,
                Suppress=None, Suppress_except=None, trail=None, melts=None):
    print('native stdout', flush=True)
    if case == 'call':
        time.sleep(60)
    if case == 'death':
        os._exit(42)
    if case == 'external':
        raise TypeError('bad: input')
    if case == 'empty':
        raise TypeError()
    if case == 'exit':
        raise SystemExit(7)
    if case == 'interrupt':
        raise KeyboardInterrupt('stop')
    if case == 'mapping':
        return {1: {'tuple': [1300.]}, 0: {'table': 1300.}, (2, 3): {'nonfinite': 'inf'},
                'nested': {'mapping': []}}
    if case == 'remote':
        return object()
    return {'Conditions': Frame(), 'empty': SimpleNamespace(
        columns=['z'], index=[], itertuples=lambda index=True, name='Pandas': []
    )}, {'model': melts, 'pid': os.getpid()}

def identity(key, target, exe, *, solve=False):
    os.write(1, b'import noise')
    assert key == 'petthermotools' and not solve
    if case == 'dependency':
        raise ModuleNotFoundError("No module named 'tinynumpy'")
    if case == 'record':
        raise FileNotFoundError(verify.RECORD)
    if case == 'early_death':
        os._exit(42)
    if case == 'import_exit':
        raise SystemExit(9)
    if case == 'startup':
        time.sleep(60)
    module = SimpleNamespace(equilibrate_MELTS=equilibrium,
                             findLiq_MELTS=lambda **kw: {'T_Liq': 1300.},
                             isothermal_decompression=lambda **kw: kw['multi_processing'])
    sys.modules[key] = module
    sys.modules['meltsdynamic'] = SimpleNamespace()
    if case != 'missing':
        module.MELTSdynamic = lambda code: code
    return ('wrong' if case == 'identity' else 'test api=' + verify.petthermotools_api(module) + ' 0.test'), 'fixture'

verify.identity = identity
serve(pet._bootstrap)
"""


def install_child(monkeypatch, case):
    processes = []

    def start(entry, timeout_s, deadline):
        runner = Runner([sys.executable, "-E", "-S", "-c", CHILD, case],
                        engine_version=entry.version, datafile_fingerprint=entry.datafile_fingerprint,
                        startup_timeout_s=timeout_s, call_timeout_s=timeout_s,
                        deadline=deadline, on_launch=lambda r: processes.append(r.process))
        return runner

    monkeypatch.setattr(pet, "start", start)
    return processes
