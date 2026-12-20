"""Replay pressure reads must preserve the live provider's key bytes."""

import copy

import pytest

from simulator.reduced_real_determinism import PT0DeterminismStore, canonical_json_bytes
from tests.test_reduced_real_pt0_determinism import _build_pt0_sim


@pytest.mark.parametrize("finite", [True, False], ids=["finite", "upstream"])
def test_replay_key_pressure_is_read_only(monkeypatch, finite):
    store = PT0DeterminismStore("replay")
    sim = _build_pt0_sim(store)
    sim._overhead_headspace_config = {"enabled": finite, "volume_m3": 2.0}
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"O2": 1.23456789}, material_origin="reagent"
    )
    sim._melt_headspace_composition_mbar = {"O2": 7.123456}
    sim.melt.oxygen_reservoir.headspace_transport_pO2_bar = 0.0  # Force fallback.

    # Freeze both controls from the original live path before serializing.
    commanded = sim._commanded_pO2_bar()
    transport = sim._vapor_pressure_dispatch_pO2_bar()
    reference = copy.copy(sim)
    reference._commanded_pO2_bar = lambda: commanded
    reference._vapor_pressure_dispatch_pO2_bar = lambda: transport
    expected = store._equilibrium_key(reference)
    overhead = sim._last_overhead_gas_equilibrium = {"p_O2_bar": 99.0}
    co2 = sim._headspace_co2_dissociation_diagnostic = {"p_O2_bar": 88.0}

    def forbidden(*args, **kwargs):
        pytest.fail("replay key dispatched chemistry")

    monkeypatch.setattr(type(sim._chem_kernel), "dispatch", forbidden)
    assert canonical_json_bytes(store._equilibrium_key(sim)) == canonical_json_bytes(expected)
    assert store.quantized_pO2_bar(sim) == expected["controls"]["pO2_bar"]
    assert sim._last_overhead_gas_equilibrium is overhead
    assert sim._headspace_co2_dissociation_diagnostic is co2
