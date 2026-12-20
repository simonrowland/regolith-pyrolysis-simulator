"""Controller probe for b-1225 (never merged): the ticket's SiO2-free/poor bulks straight through MAGEMinBackend.equilibrate."""
import json
import pytest
from simulator.melt_backend.magemin import MAGEMinBackend

BULKS = {
    "pure_Al2O3": {"Al2O3": 1.0}, "pure_MgO": {"MgO": 1.0},
    "CaO60_Al2O3_40": {"CaO": 0.6, "Al2O3": 0.4}, "Al2O3_95_Na2O_5": {"Al2O3": 0.95, "Na2O": 0.05},
    "SiO2_20_poor": {"SiO2": 0.20, "Al2O3": 0.30, "CaO": 0.30, "MgO": 0.20},
    "control_basalt": {"SiO2": 0.48, "TiO2": 0.02, "Al2O3": 0.14, "FeO": 0.12, "MgO": 0.11, "CaO": 0.11, "Na2O": 0.02},
}

@pytest.mark.parametrize("name", BULKS)
def test_zz_b1225(name):
    b = MAGEMinBackend(); b.initialize({})
    r = b.equilibrate(1600.0, BULKS[name], fO2_log=-9.0, pressure_bar=1.0)
    print("PROBE " + json.dumps({"bulk": name, "status": r.status, "reason": (r.diagnostics or {}).get("backend_status_reason"),
        "phases": list(r.phases_present or []), "liq": r.liquid_fraction, "warn": [str(w)[:120] for w in (r.warnings or [])][:2]}, default=str))
