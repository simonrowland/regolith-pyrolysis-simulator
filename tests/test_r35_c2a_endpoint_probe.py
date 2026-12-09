"""Controller-only probe for the default lunar C2A endpoint path."""

from collections import Counter
from collections.abc import Mapping
import sys


def test_r35_c2a_endpoint_probe() -> None:
    from simulator.campaigns import CampaignManager
    from simulator.runner import PyrolysisRun
    from simulator.session import DecisionPolicy, drive_session
    from simulator.state import CampaignPhase

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=400,
        mass_kg=1000.0,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()
    sim = session.simulator
    initial_manager_id = id(sim.campaign_mgr)
    core_calls = []
    endpoint_rows = []
    helper_calls = []
    c2a_snapshots = 0
    c6_snapshots = 0

    original_core_check = sim._check_campaign_endpoint

    def track_core_check(evap_flux):
        core_calls.append((
            sim.melt.campaign.name,
            int(sim.melt.hour),
            int(sim.melt.campaign_hour),
            id(sim.campaign_mgr),
        ))
        return original_core_check(evap_flux)

    sim._check_campaign_endpoint = track_core_check

    original_check = CampaignManager.check_endpoint
    original_unresolved = CampaignManager._current_vapour_species_unresolved
    original_armed = CampaignManager._evap_total_signal_armed

    def track_unresolved(self, *args, **kwargs):
        result = original_unresolved(self, *args, **kwargs)
        if sim.melt.campaign == CampaignPhase.C2A:
            overlay = kwargs.get("vapour_overlay")
            if overlay is None and args:
                overlay = args[0]
            notices = (
                overlay.get("notices", ())
                if isinstance(overlay, Mapping)
                else ()
            )
            unresolved_notices = tuple(
                (str(item.get("species")), str(item.get("reason")))
                for item in notices or ()
                if isinstance(item, dict)
                and item.get("kind") == "vapour_batch_unresolved"
            )
            helper_calls.append((
                "unresolved",
                id(self),
                int(sim.melt.hour),
                int(sim.melt.campaign_hour),
                bool(result),
                bool(kwargs.get("ignore_missing_channel_contract")),
                unresolved_notices,
            ))
        return result

    def track_armed(*args, **kwargs):
        # _evap_total_signal_armed is a staticmethod: no self (controller fix).
        result = original_armed(*args, **kwargs)
        if sim.melt.campaign == CampaignPhase.C2A:
            helper_calls.append((
                "armed",
                0,
                int(sim.melt.hour),
                int(sim.melt.campaign_hour),
                bool(result),
                kwargs.get("current_rate"),
                args[2] if len(args) > 2 else kwargs.get("threshold_kg_hr"),
                (),
            ))
        return result

    def track_check(self, melt, evap_flux, *args, **kwargs):
        call_start = len(helper_calls)
        result = original_check(self, melt, evap_flux, *args, **kwargs)
        if melt.campaign == CampaignPhase.C2A:
            notices = (
                kwargs.get("vapour_overlay", {}).get("notices", ())
                if isinstance(kwargs.get("vapour_overlay"), Mapping)
                else ()
            )
            unresolved_notices = tuple(
                (str(item.get("species")), str(item.get("reason")))
                for item in notices or ()
                if isinstance(item, dict)
                and item.get("kind") == "vapour_batch_unresolved"
            )
            endpoint_rows.append({
                "hour": int(sim.melt.hour),
                "campaign_hour": int(melt.campaign_hour),
                "manager_id": id(self),
                "same_manager_as_session_start": id(self) == initial_manager_id,
                "total_kg_hr": float(evap_flux.total_kg_hr),
                "notices": unresolved_notices,
                "helper_calls": helper_calls[call_start:],
                "ended": bool(result),
                "stop": getattr(self, "last_campaign_stop", None)
                if result
                else None,
            })
        return result

    CampaignManager._current_vapour_species_unresolved = track_unresolved
    CampaignManager._evap_total_signal_armed = staticmethod(track_armed)
    CampaignManager.check_endpoint = track_check

    for result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
        if result.snapshot.campaign == CampaignPhase.C2A:
            c2a_snapshots += 1
        elif result.snapshot.campaign == CampaignPhase.C6:
            c6_snapshots += 1

    c2a_core_calls = [row for row in core_calls if row[0] == "C2A"]
    endpoint_manager_ids = Counter(row["manager_id"] for row in endpoint_rows)
    notice_counts = Counter(
        notice
        for row in endpoint_rows
        for notice in row["notices"]
    )
    unresolved_counts = Counter(
        (event[4], event[5])
        for row in endpoint_rows
        for event in row["helper_calls"]
        if event[0] == "unresolved"
    )
    armed_counts = Counter(
        event[4]
        for row in endpoint_rows
        for event in row["helper_calls"]
        if event[0] == "armed"
    )

    print(
        "R35 C2A probe: "
        f"complete={sim.is_complete()} C2A_snapshots={c2a_snapshots} "
        f"C6_snapshots={c6_snapshots} C2A_core_calls={len(c2a_core_calls)} "
        f"C2A_endpoint_calls={len(endpoint_rows)}",
        file=sys.stderr,
    )
    print(
        "R35 manager ids: "
        f"session_start={initial_manager_id} "
        f"core={dict(Counter(row[3] for row in c2a_core_calls))} "
        f"endpoint={dict(endpoint_manager_ids)}",
        file=sys.stderr,
    )
    print(
        f"R35 unresolved outcomes={dict(unresolved_counts)} "
        f"armed outcomes={dict(armed_counts)} "
        f"notice counts={dict(notice_counts)}",
        file=sys.stderr,
    )
    for row in endpoint_rows:
        print(
            "R35 C2A hour="
            f"{row['hour']} campaign_hour={row['campaign_hour']} "
            f"manager={row['manager_id']} "
            f"same_initial={row['same_manager_as_session_start']} "
            f"rate={row['total_kg_hr']:.12g} "
            f"notices={row['notices']} "
            f"helpers={row['helper_calls']} ended={row['ended']} "
            f"stop={row['stop']}",
            file=sys.stderr,
        )
    raise AssertionError("R35 diagnostic probe completed; inspect stderr")
