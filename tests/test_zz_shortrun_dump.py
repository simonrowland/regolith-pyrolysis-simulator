"""Controller probe (not for landing): dump the short-run payload for a field-level diff."""
import json
import os
import subprocess

from simulator.run_executor import RunExecutor  # noqa: F401  (import parity with the real test)
from tests.test_run_executor import _run


def test_zz_shortrun_dump():
    from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload
    from simulator.run_executor import RunExecutor

    run = _run()
    execution = RunExecutor().execute(run._session_config())
    payload = deterministic_gate_payload(run._build_output(execution))
    sha = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    out = os.path.expanduser(f"~/repos/engine-probes/shortrun-payload-{sha[:10]}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, sort_keys=True, indent=1, allow_nan=False)
    print("DUMPED", out)
