"""Controller probe (never merged): stack of the OVERHEAD_GAS_EQUILIBRIUM dispatch in the identity test."""
import sys
import traceback

from tests.test_reduced_real_pt0_determinism import (
    test_retained_replayed_gate_curve_redispatches_and_flags_changed_identity as target,
)


def test_zz_probe_idstack(tmp_path, monkeypatch):
    from simulator.core import PyrolysisSimulator

    orig = PyrolysisSimulator._dispatch_only
    seen = []

    def wrapped(self, *args, **kwargs):
        if args and "OVERHEAD" in str(args[0]).upper():
            seen.append(1)
            print("PROBE9 STACK for", args[0], "\n" + "".join(traceback.format_stack(limit=30)), file=sys.stderr)
        return orig(self, *args, **kwargs)

    monkeypatch.setattr(PyrolysisSimulator, "_dispatch_only", wrapped)
    try:
        target(tmp_path, monkeypatch)
    except AssertionError as exc:
        print("PROBE9 target assertion:", str(exc)[:300], file=sys.stderr)
    print("PROBE9 overhead dispatches seen:", len(seen), file=sys.stderr)
    raise AssertionError("probe: always fail so the captured stderr is printed")
