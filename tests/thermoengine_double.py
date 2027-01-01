"""Fixtures for native session tests and private interpreter pipe tests."""
import sys

from engines.alphamelts import thermoengine as te
from openvapour.engines import thermoengine as native
from openvapour.runner.process import Runner
from simulator.fe_redox import KRESS91_MOL_FRACTION_OXIDES


def session(*, model_name='MELTSv1.0.2', activity_converter=None):
    instance = native.ThermoEngineSession(model_name)
    instance._activity_converter = activity_converter
    instance._molar_mass_g_per_mol = te._molar_mass_g_per_mol
    instance._kress_seed = te._kress_seed
    return instance


def empty_registry(monkeypatch, tmp_path):
    from openvapour.install import find

    monkeypatch.setattr(find, 'registry_path', lambda registry=None: tmp_path / 'absent')


def install_child(monkeypatch, body):
    source = f"""
import sys, time
from types import SimpleNamespace
from openvapour.engines import thermoengine as native
from openvapour.install import verify
from openvapour.runner.process import serve

def identity(key, target, exe, *, solve=False):
    assert key == 'thermoengine' and not solve
    return 'test', 'fixture'

def initialize(self):
    self._chem = SimpleNamespace(OXIDE_ORDER={KRESS91_MOL_FRACTION_OXIDES!r} + ('FeO', 'Fe2O3'))
    self._liq_phase = SimpleNamespace(endmember_names=['SiO2'])

verify.identity = identity
native.ThermoEngineSession._initialize_native = initialize
{body}
serve(native._bootstrap)
"""

    def start(*, model_name, smoke=False, registry=None, diagnostic_log_path=None,
              watchdog_grace_s=0., **options):
        path = diagnostic_log_path
        options['watchdog_grace_s'] = watchdog_grace_s if path else 0.
        return Runner([sys.executable, '-E', '-S', '-c', source, model_name,
                       str(int(smoke)), path or ''], engine_version='test',
                      datafile_fingerprint='fixture', **options)

    monkeypatch.setattr(native, 'start', start)
