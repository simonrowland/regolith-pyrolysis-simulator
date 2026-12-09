"""Controller probe (never merged): per-hour C2A soft-endpoint inputs."""
import collections, sys


def test_zz_probe_c2a_veto2():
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
    orig_unres = mgr._current_vapour_species_unresolved
    orig_armed = mgr._evap_total_signal_armed
    log = collections.defaultdict(dict)

    def unres(*a, **kw):
        res = orig_unres(*a, **kw)
        ov = kw.get('vapour_overlay', a[0] if a else None)
        if kw.get('ignore_missing_channel_contract'):
            notes = []
            for n in ((ov or {}).get('notices', ()) if hasattr(ov, 'get') else ()) or ():
                if hasattr(n, 'get') and n.get('kind') == 'vapour_batch_unresolved':
                    notes.append((n.get('species'), n.get('reason')))
            log[sim.melt.hour]['veto'] = res
            log[sim.melt.hour]['notes'] = notes
            log[sim.melt.hour]['overlay_type'] = type(ov).__name__
        return res

    def armed(*a, **kw):
        res = orig_armed(*a, **kw)
        log[sim.melt.hour]['armed'] = res
        log[sim.melt.hour]['rate'] = kw.get('current_rate')
        log[sim.melt.hour]['thr'] = a[2] if len(a) > 2 else kw.get('threshold_kg_hr')
        return res

    mgr._current_vapour_species_unresolved = unres
    mgr._evap_total_signal_armed = armed
    rows = []
    for result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
        snap = result.snapshot
        if snap.campaign == CampaignPhase.C2A:
            h = sim.melt.hour
            rows.append((h, sim.melt.campaign_hour, dict(log.get(h, {}))))
    c = collections.Counter()
    for h, ch, d in rows:
        for k in d.get('notes', []):
            c[k] += 1
    print('PROBE4 C2A hours', len(rows), file=sys.stderr)
    print('PROBE4 veto hours', sum(1 for _, _, d in rows if d.get('veto')), 'armed-evaluated hours', sum(1 for _, _, d in rows if 'armed' in d), file=sys.stderr)
    print('PROBE4 unresolved (species, reason) -> hours', dict(c), file=sys.stderr)
    for h, ch, d in rows[::6] + rows[-3:]:
        print(f'PROBE4 hour={h} chour={ch} {d}', file=sys.stderr)
    raise AssertionError('probe: always fail so the captured stderr is printed')
