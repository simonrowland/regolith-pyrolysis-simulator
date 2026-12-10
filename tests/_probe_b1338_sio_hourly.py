"""Untracked Studio trace for the b-1338 SiO carrier-balance move."""

from __future__ import annotations

import json


def test_probe_sio_first_tick_commanded_o2() -> None:
    """Separate zero first-tick flux from a source or transport failure."""
    from pathlib import Path

    import yaml

    from simulator.state import Atmosphere, CampaignPhase
    from tests.chemistry.conftest import _build_sim

    data_dir = Path(__file__).resolve().parent.parent / "data"
    vapor_pressure_data = yaml.safe_load(
        (data_dir / "vapor_pressures.yaml").read_text()
    )
    feedstocks_data = yaml.safe_load((data_dir / "feedstocks.yaml").read_text())
    setpoints_data = yaml.safe_load((data_dir / "setpoints.yaml").read_text())

    rows = []
    for commanded_o2_mbar in (1.0, 10.0):
        sim = _build_sim(
            "lunar_mare_low_ti",
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
        )
        sim.start_campaign(CampaignPhase.C2A)
        sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
        sim.melt.pO2_mbar = commanded_o2_mbar
        sim.melt.p_total_mbar = max(
            sim.melt.p_total_mbar, commanded_o2_mbar
        )
        sim.melt.temperature_C = 1500.0
        snapshot = sim.step()
        surface = dict(
            getattr(sim, "_surface_backpressure_diagnostic", {}) or {}
        )
        term = dict((surface.get("closed_form_terms") or {}).get("SiO") or {})
        series = dict(
            (
                getattr(sim, "_last_evaporation_flux_diagnostic", {}) or {}
            ).get("evaporation_series_resistance", {}).get("SiO")
            or {}
        )
        rows.append(
            {
                "commanded_o2_mbar": commanded_o2_mbar,
                "surface_o2_Pa": float(
                    (getattr(sim, "_surface_backpressure_partials_Pa", {}) or {}).get(
                        "O2", 0.0
                    )
                ),
                "surface_diagnostic": surface,
                "SiO_term": term,
                "SiO_series_resistance": series,
                "SiO_flux_kg_hr": float(
                    snapshot.evap_flux.species_kg_hr.get("SiO", 0.0) or 0.0
                ),
                "headspace_mbar": dict(
                    snapshot.melt_headspace_composition_mbar or {}
                ),
            }
        )
    print("PROBE-JSON-BEGIN")
    print(json.dumps({"probe": "sio_first_tick_commanded_o2", "rows": rows}, sort_keys=True, default=str))
    print("PROBE-JSON-END")


def test_probe_sio_hourly_surface_and_flux(monkeypatch) -> None:
    from simulator.core import PyrolysisSimulator
    from simulator.runner import build_sio_yield_report
    from simulator.state import CampaignPhase

    original = PyrolysisSimulator._surface_backpressure_vector_for_flux
    current_feedstock = {"id": None}
    rows = []

    def capture_surface(self, flux, *args, **kwargs):
        partials = original(self, flux, *args, **kwargs)
        diagnostic = dict(
            getattr(self, "_surface_backpressure_diagnostic", {}) or {}
        )
        term = (diagnostic.get("closed_form_terms") or {}).get("SiO")
        if self.melt.campaign == CampaignPhase.C2A and isinstance(term, dict):
            rows.append(
                {
                    "feedstock": current_feedstock["id"],
                    "hour": int(self.melt.hour),
                    "siO_flux_kg_hr": float(
                        flux.species_kg_hr.get("SiO", 0.0) or 0.0
                    ),
                    "surface_o2_Pa": float(partials.get("O2", 0.0) or 0.0),
                    "carrier_flow_mol_s": diagnostic.get(
                        "carrier_molar_flow_mol_s"
                    ),
                    "denominator_mol_s": diagnostic.get("denominator_mol_s"),
                    "SiO_term": dict(term),
                }
            )
        return partials

    monkeypatch.setattr(
        PyrolysisSimulator,
        "_surface_backpressure_vector_for_flux",
        capture_surface,
    )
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
        sim = sims[0]
        snapshots = [
            {
                "hour": int(snapshot.hour),
                "siO_flux_kg_hr": float(
                    snapshot.evap_flux.species_kg_hr.get("SiO", 0.0) or 0.0
                ),
                "surface_o2_mbar": float(
                    snapshot.melt_headspace_composition_mbar.get("O2", 0.0)
                    or 0.0
                ),
                "mass_balance_error_pct": float(
                    snapshot.mass_balance_error_pct
                ),
            }
            for snapshot in sim.record.snapshots
            if snapshot.campaign == CampaignPhase.C2A
        ]
        print("PROBE-JSON-BEGIN")
        print(
            json.dumps(
                {
                    "probe": f"sio_hourly_surface_{feedstock}",
                    "sio_evolved_kg": report["sio_evolved_kg"],
                    "sio_evaporated_mol": diagnostics["sio_evaporated_mol"],
                    "closure_error_pct": diagnostics["closure_error_pct"],
                    "mass_balance_error_pct": diagnostics[
                        "mass_balance_error_pct"
                    ],
                    "surface_solves": [
                        row for row in rows if row["feedstock"] == feedstock
                    ],
                    "snapshots": snapshots,
                },
                sort_keys=True,
                default=str,
            )
        )
        print("PROBE-JSON-END")
