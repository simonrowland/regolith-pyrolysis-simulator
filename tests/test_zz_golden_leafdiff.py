"""Controller probe (not for landing): grouped field-level diff of runner goldens."""
import json
import re
from collections import Counter

import pytest

from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload
from tests.test_runner_smoke import SCENARIOS


def _leaves(obj, path=""):
    if isinstance(obj, dict):
        for k in sorted(obj, key=str):
            yield from _leaves(obj[k], f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        yield path + "[len]", len(obj)
        for i, v in enumerate(obj):
            yield from _leaves(v, f"{path}[{i}]")
    else:
        yield path, obj


def _prefix(path, depth):
    p = re.sub(r"\[\d+\]", "[]", path)
    return ".".join(p.split(".")[:depth])


META = ("condensation_refusals_by_species", "run_metadata")


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["name"])
def test_golden_leafdiff(scenario, runner_golden_loader):
    actual, _capture, expected_text = runner_golden_loader(scenario)
    a = dict(_leaves(deterministic_gate_payload(actual)))
    e = dict(_leaves(deterministic_gate_payload(json.loads(expected_text))))
    groups = Counter()
    numeric = []
    for k in sorted(set(a) | set(e)):
        kind = "ADDED" if k not in e else "REMOVED" if k not in a else ("CHANGED" if a[k] != e[k] else None)
        if kind is None:
            continue
        depth = 3 if k.startswith(META) else 2
        groups[(kind, _prefix(k, depth))] += 1
        if kind == "CHANGED" and not k.startswith(META):
            ev, av = e[k], a[k]
            if isinstance(ev, (int, float)) and isinstance(av, (int, float)) and not isinstance(ev, bool):
                rel = abs(av - ev) / abs(ev) if ev else float("inf")
                numeric.append((rel, k, ev, av))
            else:
                numeric.append((-1.0, k, ev, av))
    out = [f"LEAFDIFF {scenario['name']} groups={len(groups)} changed_outside_meta={len(numeric)}"]
    for (kind, pre), n in sorted(groups.items(), key=lambda t: (-t[1], t[0])):
        out.append(f"G {n:6d} {kind:7s} {pre}")
    numeric.sort(key=lambda t: -t[0])
    for rel, k, ev, av in numeric[:150]:
        out.append(f"N rel={rel:.3g} {k}: {ev!r} -> {av!r}"[:320])
    pytest.fail("\n".join(out), pytrace=False)
