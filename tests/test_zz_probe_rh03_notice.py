"""Controller probe (never merged): the rh03 SiO notice at green vs car."""
import json, sys


def test_zz_probe_rh03_notice():
    from simulator.runner import PyrolysisRun
    from simulator.run_executor import RunExecutor
    from tests.test_lab_geometry_runtime import dynamic_lab_schedule, dynamic_surface_geometry_fixture

    hours = 2
    schedule = dynamic_lab_schedule()
    schedule["id"] = "RH03-paired-temperature"
    schedule["furnace_ceiling_C"] = 2200.0
    for knot in schedule["melt_temperature_C"]:
        knot["value"] = 2200.0
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C2A", hours=hours,
        mass_kg=1000.0, backend_name="internal-analytical",
        setpoints_patch={"lab_geometry": dynamic_surface_geometry_fixture()},
        lab_schedule=schedule, force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    execution = RunExecutor().execute(run._session_config())
    document = run._build_output(execution)
    row = document["per_hour_summary"][0]
    meta = row["vapour_batch_summary"]["metadata"]
    out = {
        "T_C": row["T_C"],
        "by_species_SiO": meta.get("extrapolation_notices_by_species", {}).get("SiO"),
        "carrier_SiO": meta.get("carrier_notices_by_species", {}).get("SiO"),
    }
    print("PROBE6 " + json.dumps(out, default=str, sort_keys=True)[:6000], file=sys.stderr)
    raise AssertionError("probe: always fail so the captured stderr is printed")
