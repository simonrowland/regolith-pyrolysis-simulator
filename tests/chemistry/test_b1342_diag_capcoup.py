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
    transition_start = len(sim.atom_ledger.transitions)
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

    reservations = [
        reservation
        for reservation in unique_reservations.values()
    ]
    limited = [reservation for reservation in reservations
               if float(reservation["f"]) < 1.0]
    flagged_lots = []
    for transition in sim.atom_ledger.transitions[transition_start:]:
        for side, lots in (("debit", transition.debits), ("credit", transition.credits)):
            for lot in lots:
                scale_values = [
                    float(flag["f"])
                    for flag in lot.meta.get("flags", ())
                    if flag.get("code") == "overhead_o2_supply_limited"
                ]
                if scale_values:
                    flagged_lots.append(
                        f"{transition.reason}:{side}:{lot.account}:"
                        f"{','.join(sorted(lot.species_kg))}:"
                        f"f={scale_values[0]:.17g}"
                    )

    lines = [
        f"hour={snapshot.hour}; limited_ticks={int(bool(limited))}; "
        f"minimum_f={min((float(r['f']) for r in limited), default=1.0):.17g}"
    ]
    for reservation in reservations:
        groups = {"condensation": [], "stage3": [], "evaporation": []}
        evaporation_demand_by_species = {}
        for row in reservation.get("consumers") or ():
            consumer = str(row.get("consumer"))
            species = str(row.get("species"))
            demand = float(row.get("demanded_mol") or 0.0)
            if consumer == "oxidative_evaporation":
                group = "evaporation"
                label = species
                evaporation_demand_by_species[species] = demand
            elif consumer == "stage3_reactive_alkali":
                group = "stage3"
                label = species
            else:
                group = "condensation"
                label = f"{consumer}/{species}"
            groups[group].append(f"{label}={demand:.17g}")
        for species in ("CrO2", "CrO3"):
            if species in evaporation_demand_by_species:
                assert evaporation_demand_by_species[species] == pytest.approx(
                    reservation["net_demanded_mol_by_species"][species],
                    rel=1e-12,
                )
        lines.append(
            f"A={float(reservation['available_mol']):.17g} "
            f"(pre_batch={float(reservation['pre_batch_available_mol']):.17g}, "
            f"unscaled_credits={reservation['unscaled_o2_credit_mol_by_species']}); "
            f"condensation=[{','.join(groups['condensation'])}]; "
            f"stage3=[{','.join(groups['stage3'])}]; "
            f"oxidative_evaporation=[{','.join(groups['evaporation'])}]; "
            f"gross_D={float(reservation['gross_demanded_mol']):.17g}; "
            f"net_D={float(reservation['demanded_mol']):.17g} "
            f"{reservation['net_demanded_mol_by_species']}; "
            f"f={float(reservation['f']):.17g}; "
            f"scaled={reservation['scaled_species']}"
        )
        if float(reservation["f"]) < 1.0:
            sequence = []
            for transition in sim.atom_ledger.transitions[transition_start:]:
                debit = sim._transition_species_mol(
                    transition,
                    side="debits",
                    account="process.overhead_gas",
                    species="O2",
                )
                credit = sim._transition_species_mol(
                    transition,
                    side="credits",
                    account="process.overhead_gas",
                    species="O2",
                )
                signed = credit - debit
                if signed == 0.0:
                    continue
                lot_scales = []
                for side, lots in (
                    ("debit", transition.debits),
                    ("credit", transition.credits),
                ):
                    for lot in lots:
                        scale_values = {
                            float(flag["f"])
                            for flag in lot.meta.get("flags", ())
                            if flag.get("code") == "overhead_o2_supply_limited"
                        }
                        scale = next(iter(scale_values), 1.0)
                        species = ",".join(sorted(lot.species_kg))
                        lot_scales.append(
                            f"{side}:{lot.account}:{species}={scale:.17g}"
                        )
                sequence.append(
                    f"{transition.reason}:{signed:+.17g} mol "
                    f"lots=[{','.join(lot_scales)}]"
                )
            lines.append(f"ordered_O2_sequence=[{'; '.join(sequence)}]")
    lines.append(f"flagged_lots=[{','.join(flagged_lots)}]")
    message = "\n".join(lines)
    assert len(message) < 4000, message
    pytest.fail(message)
