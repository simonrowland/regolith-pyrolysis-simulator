from __future__ import annotations

import json
import math
import sys
from collections.abc import Mapping

from simulator.runner import PyrolysisRun
from simulator.session import DecisionPolicy, drive_session
from tests.ledger_test_support import _transition_account_species_mol


def test_b1318_r38_redox_trace():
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

    resolved_authority_by_snapshot_hour = {}
    original_resolver = sim._resolved_melt_redox_gate_authority

    def record_resolved_authority(*args, **kwargs):
        authority = original_resolver(*args, **kwargs)
        refusal = (
            authority.get("gate_provider_refusal")
            if isinstance(authority, Mapping)
            else None
        )
        resolved_authority_by_snapshot_hour[int(sim.melt.hour) + 1] = {
            "source": (
                authority.get("source")
                if isinstance(authority, Mapping)
                else getattr(authority, "source", None)
            ),
            "gate_provider_refusal_qualification": (
                refusal.get("qualification")
                if isinstance(refusal, Mapping)
                else None
            ),
        }
        return authority

    sim._resolved_melt_redox_gate_authority = record_resolved_authority
    transition_count = len(sim.atom_ledger.transitions)

    for result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
        snapshot = result.snapshot
        hour = int(sim.melt.hour)
        new_transitions = sim.atom_ledger.transitions[transition_count:]
        fe2o3_debited_mol = math.fsum(
            _transition_account_species_mol(
                sim,
                transition,
                side="debits",
                account="process.cleaned_melt",
                species="Fe2O3",
            )
            for transition in new_transitions
            if transition.name == "fe_redox_respeciation"
        )

        if hour >= 90:
            cleaned_melt = sim.atom_ledger.kg_by_account(
                "process.cleaned_melt"
            )
            cleaned_melt_kg = math.fsum(
                float(kg) for kg in cleaned_melt.values()
            )
            sio2_wt_pct = (
                100.0 * float(cleaned_melt.get("SiO2", 0.0)) / cleaned_melt_kg
                if cleaned_melt_kg > 0.0
                else 0.0
            )
            respeciation_diagnostics = [
                {
                    "reason": diagnostic.get("reason"),
                    "status": diagnostic.get(
                        "status", diagnostic.get("respeciation_status")
                    ),
                    "is_liquid": diagnostic.get("is_liquid"),
                }
                for diagnostic in (
                    getattr(
                        sim,
                        "_fe_redox_respeciation_diagnostics_this_hr",
                        [],
                    )
                    or []
                )
            ]
            line = {
                "sim_melt_hour": hour,
                "temperature_C": float(sim.melt.temperature_C),
                "snapshot_campaign": snapshot.campaign.name,
                "cleaned_melt_FeO_kg": float(cleaned_melt.get("FeO", 0.0)),
                "cleaned_melt_Fe2O3_kg": float(
                    cleaned_melt.get("Fe2O3", 0.0)
                ),
                "cleaned_melt_SiO2_wt_pct": sio2_wt_pct,
                "fe_redox_respeciation_diagnostics": respeciation_diagnostics,
                "last_melt_regime_diagnostic": dict(
                    getattr(sim, "_last_melt_regime_diagnostic", {}) or {}
                ),
                "resolved_melt_redox_gate": (
                    resolved_authority_by_snapshot_hour.get(hour)
                ),
                "fe_redox_respeciation_Fe2O3_debit_mol": fe2o3_debited_mol,
            }
            _extra = {}
            for _obj_name, _obj in (("snapshot", snapshot), ("sim", sim)):
                for _attr in dir(_obj):
                    if _attr.startswith("__"):
                        continue
                    _low = _attr.lower()
                    if not any(t in _low for t in ("evap", "flux", "unresolved", "endpoint", "rate_kg")):
                        continue
                    try:
                        _val = getattr(_obj, _attr)
                    except Exception:
                        continue
                    if callable(_val):
                        continue
                    if isinstance(_val, (int, float, str, bool)) or _val is None:
                        _extra[f"{_obj_name}.{_attr}"] = _val
                    elif isinstance(_val, dict) and len(_val) <= 40:
                        _extra[f"{_obj_name}.{_attr}"] = {
                            str(k): (v if isinstance(v, (int, float, str, bool)) or v is None else str(v)[:80])
                            for k, v in _val.items()
                        }
                    elif isinstance(_val, (list, tuple)) and len(_val) <= 20:
                        _extra[f"{_obj_name}.{_attr}"] = [str(v)[:120] for v in _val]
            line["extra"] = _extra
            print(
                json.dumps(line, sort_keys=True, default=str),
                file=sys.stderr,
                flush=True,
            )

        transition_count = len(sim.atom_ledger.transitions)

    raise AssertionError("probe complete; captured the per-hour redox trace")
