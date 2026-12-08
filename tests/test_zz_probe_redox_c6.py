"""Controller probe (never merged): log the C6 liquid-state decision inputs."""
import math, sys

import pytest


def _fmt(obj, n=220):
    try:
        s = repr(obj)
    except Exception as exc:  # probe-only formatting
        s = f'<repr failed {type(exc).__name__}>'
    return s[:n]


@pytest.mark.cpu_budget(1800)
def test_zz_probe_redox_c6():
    from simulator.runner import PyrolysisRun
    from simulator.session import DecisionPolicy, drive_session
    from simulator.state import CampaignPhase

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C0", hours=400,
        mass_kg=1000.0, allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()
    sim = session.simulator
    calls = []
    orig = sim._melt_redox_temperature_shift_is_liquid

    def wrapped(T_K, *a, **kw):
        res = orig(T_K, *a, **kw)
        ga = kw.get('gate_authority', a[0] if a else None)
        calls.append((sim.melt.hour, T_K, type(ga).__name__, _fmt(ga), res))
        return res

    sim._melt_redox_temperature_shift_is_liquid = wrapped
    out = []
    campaigns = []
    for result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
        snap = result.snapshot
        if not campaigns or campaigns[-1][0] != snap.campaign:
            campaigns.append((snap.campaign, sim.melt.hour))
        if snap.campaign == CampaignPhase.C6:
            comp = getattr(sim.melt, 'composition_kg', None) or {}
            tot = sum(v for v in comp.values() if isinstance(v, (int, float))) or float('nan')
            sio2 = 100.0 * comp.get('SiO2', 0.0) / tot if tot == tot else float('nan')
            reasons = [d.get('reason') for d in (sim._fe_redox_respeciation_diagnostics_this_hr or [])]
            hour_calls = [c for c in calls if c[0] == sim.melt.hour]
            out.append(
                f'PROBE C6 hour={sim.melt.hour} T_C={getattr(sim.melt, "temperature_C", None)} '
                f'SiO2wt%={sio2:.4f} FeO_kg={comp.get("FeO", 0.0):.6g} Fe2O3_kg={comp.get("Fe2O3", 0.0):.6g} '
                f'reasons={reasons} liquid_calls={[(c[2], c[4], c[3]) for c in hour_calls][:2]}'
            )
    print('PROBE campaigns', campaigns, file=sys.stderr)
    for line in out[:60]:
        print(line, file=sys.stderr)
    print(f'PROBE c6_snapshots={len(out)} total_liquid_calls={len(calls)}', file=sys.stderr)
    raise AssertionError('probe: always fail so the captured stderr is printed')
