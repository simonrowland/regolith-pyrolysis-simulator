"""Controller probe (never merged): which vapour channel keeps C2A's soft endpoint vetoed."""
import collections, sys


def test_zz_probe_c2a_unresolved():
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
    mgr = sim.campaign_mgr
    orig = mgr._current_vapour_species_unresolved
    seen = {}

    def wrapped(vapour_overlay=None, species=None):
        res = orig(vapour_overlay, species)
        if species is None and hasattr(vapour_overlay, 'get'):
            notes = []
            for n in (vapour_overlay.get('notices', ()) or ()) if vapour_overlay is not None else ():
                if hasattr(n, 'get') and n.get('kind') == 'vapour_batch_unresolved':
                    notes.append((n.get('species'), n.get('reason') or n.get('code') or n.get('refusal_reason'),
                                  tuple(sorted(k for k in n.keys()))[:12]))
            seen[sim.melt.hour] = (res, notes)
        return res

    mgr._current_vapour_species_unresolved = wrapped
    rows = []
    for result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
        snap = result.snapshot
        if snap.campaign == CampaignPhase.C2A:
            h = sim.melt.hour
            res, notes = seen.get(h, (None, []))
            tot = getattr(getattr(snap, 'evap_flux', None), 'total_kg_hr', None)
            rows.append((h, sim.melt.campaign_hour, res, tot, notes))
    counter = collections.Counter()
    for h, ch, res, tot, notes in rows:
        for sp, reason, _ in notes:
            counter[(sp, reason)] += 1
    print('PROBE2 C2A hours', len(rows), file=sys.stderr)
    print('PROBE2 unresolved (species, reason) -> hours', dict(counter), file=sys.stderr)
    for h, ch, res, tot, notes in rows[::8] + rows[-3:]:
        print(f'PROBE2 hour={h} chour={ch} veto={res} total_kg_hr={tot} notes={notes[:3]}', file=sys.stderr)
    raise AssertionError('probe: always fail so the captured stderr is printed')
