from __future__ import annotations

import json
import sys
from collections.abc import Mapping


def test_zz_probe_rh03_sio_transport_inputs(monkeypatch) -> None:
    from simulator.chemistry.kernel import ChemistryIntent
    from simulator.core import PyrolysisSimulator
    from simulator.runner import PyrolysisRun
    from simulator.run_executor import RunExecutor
    from tests.test_lab_geometry_runtime import (
        dynamic_lab_schedule,
        dynamic_surface_geometry_fixture,
    )

    dispatch_rows: list[dict[str, object]] = []
    original_dispatch = PyrolysisSimulator._dispatch_only

    def capture_dispatch(sim, intent, *args, **kwargs):
        result = original_dispatch(sim, intent, *args, **kwargs)
        if intent is ChemistryIntent.VAPOR_PRESSURE:
            diagnostic = dict(getattr(result, "diagnostic", {}) or {})
            provenance = diagnostic.get(
                "vapor_pressure_numerator_provenance", {}
            )
            sio = provenance.get("SiO") if isinstance(provenance, Mapping) else None
            if isinstance(sio, Mapping):
                reservoir = sim.melt.oxygen_reservoir
                overhead = sim.atom_ledger.physical_mol_by_account(
                    "process.overhead_gas"
                )
                controls = dict(kwargs.get("control_inputs", {}) or {})
                dispatch_rows.append({
                    "melt_hour": int(sim.melt.hour),
                    "temperature_C": float(sim.melt.temperature_C),
                    "pO2_bar_control_input": controls.get("pO2_bar"),
                    "pO2_bar_provider_diagnostic": diagnostic.get("pO2_bar"),
                    "pO2_bar_SiO_evaluator": sio.get("pO2_bar"),
                    "pO2_source": (
                        "control_inputs.pO2_bar from "
                        "_vapor_pressure_dispatch_pO2_bar"
                    ),
                    "SiO_P_eq_Pa": sio.get("P_eq_Pa"),
                    "SiO_P_reference_Antoine_Pa": sio.get(
                        "P_reference_Antoine_Pa"
                    ),
                    "headspace_O2_ledger_mol": float(
                        overhead.get("O2", 0.0) or 0.0
                    ),
                    "headspace_ledger_pO2_bar": getattr(
                        reservoir, "headspace_ledger_pO2_bar", None
                    ),
                    "headspace_transport_pO2_bar": getattr(
                        reservoir, "headspace_transport_pO2_bar", None
                    ),
                })
        return result

    monkeypatch.setattr(
        PyrolysisSimulator, "_dispatch_only", capture_dispatch
    )
    schedule = dynamic_lab_schedule()
    schedule["id"] = "RH03-paired-temperature"
    schedule["furnace_ceiling_C"] = 2200.0
    for knot in schedule["melt_temperature_C"]:
        knot["value"] = 2200.0
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C2A", hours=2,
        mass_kg=1000.0, backend_name="internal-analytical",
        setpoints_patch={"lab_geometry": dynamic_surface_geometry_fixture()},
        lab_schedule=schedule, force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    execution = RunExecutor().execute(run._session_config())
    document = run._build_output(execution)
    first_hour = document["per_hour_summary"][0]
    metadata = first_hour["vapour_batch_summary"]["metadata"]
    output = {
        "summary_hour_1_T_C": first_hour["T_C"],
        "summary_hour_1_SiO_notice": (metadata.get(
            "extrapolation_notices_by_species", {}
        ) or {}).get("SiO"),
        "hour_1_SiO_evaluator_dispatches": [
            row for row in dispatch_rows
            if row["melt_hour"] == 1 and row["temperature_C"] == 2200.0
        ],
        "all_SiO_evaluator_dispatches": dispatch_rows,
    }
    print(
        "RH03_SIO_PROBE "
        + json.dumps(output, default=str, sort_keys=True),
        file=sys.stderr,
    )
    raise AssertionError("paired rh03 SiO transport probe: intentional failure")
