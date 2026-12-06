"""Opt-in live gate-engine result and cache-key comparison probe."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from enum import Enum
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Mapping

import pytest

from simulator.accounting.formulas import resolve_species_formula
from simulator.engine_cache import (
    ENGINE_CHEMISTRY_VERSION,
    engine_cache_key,
)
from simulator.melt_backend.alphamelts import AlphaMELTSBackend
from simulator.melt_backend.magemin import MAGEMinBackend


_DUMP_PATH_ENV = 'B1378_GATE_ENGINE_OUTPUT_DUMP'
_LUNAR_MARE_LOW_TI_WT_PCT = {
    'SiO2': 44.5,
    'TiO2': 1.5,
    'Al2O3': 13.5,
    'FeO': 16.5,
    'MgO': 9.0,
    'CaO': 11.0,
    'Na2O': 0.4,
    'K2O': 0.10,
    'Cr2O3': 0.35,
}


def _jsonable(value):
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, Mapping):
        return {
            str(key): _jsonable(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(item) for item in value), key=repr)
    if isinstance(value, bytes):
        return {'bytes_hex': value.hex()}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Enum):
        return _jsonable(value.value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f'non-finite engine output is not canonical JSON: {value!r}')
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f'unsupported value in engine output: {type(value).__name__}')


def _equilibrium_record(engine_id, request, engine_settings, result):
    natural_request = {
        **request,
        'engine_settings': engine_settings,
    }
    return {
        'request': natural_request,
        'engine_cache_key_hex': engine_cache_key(
            engine_id,
            ENGINE_CHEMISTRY_VERSION[engine_id],
            natural_request,
        ).hex(),
        'result': _jsonable(result),
        'engine_cache_value': _jsonable(result.to_hot(engine_id=engine_id)),
    }


def _magemin_request(temperature_C, fO2_log, *, pressure_bar=1.0):
    return {
        'composition_kg': _LUNAR_MARE_LOW_TI_WT_PCT,
        'temperature_C': float(temperature_C),
        'pressure_bar': float(pressure_bar),
        'fO2_log': float(fO2_log),
    }


def _path_request(temperature_C, fO2_log, pressure_bar, composition_kg):
    return {
        'composition_kg': composition_kg,
        'temperature_C': float(temperature_C),
        'pressure_bar': float(pressure_bar),
        'fO2_log': float(fO2_log),
    }


@pytest.mark.skipif(
    not os.environ.get(_DUMP_PATH_ENV),
    reason=f'set {_DUMP_PATH_ENV} to run the live-engine output probe',
)
def test_gate_engine_output_probe():
    """Run fixed non-timeout gate calls and write their canonical evidence."""
    magemin_records = []
    magemin = MAGEMinBackend()
    try:
        if not magemin.initialize({'warm_worker': True, 'warm_pool_size': 1}):
            pytest.skip('live MAGEMin subprocess backend unavailable')
        database, config = magemin._effective_worker_configuration()
        magemin_settings = {
            'database': database,
            'bridge': magemin._bridge,
            'fO2_buffer': config.get('fO2_buffer'),
        }
        qfm_at_1300 = MAGEMinBackend._qfm_logfo2_oneill(1300.0)
        warm_points = (
            ('below_liquidus', 900.0, -9.0),
            ('near_liquidus', 1200.0, -9.0),
            ('above_liquidus', 1400.0, -9.0),
            ('qfm_reference', 1300.0, qfm_at_1300),
            ('qfm_minus_two', 1300.0, qfm_at_1300 - 2.0),
        )
        for label, temperature_C, fO2_log in warm_points:
            result = magemin.equilibrate(
                temperature_C,
                composition_kg=dict(_LUNAR_MARE_LOW_TI_WT_PCT),
                fO2_log=fO2_log,
                pressure_bar=1.0,
            )
            record = _equilibrium_record(
                'magemin',
                _magemin_request(temperature_C, fO2_log),
                magemin_settings,
                result,
            )
            magemin_records.append({'label': label, **record})

        finder_equilibria = []
        real_equilibrate = magemin.equilibrate

        def capture_finder_equilibrium(*args, **kwargs):
            result = real_equilibrate(*args, **kwargs)
            temperature_C = args[0] if args else kwargs['temperature_C']
            composition_kg = kwargs.get('composition_kg')
            if composition_kg is None:
                composition_kg = args[1] if len(args) > 1 else {}
            fO2_log = kwargs.get('fO2_log', -9.0)
            pressure_bar = kwargs.get('pressure_bar', 1.0)
            finder_equilibria.append(_equilibrium_record(
                'magemin',
                _path_request(
                    temperature_C,
                    fO2_log,
                    pressure_bar,
                    composition_kg,
                ),
                magemin_settings,
                result,
            ))
            return result

        magemin.equilibrate = capture_finder_equilibrium
        try:
            finder_result = magemin.find_liquidus_solidus(
                composition_kg=dict(_LUNAR_MARE_LOW_TI_WT_PCT),
                fO2_log=-9.0,
                pressure_bar=1.0,
                min_T_C=800.0,
                max_T_C=1500.0,
                scan_step_C=100.0,
                tolerance_C=2.0,
            )
        finally:
            magemin.equilibrate = real_equilibrate
    finally:
        magemin.close()

    if finder_result.status != 'ok':
        pytest.fail(f'MAGEMin liquidus finder did not complete: {finder_result!r}')

    alpha = AlphaMELTSBackend()
    try:
        if not alpha.initialize({'mode': 'subprocess'}):
            pytest.skip('live alphaMELTS subprocess backend unavailable')
        wt_path = Path(__file__).parent / 'fixtures' / 'alphamelts_gate' / 's-type.json'
        composition_wt_pct = json.loads(wt_path.read_text())
        composition_mol = {
            oxide: float(value)
            / resolve_species_formula(oxide, {}).molar_mass_g_mol
            for oxide, value in composition_wt_pct.items()
        }
        alpha_result = alpha.gate_cooling_path(
            pressure_bar=1.0,
            fO2_log=-2.0,
            composition_mol_by_account={
                'process.cleaned_melt': composition_mol,
            },
            species_formula_registry={},
        )
    finally:
        alpha.close()

    if alpha_result.status != 'ok':
        pytest.fail(f'AlphaMELTS gate path did not complete: {alpha_result!r}')

    finder_memo_keys = sorted({
        float(record['request']['temperature_C'])
        for record in finder_equilibria
    })
    dump = {
        'schema': 'b1378-gate-engine-output-v1',
        'magemin': {
            'warm_calls': magemin_records,
            'liquidus_finder': {
                'result': _jsonable(finder_result),
                'sample_fraction_memo_keys_temperature_C': finder_memo_keys,
                'equilibria': finder_equilibria,
            },
        },
        'alphamelts': {
            'gate_cooling_path': _jsonable(alpha_result),
            'path_point_temperatures_C': [
                float(point.temperature_C)
                for point in alpha_result.liquid_fraction_path
            ],
            'cache_memo_keys': [],
            'cache_memo_note': (
                'This direct gate_cooling_path call returns the completed path; '
                'it does not perform a cache or memo lookup.'
            ),
        },
    }
    canonical = json.dumps(
        dump,
        sort_keys=True,
        separators=(',', ':'),
        allow_nan=False,
    )
    dump_path = Path(os.environ[_DUMP_PATH_ENV]).expanduser()
    dump_path.parent.mkdir(parents=True, exist_ok=True)
    dump_path.write_text(canonical + '\n')
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    print(f'B1378_GATE_ENGINE_OUTPUT_SHA256={digest}')
