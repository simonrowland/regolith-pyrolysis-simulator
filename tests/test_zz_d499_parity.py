"""Controller probe (never merged): d-499 parity of routed O2 between green and car."""
import json
import math
import sys

from simulator.core import ChemistryIntent
from tests.test_sso_r_r20_state import _make_sim, _transition_account_species_mol


def test_zz_d499_parity():
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim.atom_ledger.load_external_mol(
        "reservoir.fo2_buffer", {"O2": 1000.0},
        source="test oxygen for ferric saturation", material_origin="feedstock",
    )
    controls = {"oxygen_source": "fo2_buffer", "internal_o2_capacity_mol": 1000.0}
    result = sim._dispatch_only(
        ChemistryIntent.FE_REDOX_RESPECIATION, fO2_log=78.0, control_inputs=controls,
    )
    sim._commit_proposal(
        ChemistryIntent.FE_REDOX_RESPECIATION, result.transition,
        diagnostic=result.diagnostic, control_inputs=controls,
    )
    sim.atom_ledger.load_external_mol(
        "process.cleaned_melt", {"FeO": 0.1},
        source="test trace ferrous evaporand", material_origin="feedstock",
    )
    sim._project_cleaned_melt_from_atom_ledger()
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = 78.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    buf0 = sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get("O2", 0.0)
    gas0 = sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)
    melt0 = dict(sim.atom_ledger.mol_by_account("process.cleaned_melt"))
    n0 = len(sim.atom_ledger.transitions)
    sim._credit_evaporation_transition("Fe", 0.001, 0.001, sim.vapor_pressures["metals"]["Fe"])
    sim._settle_evaporative_redox_after_batch()
    buf1 = sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get("O2", 0.0)
    gas1 = sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)
    melt1 = dict(sim.atom_ledger.mol_by_account("process.cleaned_melt"))
    out = {
        "fO2_log_after": sim._current_melt_redox_fO2_log(),
        "buffer_O2_delta_mol": buf1 - buf0,
        "overhead_O2_delta_mol": gas1 - gas0,
        "melt_FeO_delta": melt1.get("FeO", 0.0) - melt0.get("FeO", 0.0),
        "melt_Fe2O3_delta": melt1.get("Fe2O3", 0.0) - melt0.get("Fe2O3", 0.0),
        "transitions": [t.name for t in sim.atom_ledger.transitions[n0:]],
        "per_transition_overhead_O2_credit": [
            _transition_account_species_mol(sim, t, side="credits", account="process.overhead_gas", species="O2")
            for t in sim.atom_ledger.transitions[n0:]
        ],
        "fe_diag_flags": list((getattr(sim, "_last_fe_redox_respeciation_diagnostic", {}) or {}).get("flags", []) or []),
        "fe_diag_excess": {k: v for k, v in ((getattr(sim, "_last_fe_redox_respeciation_diagnostic", {}) or {}).items()) if "excess" in k.lower() or "oxygen" in k.lower()},
    }
    print("PROBE " + json.dumps(out, sort_keys=True, default=str), file=sys.stderr, flush=True)
    raise AssertionError("probe: always fail so the captured stderr is printed")
