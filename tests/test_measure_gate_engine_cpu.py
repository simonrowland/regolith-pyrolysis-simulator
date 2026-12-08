from __future__ import annotations

import sys

import pytest
from _pytest.config import PytestPluginManager

from tools import measure_gate_engine_cpu as measurement_tool


def test_measurement_plugin_registers_with_pytest_hooks(tmp_path):
    observer = measurement_tool._GateCpuMeasurements(
        tmp_path / 'measurements.jsonl',
    )
    plugin_manager = PytestPluginManager()
    try:
        plugin_manager.register(observer)
    finally:
        plugin_manager.unregister(plugin=observer)
        observer.pytest_unconfigure(config=None)


def test_collect_only_option_passes_same_nodes_and_closes_observer(
    monkeypatch, tmp_path,
):
    output = tmp_path / 'measurements.jsonl'
    captured = {}

    def collect_only(args, plugins):
        captured['args'] = args
        plugins[0].pytest_unconfigure(config=None)
        return pytest.ExitCode.OK

    monkeypatch.setattr(pytest, 'main', collect_only)
    monkeypatch.setattr(
        sys, 'argv',
        ['measure_gate_engine_cpu.py', '--output', str(output), '--collect-only'],
    )

    assert measurement_tool.main() == pytest.ExitCode.OK
    assert captured['args'] == [
        '-o', 'addopts=', '--collect-only', '-q',
        *measurement_tool.TEST_NODES,
    ]
