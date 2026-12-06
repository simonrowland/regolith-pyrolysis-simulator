"""Temporary leaf dump for t-220 runner and web golden comparisons."""

import json

from tests.chemistry.test_condensation_green_pins import (
    deterministic_gate_payload,
)
from tests.test_runner_smoke import SCENARIOS
from tests.test_web_socket_trace import (
    GOLDEN_TRACE,
    _canonical_bytes,
    _install_deterministic_web,
    _record_trace,
    _without_host_engine_versions,
    app_module,
)


def _child_path(path, key):
    if isinstance(key, int):
        return f"{path}[{key}]"
    return f"{path}[{json.dumps(str(key))}]"


def _leaf_differences(actual, expected, path="$", differences=None):
    if differences is None:
        differences = []
    if isinstance(actual, dict) and isinstance(expected, dict):
        for key in sorted(actual.keys() | expected.keys(), key=str):
            child = _child_path(path, key)
            if key not in actual:
                differences.append((child, "<missing>", expected[key]))
            elif key not in expected:
                differences.append((child, actual[key], "<missing>"))
            else:
                _leaf_differences(actual[key], expected[key], child, differences)
    elif isinstance(actual, list) and isinstance(expected, list):
        for index in range(max(len(actual), len(expected))):
            child = _child_path(path, index)
            if index >= len(actual):
                differences.append((child, "<missing>", expected[index]))
            elif index >= len(expected):
                differences.append((child, actual[index], "<missing>"))
            else:
                _leaf_differences(actual[index], expected[index], child, differences)
    elif type(actual) is not type(expected) or actual != expected:
        differences.append((path, actual, expected))
    return differences


def _print_diff(label, actual, expected):
    print(f"T220-LEAFDIFF-BEGIN {label}")
    differences = _leaf_differences(actual, expected)
    if differences:
        for path, actual_value, expected_value in differences:
            print(json.dumps({
                "path": path,
                "actual": actual_value,
                "expected": expected_value,
            }, sort_keys=True, allow_nan=False))
    else:
        print("T220-LEAFDIFF-NONE")
    print(f"T220-LEAFDIFF-END {label}")


def test_dump_t220_runner_golden_leafdiffs(runner_golden_loader):
    scenario_names = (
        "lunar_mare_low_ti_C0_24h",
        "ci_carbonaceous_chondrite_C2B_12h",
    )
    scenarios = {scenario["name"]: scenario for scenario in SCENARIOS}
    for name in scenario_names:
        actual_payload, _capture, expected_text = runner_golden_loader(
            scenarios[name]
        )
        expected_payload = json.loads(expected_text)
        actual = deterministic_gate_payload(actual_payload)
        expected = deterministic_gate_payload(expected_payload)
        _print_diff(name, actual, expected)


def test_dump_t220_socket_trace_leafdiff(monkeypatch):
    captured_tasks = _install_deterministic_web(monkeypatch)
    app = app_module.create_app()
    first_trace = _record_trace(app, captured_tasks)
    second_trace = _record_trace(app, captured_tasks)
    first_comparable = _without_host_engine_versions(first_trace)
    _without_host_engine_versions(second_trace)
    actual_bytes = _canonical_bytes(first_comparable)
    expected_bytes = GOLDEN_TRACE.read_bytes()
    actual = json.loads(actual_bytes)
    expected = json.loads(expected_bytes)
    _print_diff("web_socket_trace", actual, expected)
