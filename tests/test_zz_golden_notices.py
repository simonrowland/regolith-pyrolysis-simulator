"""Controller probe (not for landing): extrapolation-notice survival per species."""
import json

import pytest

from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload
from tests.test_runner_smoke import SCENARIOS


def _notice_paths(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else str(k)
            if k == "extrapolation_notice" and v:
                yield p
            yield from _notice_paths(v, p)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _notice_paths(v, f"{path}[{i}]")


def _rel(paths, prefix):
    return sorted(p[len(prefix):] for p in paths if p.startswith(prefix))


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["name"])
def test_golden_notices(scenario, runner_golden_loader):
    actual, _capture, expected_text = runner_golden_loader(scenario)
    act = deterministic_gate_payload(actual)
    exp = deterministic_gate_payload(json.loads(expected_text))
    out = [f"NOTICES {scenario['name']}"]
    ebs = (exp.get("condensation_refusals_by_species") or {}).get("by_species") or {}
    abs_ = (act.get("condensation_refusals_by_species") or {}).get("by_species") or {}
    a_md = (act.get("run_metadata") or {}).get("extrapolation_notices_by_species")
    e_md = (exp.get("run_metadata") or {}).get("extrapolation_notices_by_species")
    out.append(f"run_metadata.extrapolation_notices_by_species present: expected={e_md is not None} actual={a_md is not None}")
    for sp in sorted(set(ebs) | set(abs_)):
        ep = list(_notice_paths(ebs.get(sp), ""))
        ap = list(_notice_paths(abs_.get(sp), ""))
        in_md = None if a_md is None else (sp in a_md)
        lost = sorted(set(ep) - set(ap))
        new = sorted(set(ap) - set(ep))
        if ep or ap:
            out.append(f"S {sp}: expected_notices={len(ep)} actual_notices={len(ap)} in_run_metadata={in_md} lost={lost[:6]} new={new[:6]}")
    pytest.fail("\n".join(out), pytrace=False)
