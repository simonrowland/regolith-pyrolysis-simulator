"""Controller probe (not for landing): field-level leaf diff of runner goldens."""
import json

import pytest

from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload
from tests.test_runner_smoke import SCENARIOS


def _leaves(obj, path=""):
    if isinstance(obj, dict):
        for k in sorted(obj, key=str):
            yield from _leaves(obj[k], f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        if len(obj) > 50:
            yield path + "[len]", len(obj)
        for i, v in enumerate(obj[:50]):
            yield from _leaves(v, f"{path}[{i}]")
    else:
        yield path, obj


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["name"])
def test_golden_leafdiff(scenario, runner_golden_loader):
    actual, _capture, expected_text = runner_golden_loader(scenario)
    a = dict(_leaves(deterministic_gate_payload(actual)))
    e = dict(_leaves(deterministic_gate_payload(json.loads(expected_text))))
    lines = []
    for k in sorted(set(a) | set(e)):
        if k not in e:
            lines.append(f"ADDED   {k} = {a[k]!r}"[:300])
        elif k not in a:
            lines.append(f"REMOVED {k} (was {e[k]!r})"[:300])
        elif a[k] != e[k]:
            lines.append(f"CHANGED {k}: {e[k]!r} -> {a[k]!r}"[:300])
    pytest.fail(f"LEAFDIFF {scenario['name']} n={len(lines)}\n" + "\n".join(lines[:400]), pytrace=False)
