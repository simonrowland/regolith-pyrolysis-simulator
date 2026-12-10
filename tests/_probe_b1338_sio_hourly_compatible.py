"""Studio comparison trace that runs against both green and b-1338."""

from __future__ import annotations

import json


def test_probe_sio_hourly_compatible(monkeypatch) -> None:
    from simulator.core import PyrolysisSimulator
    from simulator.runner import build_sio_yield_report
    from simulator.state import CampaignPhase

    original_step = PyrolysisSimulator.step
    current_feedstock = {"id": None}
    rows = []

    def capture_step(self, *args, **kwargs):
        snapshot = original_step(self, *args, **kwargs)
        if snapshot.campaign == CampaignPhase.C2A:
            surface = dict(
                getattr(self, "_surface_backpressure_diagnostic", {}) or {}
            )
            closed_terms = surface.get("closed_form_terms") or {}
            sio_term = closed_terms.get("SiO")
            flux = snapshot.evap_flux.species_kg_hr
            headspace = snapshot.melt_headspace_composition_mbar or {}
            rows.append(
                {
                    "feedstock": current_feedstock["id"],
                    "hour": int(snapshot.hour),
                    "sio_flux_kg_hr": float(flux.get("SiO", 0.0) or 0.0),
                    "na_flux_kg_hr": float(flux.get("Na", 0.0) or 0.0),
                    "surface_o2_Pa": 100.0
                    * float(headspace.get("O2", 0.0) or 0.0),
                    "surface_diagnostic_keys": sorted(surface),
                    "carrier_flow_mol_s": surface.get(
                        "carrier_molar_flow_mol_s"
                    ),
                    "denominator_mol_s": surface.get("denominator_mol_s"),
                    "sio_term": dict(sio_term)
                    if isinstance(sio_term, dict)
                    else None,
                    "evaporation_diagnostic": dict(
                        getattr(self, "_last_evaporation_flux_diagnostic", {})
                        or {}
                    ),
                    "mass_balance_error_pct": float(
                        snapshot.mass_balance_error_pct
                    ),
                }
            )
        return snapshot

    monkeypatch.setattr(PyrolysisSimulator, "step", capture_step)
    for feedstock in ("lunar_mare_low_ti", "mars_basalt"):
        current_feedstock["id"] = feedstock
        sims = []
        report, diagnostics = build_sio_yield_report(
            feedstock_id=feedstock,
            hours=24,
            include_diagnostics=True,
            allow_unmeasured_alpha_fallback=True,
            simulator_out=sims,
        )
        print("PROBE-JSON-BEGIN")
        print(
            json.dumps(
                {
                    "probe": f"sio_hourly_compatible_{feedstock}",
                    "sio_evolved_kg": report["sio_evolved_kg"],
                    "sio_evaporated_mol": diagnostics["sio_evaporated_mol"],
                    "closure_error_pct": diagnostics["closure_error_pct"],
                    "mass_balance_error_pct": diagnostics[
                        "mass_balance_error_pct"
                    ],
                    "rows": [
                        row for row in rows if row["feedstock"] == feedstock
                    ],
                },
                sort_keys=True,
                default=str,
            )
        )
        print("PROBE-JSON-END")
