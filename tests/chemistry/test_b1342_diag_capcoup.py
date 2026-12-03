from __future__ import annotations

import pytest

from simulator.state import CampaignPhase
from tests.test_capacity_coupling import (
    _real_capacity_sim,
    _record_transport_estimates,
)


def test_report_c0_fe_split_o2_reservations(monkeypatch):
    sim = _real_capacity_sim()
    sim.campaign_mgr.campaigns["C0"]["p_total_mbar_default"] = 0.0
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    _record_transport_estimates(sim)
    route_results = []
    original_route = sim.condensation_model.route

    def capture_route(*args, **kwargs):
        result = original_route(*args, **kwargs)
        route_results.append(result)
        return result

    monkeypatch.setattr(sim.condensation_model, "route", capture_route)
    snapshot = sim.step()

    unique_reservations = {}
    for result in route_results:
        reservation = result.overhead_o2_reservation
        if not isinstance(reservation, dict) or reservation.get("status") != "ok":
            continue
        consumers = tuple(
            (
                str(row.get("consumer")),
                str(row.get("species")),
                float(row.get("demanded_mol") or 0.0),
                float(row.get("reserved_mol") or 0.0),
            )
            for row in reservation.get("consumers") or ()
        )
        key = (
            float(reservation["available_mol"]),
            float(reservation["demanded_mol"]),
            float(reservation["f"]),
            consumers,
        )
        unique_reservations.setdefault(key, reservation)

    limited = [
        reservation
        for reservation in unique_reservations.values()
        if float(reservation["f"]) < 1.0
    ]
    flagged_lots = []
    for transition in sim.atom_ledger.transitions:
        for side, lots in (("debit", transition.debits), ("credit", transition.credits)):
            for lot in lots:
                if any(
                    flag.get("code") == "overhead_o2_supply_limited"
                    for flag in lot.meta.get("flags", ())
                ):
                    flagged_lots.append(
                        f"{transition.reason}:{side}:{lot.account}:"
                        f"{','.join(sorted(lot.species_kg))}"
                    )

    lines = [
        f"hour={snapshot.hour}; limited_ticks={int(bool(limited))}; "
        f"minimum_f={min((float(r['f']) for r in limited), default=1.0):.17g}"
    ]
    for reservation in limited:
        groups = {"condensation": [], "stage3": [], "evaporation": []}
        for row in reservation.get("consumers") or ():
            consumer = str(row.get("consumer"))
            species = str(row.get("species"))
            demand = float(row.get("demanded_mol") or 0.0)
            if consumer == "oxidative_evaporation":
                group = "evaporation"
                label = species
            elif consumer == "stage3_reactive_alkali":
                group = "stage3"
                label = species
            else:
                group = "condensation"
                label = f"{consumer}/{species}"
            groups[group].append(f"{label}={demand:.17g}")
        lines.append(
            f"A={float(reservation['available_mol']):.17g}; "
            f"condensation=[{','.join(groups['condensation'])}]; "
            f"stage3=[{','.join(groups['stage3'])}]; "
            f"oxidative_evaporation=[{','.join(groups['evaporation'])}]; "
            f"SigmaD={float(reservation['demanded_mol']):.17g}; "
            f"f={float(reservation['f']):.17g}"
        )
    lines.append(f"flagged_lots=[{','.join(flagged_lots)}]")
    message = "\n".join(lines)
    assert len(message) < 4000, message
    pytest.fail(message)
