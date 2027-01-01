"""Seconds-scale pressure checks using the recorded lunar h200 gas state."""
import math

import pytest

from simulator.condensation import _chapman_enskog_d_ab_m2_s
from simulator.overhead import OverheadGasModel, _crown_oxygen_escape, _sonic_conductance
from simulator.state import GAS_CONSTANT, MOLAR_MASS


T = 2473.15
AREA = .4101


def _sweep(model, command, flow_hr, records=(), **fixed):
    return model._solve_carrier_nested_surface_balance(
        records=records, cover_Pa=command, area_m2=AREA,
        reference_film_pressure_Pa=1000., oxygen_species="O2",
        carrier_flow=flow_hr / 3600, carrier_gas="N2" if records else "Ar",
        iteration_count=[0], temperature_K=T, **fixed,
    )


def test_sonic_envelope():
    model = OverheadGasModel()
    area = math.pi * .06**2
    assert 553 / 3600 / _sonic_conductance(area, T, .040) == pytest.approx(584, abs=1.)
    for command in (.0001, .1, 1., 20., 100., 1000., 2000.):
        for flow in (.001, 1., 36., 553., 2000.):
            result = _sweep(model, command, flow)
            pressure = result["total_pressure_Pa"]
            speed = flow / 3600 * GAS_CONSTANT * T / (pressure * area)
            assert speed < math.sqrt(1.3 * GAS_CONSTANT * T / .039948)
            assert pressure >= command
            if command == 20 and flow == 553:
                assert pressure == pytest.approx(584, abs=1.)
                assert result["conductance_state"]["cover_pressure_not_held"]["limiting_law"] == "sonic"
            if command == 1000 and flow == 36:
                assert pressure == command


def _h200():
    # Invert the recorded bulk-only law at h200. Preserve the measured
    # residual vapour and coproduct flows while repricing Fe and SiO.
    records = []
    other, oxygen = 7.66, 3.479
    for sp, rate, alpha in (("Fe", .0884, .02), ("SiO", .231, .52 * math.exp(-3685/T))):
        mass = MOLAR_MASS[sp] / 1000
        q = rate / mass / 3600
        other -= q * 3600
        oxygen -= .5 * q * 3600
        diffusivity = _chapman_enskog_d_ab_m2_s(sp, T, 1000., carrier="N2")
        gas = GAS_CONSTANT * T * .12 / (3.66 * diffusivity)
        kinetic = math.sqrt(2 * math.pi * mass * GAS_CONSTANT * T) / alpha
        records.append(dict(
            species=sp, molar_mass_kg_mol=mass, nu_o2=.5,
            r_interface=kinetic / mass, r_gas=gas / mass, r_melt=0.,
            p_o2_ref_Pa=72.9, p_o2_exponent=-.5,
            p_eq_ref_Pa=q * ((kinetic + gas) / AREA + 1000 * 3600 / (36 + 7.66 + 3.479)),
            oxygen_film_reference=gas * diffusivity / _chapman_enskog_d_ab_m2_s(
                "O2", T, 1000., carrier="N2"
            ),
        ))
    return records, dict(fixed_vapour_flow_mol_s={"Mg": other/3600},
                         fixed_o2_flow_mol_s=oxygen/3600)


def test_h200_film_and_downstream_feedback(batch_orders):
    model = OverheadGasModel()
    records, fixed = _h200()
    records[0]["p_o2_exponent"] = batch_orders[1]["Fe"]["pO2_exponent"]
    gradient = model._oxygen_film(records, 1000, AREA, 1000) * 3.479 / 3600
    assert gradient == pytest.approx(20., abs=3.)
    result = _sweep(model, 1000., 36., records, **fixed)
    flows = result["flows_mol_s"]
    assert result["total_pressure_Pa"] == 1000.
    assert flows["Fe"] * 3.6 * MOLAR_MASS["Fe"] == pytest.approx(.079, abs=.001)
    assert flows["SiO"] * 3.6 * MOLAR_MASS["SiO"] == pytest.approx(.23, rel=.15)
    bulk = result["partial_pressures_Pa"]["O2"]
    interface = result["conductance_state"]["interface_oxygen_Pa"]
    assert interface - bulk == pytest.approx(gradient * flows["O2"] * 3600 / 3.479)
    assert result["closed_form_terms"]["SiO"]["oxygen_partial_Pa"] == pytest.approx(interface)
    # FeO and SiO2 each release half an O2 molecule. Check O atoms and
    # mass independently of the fixed residual streams.
    oxygen = flows["O2"] - fixed["fixed_o2_flow_mol_s"]
    assert 2 * oxygen + flows["SiO"] == pytest.approx(flows["Fe"] + 2 * flows["SiO"], rel=1e-12)
    debit = flows["Fe"] * MOLAR_MASS["FeO"] + flows["SiO"] * MOLAR_MASS["SiO2"]
    credit = sum(flows[s] * MOLAR_MASS[s] for s in ("Fe", "SiO")) + oxygen * MOLAR_MASS["O2"]
    assert debit == pytest.approx(credit, rel=1e-12)
    model.configure_headspace({"downstream_pressure_bar": .01})
    restricted = _sweep(model, 1000., 36., records, **fixed)
    assert restricted["total_pressure_Pa"] > 1000.
    assert restricted["flows_mol_s"]["SiO"] < flows["SiO"]
    model.configure_headspace({})
    model._equipment_kg_s = .00035
    rated = _sweep(model, 1000., 36., records, **fixed)
    assert rated["flows_mol_s"]["SiO"] < restricted["flows_mol_s"]["SiO"]
    assert rated["conductance_state"]["cover_pressure_not_held"]["limiting_law"] == "equipment"
    assert math.fsum(q * MOLAR_MASS[s] / 1000 for s, q in rated["flows_mol_s"].items()
                     ) + .01 * MOLAR_MASS["N2"] / 1000 == pytest.approx(.00035, rel=1e-10)


def test_drawdown_and_crown(monkeypatch):
    model = OverheadGasModel()
    # A constant C=V/(RT hour) gives one residence time at all pressures.
    monkeypatch.setattr(model, "_outlet_conductance", lambda *a, **kw: (1.e-5 / 3600, "fixed"))
    stock, feed = model._drawdown(.001, 1.e-5, T, .032)
    assert stock == pytest.approx(1 - math.exp(-1))
    assert stock + feed == pytest.approx(1.)
    assert 1 / 3600 / _crown_oxygen_escape(.41, 1853, .9) == pytest.approx(.16, abs=.002)
    assert _crown_oxygen_escape(.41, 1853, 1.) == 0.


def test_open_vacuum_hertz_knudsen():
    # Declare a broad aperture, L/D so small that transmission is unity.
    model = OverheadGasModel(condenser_geometry_config={"initial_throat_area_m2": 10.})
    r = _h200()[0][1]
    r.update(p_eq_ref_Pa=1e-12, p_o2_exponent=0., nu_o2=0.)
    result = _sweep(model, 1.e-12, 1.e-8, [r])
    ideal = AREA * r["p_eq_ref_Pa"] / (r["molar_mass_kg_mol"] * r["r_interface"])
    assert result["flows_mol_s"]["SiO"] / ideal == pytest.approx(1., rel=.01)


@pytest.fixture(scope="module")
def batch_orders():
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from tests.chemistry.test_builtin_vapor_pressure_provider import _fe_redox_request
    from tests.test_overhead_accounting import _c4_crown_simulator

    sim = _c4_crown_simulator()
    provider = BuiltinVaporPressureProvider(sim.vapor_pressures)
    batch = provider.dispatch(_fe_redox_request(
        species_formula_registry=sim.species_formula_registry, intrinsic_fO2_log=-9.,
    ))
    return sim.vapour_rail_catalog, batch.diagnostic["vapor_pressure_numerator_provenance"]


def test_catalogue_oxygen_orders(batch_orders):
    from simulator.langmuir_surface_oxygen import _reaction_exponent

    catalog, rows = batch_orders
    # -nu(O2)/nu(vapour) from the declared reactions. All other
    # evaluated rows are congruent or independent of oxygen.
    groups = {
        -.25: "Na K AlO CrO PO2 GaO InO Li",
        -.5: "Mg Fe Ca Mn TiO Al2O2 SiO GeO K2 Na2 Ba Cu Li2 UOF2",
        -.75: "Al Cr PO Ga In",
        -1: "Si Ti Al2O Ca2 Mg2 Ba2 Cu2 Ga2O Ge Sn WO",
        -1.5: "Al2 W", .25: "AlO2 CrO2 LiO", .75: "CrO3",
        -2: "P4O6 Si2 Ge2 Sn2", -2.5: "P2", -5: "P4", -3: "Si3",
        .5: "FeO_association_gas NOF", -1/38: "FeO_gas",
        1: "NO2F", 1.5: "NO3F", -1.25: "Nb",
    }
    orders = {sp: n for n, names in groups.items() for sp in names.split()}
    assert orders.keys() <= catalog.species.keys()
    assert rows["Fe"]["pO2_exponent"] == -.5
    for sp, item in catalog.species.items():
        if item.evaluator is None:
            assert sp not in orders
            continue
        expected = orders.get(sp, 0.)
        order = _reaction_exponent(sp, rows.get(sp, {}), evaluator=item.evaluator, row=None)
        assert order == pytest.approx(expected), sp
        if sp in rows:
            assert rows[sp]["pO2_exponent"] == pytest.approx(expected)


def _duct(model, command, flow, declared=None):
    from simulator.state import CondensationTrain, EvaporationFlux, MeltState

    melt = MeltState(temperature_C=2200.)
    cover = {"N2": command}
    flows = flow if isinstance(flow, dict) else {"O2": flow}

    def trial(p):
        return model.surface_backpressure_partials(
            EvaporationFlux(species_kg_hr={s: q * 3.6 * MOLAR_MASS[s] for s, q in flows.items()}),
            melt, CondensationTrain(), cover_partials_Pa=cover,
            partial_pressure_guess_Pa={"O2": p - command},
            declared_escape_conductance_mol_s_Pa=declared, sink_pressures_Pa={s: 0. for s in flows},
        )

    result = model.solve_fixed_flux_total_pressure(
        cover_pressure_Pa=command, state_at_total_pressure=trial,
    )
    return sum(model.surface_balance_full_partials(
        melt, cover, result["partial_pressures_Pa"],
    ).values())


def test_duct_downstream_floor():
    assert _duct(OverheadGasModel({"downstream_pressure_bar": .02}), 1000., 1e-16) >= 2000.


def test_declared_conductance_limits():
    from simulator.overhead import OverheadConfigurationError

    model = OverheadGasModel()
    declared = {"O2": .01}
    p = _duct(model, 0., 1., declared)
    assert p == pytest.approx(1 / _sonic_conductance(math.pi * .06**2, T, .031998))
    model._equipment_kg_s = .01
    with pytest.raises(OverheadConfigurationError, match="no_finite_root"):
        _duct(model, 0., 1., declared)


def test_continuous_throughput():
    from simulator.condensation import _knudsen_number

    model = OverheadGasModel()
    last = 0.
    for i in range(5001):
        p = 1e-6 * (2e9 ** (i / 5000))
        kn = _knudsen_number(p, T, .12, carrier_gas="N2")
        c, _ = model._outlet_conductance(p, 0., T, .028014, kn)
        assert c * p > last
        last = c * p


def test_transition_root():
    result = OverheadGasModel()._solve_carrier_nested_surface_balance(
        records=[], cover_Pa=20., area_m2=AREA, reference_film_pressure_Pa=1000.,
        oxygen_species="O2", carrier_flow=.003740, carrier_gas="N2",
        iteration_count=[0], temperature_K=T,
    )
    assert result["total_pressure_Pa"] == pytest.approx(38.853, abs=.001)


def test_crown_return_is_not_stock():
    from simulator.state import CampaignPhase, MeltState

    melt = MeltState(campaign=CampaignPhase.C4)
    assert OverheadGasModel().surface_balance_full_partials(
        melt, {"O2": 5.}, {"O2": .16075},
    ) == {"O2": 5.}


def test_stock_with_inlet_obeys_rating():
    from simulator.thermal_train import FiniteCapacity
    from tests.test_overhead_accounting import _c4_crown_simulator, _prepare_c3_duct_hour

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    sim._configure_overhead_headspace(headspace_config={
        "enabled": True, "volume_m3": 1., "temperature_offset_K": 0.,
    })
    sim.melt.temperature_C = 2200.
    sim.melt.p_total_mbar = 1.
    sim._surface_backpressure_partials_Pa = {"O2": 100.}
    sim._surface_backpressure_diagnostic = {"balance_flux_kg_hr": {"O2": .001}}
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"O2": 300.}, source="test", material_origin="feedstock",
    )
    transport = sim._surface_transport(FiniteCapacity(1.26))
    assert transport.swallowed_flux_kg_hr == pytest.approx(1.26)


def test_x02_h176_iron(batch_orders):
    # Invert the recorded 146.3 mol/h exhaust and 70 Pa interface O2.
    # SiO already saw the interface. Fe was priced at the bulk partial.
    # Inverting the sonic law at the recorded pressure gives M=.03890
    # kg/mol. Subtract N2, Fe, SiO and oxygen to get .0555 kg/mol for
    # the residual. Use Mn (.05494) as its mass proxy.
    model = OverheadGasModel()
    records, _ = _h200()
    p, total = 152.3, 146.3
    oxygen = 70 / (p / total + model._oxygen_film(records, p, AREA, 1000) / 3600)
    residual = total - 36 - oxygen
    for r, kg in zip(records, (.804, 2.408)):
        q = kg / r["molar_mass_kg_mol"]
        r["p_o2_ref_Pa"] = p * oxygen / total if r["species"] == "Fe" else 70.
        r["p_eq_ref_Pa"] = q * p / total + kg * (
            r["r_interface"] + r["r_gas"] * p / 1000
        ) / (3600 * AREA)
        residual -= q
        oxygen -= q / 2
    records[0]["p_o2_exponent"] = batch_orders[1]["Fe"]["pO2_exponent"]
    result = _sweep(model, 20., 36., records, fixed_o2_flow_mol_s=oxygen / 3600,
                    fixed_vapour_flow_mol_s={"Mn": residual / 3600})
    flows = result["flows_mol_s"]
    assert flows["Fe"] * 3.6 * MOLAR_MASS["Fe"] == pytest.approx(.588, rel=.02)
    assert 2 * (flows["O2"] - oxygen / 3600) == pytest.approx(
        flows["Fe"] + flows["SiO"], rel=1e-12,
    )


def test_recorded_film_flags():
    from simulator.runner import build_per_hour_summary
    from simulator.state import Atmosphere, CampaignPhase, EvaporationFlux
    from tests.test_overhead_accounting import _c4_crown_simulator

    sim = _c4_crown_simulator()
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.temperature_C = 2200.
    sim.melt.melt_surface_area_m2 = AREA
    sim.overhead_model.pipe_diameter_m = .12
    records, _ = _h200()
    for r in records:
        r["reference_film_pressure_Pa"] = 1000.
    sim._surface_equilibrium_species_records = records
    # Replay the two recorded high-loading hours, then a small vapour
    # load in oxygen where only the combined partials exceed total.
    for fe, sio, sweep in ((.804, 2.408, True), (.862, 1.573, True), (0., .001, False)):
        sim.melt.atmosphere = Atmosphere.PN2_SWEEP if sweep else Atmosphere.CONTROLLED_O2
        sim.melt.background_gas_species = "N2" if sweep else "O2"
        sim.melt.p_total_mbar = .2
        sim.melt.pO2_mbar = 0. if sweep else .2
        sim._surface_backpressure_vector_for_flux(
            EvaporationFlux(species_kg_hr={"Fe": fe, "SiO": sio})
        )
        row = build_per_hour_summary(sim, sim._make_snapshot())
        assert "dilute_film_limit_exceeded" in row["surface_backpressure_flags"]
        metadata = row["vapour_batch_summary"]["metadata"]
        assert metadata["dilute_film_limit_exceeded"]["ratio"] > 1
        if sweep:
            notice = metadata["cover_pressure_not_held"]
            assert notice["solved_Pa"] > notice["commanded_Pa"] == 20
            assert notice["molar_flow_mol_s"] > .01
            assert notice == sim._surface_backpressure_diagnostic["cover_pressure_not_held"]


def test_missing_reaction_order_refused():
    from simulator.overhead import OverheadConfigurationError

    record = _h200()[0][0]
    del record["p_o2_exponent"]
    with pytest.raises(OverheadConfigurationError, match="oxygen reaction order"):
        OverheadGasModel._surface_equilibrium_pressure_Pa(record, 90.)


def test_mixed_duct_sonic():
    from simulator.overhead import OverheadConfigurationError

    model = OverheadGasModel()
    flows = {"Fe": .05, "SiO": .05}
    declared = dict.fromkeys(flows, .01)
    model._equipment_kg_s = 21.6 / 3600
    p = _duct(model, 0., flows, declared)
    mass = (MOLAR_MASS["Fe"] + MOLAR_MASS["SiO"]) / 2000
    assert p * _sonic_conductance(math.pi * .06**2, T, mass) == pytest.approx(.1, rel=1e-10)
    model._equipment_kg_s = 14.4 / 3600
    with pytest.raises(OverheadConfigurationError, match="no_finite_root"):
        _duct(model, 0., flows, declared)


def test_short_tube_flag():
    result = _sweep(OverheadGasModel(), 20., .003740 * 3600)
    assert "molecular_long_tube_extrapolation" in result["conductance_state"]["flags"]


def test_live_pressure_drawdown():
    model = OverheadGasModel()
    model.pipe_diameter_m = .007
    beta = 1 / (GAS_CONSTANT * T)
    removed, _ = model._drawdown(1500 * beta, beta, T, .031998)
    assert removed == pytest.approx(.7633, abs=.00005)


@pytest.mark.parametrize("sweep", [False, True])
def test_opening_stock_shares_outlet(sweep):
    from simulator.thermal_train import FiniteCapacity
    from tests.test_overhead_accounting import _c4_crown_simulator, _prepare_c3_duct_hour

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    sim._configure_overhead_headspace(headspace_config={
        "enabled": True, "volume_m3": 1., "temperature_offset_K": 0.,
        "downstream_pressure_bar": 0. if sweep else .01,
    })
    sim.melt.temperature_C = 2200.
    beta = 1 / (GAS_CONSTANT * T)
    opening = (1000 if sweep else 999) * beta
    feed = 0. if sweep else .5 * beta
    sim._surface_backpressure_partials_Pa = {"O2": 1001.}
    sim._surface_backpressure_diagnostic = {
        "balance_flux_kg_hr": {"O2": feed * .031998},
        "carrier_molar_flow_mol_s": .01 if sweep else 0.,
        "carrier_gas": "N2",
    }
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"O2": opening + feed}, source="test", material_origin="feedstock",
    )
    transport = sim._surface_transport(FiniteCapacity(1.008720), {"O2": opening})
    if sweep:
        sweep_out = 36 - sim._surface_sweep_mol["N2"]
        assert sweep_out * .028014 + transport.swallowed_flux_kg_hr <= 1.008720 + 1e-12
    else:
        assert transport.swallowed_flux_kg_hr == 0.
    sim._dispatch_overhead_bleed(effective_transport_capacity=transport)
    retained = sim._overhead_holdup_mol().get("O2", 0.)
    vented = sim.atom_ledger.mol_by_account("terminal.oxygen_melt_offgas_stored").get("O2", 0.)
    assert retained + vented == pytest.approx(opening + feed, rel=1e-12)
    assert vented == pytest.approx(transport.outflow_mol["O2"], rel=1e-12)


def test_drawdown_resolution_and_shared_limits(monkeypatch):
    from scipy import integrate

    model = OverheadGasModel()
    beta = 1 / (GAS_CONSTANT * T)
    original = integrate.solve_ivp
    outlet = model._outlet_conductance

    def checked(p, down, temperature, mass, kn, **kwargs):
        c, law = outlet(p, down, temperature, mass, kn, **kwargs)
        q = c * (p - down)
        area = math.pi * (model.pipe_diameter_m / 2)**2
        assert q <= _sonic_conductance(area, temperature, mass) * p * (1 + 1e-14)
        assert q * mass <= kwargs["rating"] * (1 + 1e-14)
        return c, law

    monkeypatch.setattr(model, "_outlet_conductance", checked)
    for diameter in (.001, .007, .12):
        model.pipe_diameter_m = diameter
        for pressure in (1., 1000., 1500.):
            stock = pressure * beta
            for feed, rating in ((0., math.inf), (36., 1.008720), (36., math.inf)):
                def run():
                    return model._drawdown(stock, beta, T, .031998, feed_mol=feed,
                                           feed_mass=.028014, rating=rating / 3600)

                once = run()
                with monkeypatch.context() as patch:
                    patch.setattr(integrate, "solve_ivp", lambda *a, **kw: original(*a, **kw, max_step=.25))
                    refined = run()
                assert refined == pytest.approx(once, rel=1e-9, abs=0.)
                old, new = once
                assert old * stock * .031998 + new * feed * .028014 <= rating + 1e-12
                assert 0 <= old <= 1 and 0 <= new <= 1


def test_steady_stock_unchanged():
    from simulator.condensation import _knudsen_number

    model = OverheadGasModel()
    beta = 1 / (GAS_CONSTANT * T)
    for p in (1., 100., 1000.):
        c, _ = model._outlet_conductance(p, 0., T, .031998, _knudsen_number(p, T, .12))
        stock = p * beta
        feed = c * p * 3600
        old, new = model._drawdown(stock, beta, T, .031998, feed_mol=feed)
        assert stock * (1 - old) + feed * (1 - new) == pytest.approx(stock, rel=1e-9)


def _split_sim(monkeypatch, *, temperature=1600., liquid=True, crown=False):
    from simulator.state import Atmosphere, CampaignPhase
    from tests.test_overhead_accounting import _gas_train_sim

    sim = _gas_train_sim(mass_kg=1.)
    sim._configure_overhead_headspace(headspace_config={
        "enabled": True, "volume_m3": 1., "temperature_offset_K": 0.,
        "downstream_pressure_bar": 0.,
    })
    melt = sim.melt
    melt.campaign = CampaignPhase.C4
    melt.atmosphere = Atmosphere.CONTROLLED_O2
    melt.temperature_C = temperature
    melt.p_total_mbar = 10.
    melt.pO2_mbar = .2 if crown else 0.
    if not crown:
        melt.campaign = CampaignPhase.C3_NA
        melt.p_total_mbar = 0.
    monkeypatch.setattr(sim, "_resolved_melt_redox_gate_authority", lambda *a, **kw: None)
    monkeypatch.setattr(sim, "_melt_redox_temperature_shift_is_liquid", lambda *a, **kw: liquid)
    monkeypatch.setattr(sim, "_melt_redox_source_capacity_mol_per_ln_fO2", lambda **kw: 4.62)
    monkeypatch.setattr(sim, "_oxygen_exchange_effective_melt_depth_m", lambda: .079992)
    monkeypatch.setattr(sim, "_oxygen_exchange_k_m_s", lambda t: (2e-5, "test"))
    sim._reset_redox_source_diagnostics_for_hour()
    return sim


def _split_hour(monkeypatch, *, opening=0., interface=10**-3.58, temperature=1600.,
                liquid=True, crown=False, q=.97, credit=None):
    from simulator.core import OXYGEN_MOLAR_MASS_KG_PER_MOL
    from simulator.state import EvaporationFlux

    sim = _split_sim(monkeypatch, temperature=temperature, liquid=liquid, crown=crown)
    melt = sim.melt
    ledger = sim.atom_ledger
    ledger.load_external_mol("process.cleaned_melt", {"Fe2O3": .1},
                             source="test", material_origin="feedstock")
    if opening:
        ledger.load_external_mol("process.overhead_gas", {"O2": opening},
                                 source="test", material_origin="feedstock")
    sim._refresh_oxygen_reservoir_without_exchange(
        melt_intrinsic_fO2_log=-3.95, reference_T_K=temperature + 273.15,
    )
    sim._outflow_exchange = sim._open_outflow_oxygen()
    credit = q if credit is None else credit
    if credit:
        ledger.load_external_mol("process.overhead_gas", {"O2": credit},
                                 source="test", material_origin="feedstock")
    # Choose constant escape conductance to reproduce the linear hand case.
    conductance = q / (3600 * (interface * 1e5 - melt.pO2_mbar * 100))
    if crown:
        melt.melt_surface_area_m2 = conductance / _crown_oxygen_escape(1., temperature + 273.15, .9)
    else:
        monkeypatch.setattr(sim.overhead_model, "_duct_conductances",
                            lambda *args: ({"O2": conductance}, "declared"))
    sim._surface_backpressure_vector_for_flux(EvaporationFlux(
        species_kg_hr={"O2": q * OXYGEN_MOLAR_MASS_KG_PER_MOL},
    ))
    before = ledger.mol_by_account("process.cleaned_melt")
    sim._settle_evaporative_redox_after_batch(same_hour_inlet_o2_mol=0.)
    after = ledger.mol_by_account("process.cleaned_melt")
    breakdown = sim._redox_source_breakdown_diagnostic()
    split = breakdown["fe_redox_respeciation"]
    u = split["melt_o2_uptake_mol"]
    assert split["released_o2_mol"] == pytest.approx(q)
    # 4 FeO + O2 -> 2 Fe2O3. Check both elements against real postings.
    gas = ledger.mol_by_account("process.overhead_gas").get("O2", 0.)
    ferric = after.get("Fe2O3", 0.) - before["Fe2O3"]
    assert gas == pytest.approx(opening + credit - u)
    assert ferric == pytest.approx(2 * u)
    for element, count in (("Fe", (1, 2, 0)), ("O", (1, 3, 2)),
                           ("mass", tuple(MOLAR_MASS[sp] for sp in ("FeO", "Fe2O3", "O2")))):
        def total(melt, oxygen):
            return math.fsum(n * c for n, c in zip(
                (melt["FeO"], melt.get("Fe2O3", 0.), oxygen), count
            ))
        initial = total(before, opening + credit)
        assert abs(total(after, gas) - initial) * 100 / initial <= 5e-12, element
    assert melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        -3.95 + u / (4.62 * math.log(10))
    )
    return u, breakdown, sim


@pytest.mark.parametrize("crown", [False, True])
def test_outflow_oxygen_split(monkeypatch, crown):
    from scipy.optimize import brentq

    # Independent pressure root in bar. The crown retains a 20 Pa cover.
    cover = .0002 if crown else 0.
    interface = 10**-3.58

    def uptake(p):
        return 4.62 * (1 - math.exp(-1 / 1.111)) * math.log(p / 10**-3.95)

    p = brentq(lambda p: uptake(p) - .97 * (interface - p) / (interface - cover),
               10**-3.95, interface)
    u, _, _ = _split_hour(monkeypatch, crown=crown)
    assert u == pytest.approx(min(.97, uptake(p)))
    trace, _, _ = _split_hour(monkeypatch, opening=1e-6, crown=crown)
    assert trace == pytest.approx(u, rel=1e-5)


def test_outflow_oxygen_release(monkeypatch):
    u, breakdown, sim = _split_hour(monkeypatch, interface=1e-10)
    assert u < 0.
    notice, = breakdown["notices"]
    assert notice["kind"] == "melt_o2_stock_limited"
    # Zero O2 cover. Release adds -u mol to the 0.97 mol source.
    split = breakdown["fe_redox_respeciation"]
    assert split["interface_oxygen_Pa"] == pytest.approx(1e-5 * (1 - u / .97))
    assert split["post_uptake_oxygen_Pa"] == split["interface_oxygen_Pa"]
    assert sim.atom_ledger.mol_by_account("process.cleaned_melt").get("Fe2O3", 0.) == 0.


@pytest.mark.parametrize("temperature,liquid", [(2150., True), (1600., False)])
def test_outflow_oxygen_withheld(monkeypatch, temperature, liquid):
    u, breakdown, sim = _split_hour(monkeypatch, temperature=temperature, liquid=liquid)
    assert u == 0.
    notice, = breakdown["notices"]
    assert notice["kind"] == "melt_o2_uptake_withheld"
    assert notice["reason"] == ("fe_redox_respeciation_temperature_unauthorized"
                                if liquid else "fe_redox_respeciation_not_liquid")
    transport = sim._surface_transport(sim._cold_train_capacity_policy()[0], {})
    assert transport.outflow_mol["O2"] > 0.


@pytest.mark.parametrize("cover,fugacity,q,film,other,rated", [
    (20., 17., -.075, 5 / .075, 0., False),
    (100., 60., .1, 50., 55., False),
    (5., 10., 0., 50., 0., False),
    (100., 50.4, .1, 50., 55., True),  # U0 fits
    (100., 51.9, .1, 50., 55., True),  # only the root fits
    (100., 500., .1, 50., 55., True),  # outlet limits release
])
def test_signed_oxygen_balance(monkeypatch, cover, fugacity, q, film, other, rated):
    from simulator.core import OXYGEN_MOLAR_MASS_KG_PER_MOL, resolve_species_formula
    from simulator.state import EvaporationFlux

    sim = _split_sim(monkeypatch)
    melt = sim.melt
    melt.p_total_mbar = melt.pO2_mbar = cover / 100
    monkeypatch.setattr(sim, "_melt_redox_source_capacity_mol_per_ln_fO2", lambda **kw: 1.)
    monkeypatch.setattr(sim, "_oxygen_exchange_effective_melt_depth_m", lambda: .072)
    sim._refresh_oxygen_reservoir_without_exchange(
        melt_intrinsic_fO2_log=math.log10(fugacity / 1e5), reference_T_K=1873.15,
    )
    ledger = sim.atom_ledger
    ferric = 100. if rated else (.4 if other else .1)
    ledger.load_external_mol("process.cleaned_melt", {"Fe2O3": ferric},
                             source="test", material_origin="feedstock")
    ledger.load_external_mol("process.overhead_gas", {"O2": .1},
                             source="test", material_origin="feedstock")
    species = "CrO3" if q < 0 else "SiO2"
    mass = resolve_species_formula(species, sim.species_formula_registry).molar_mass_kg_per_mol()
    if q < 0:
        # 1/2 Cr2O3 + 3/4 O2 -> CrO3
        debit = .75 * OXYGEN_MOLAR_MASS_KG_PER_MOL / mass
        sim.vapor_pressures["oxide_vapors"][species] = dict(
            parent_oxide="Cr2O3", stoich_oxide_per_vapor=1 - debit, stoich_O2_per_vapor=-debit,
        )
    rates = {species: .1 * mass}
    if q > 0:
        rates["O2"] = q * OXYGEN_MOLAR_MASS_KG_PER_MOL
    # Other vapour escapes freely or contributes 55 Pa. O2 contributes
    # 50 Pa per mol/h, displacing an equal pressure of commanded cover.
    conductances = {species: .1 / (3600 * other) if other else 1e10, "O2": 1 / (3600 * 50)}
    monkeypatch.setattr(sim.overhead_model, "_duct_conductances", lambda *args: (conductances, "declared"))
    sim._surface_equilibrium_species_records = [dict(
        species=species, molar_mass_kg_mol=mass, reference_film_pressure_Pa=cover,
        oxygen_film_reference=film * 3600 * melt.melt_surface_area_m2, r_gas=0.,
    )]
    if rated:
        # The old ferric endpoint releases 50 mol. Only 0.020 mol more
        # O2 fits alongside the committed vapour and oxygen source.
        sim.overhead_model._equipment_kg_s = (
            sum(rates.values()) + .020 * OXYGEN_MOLAR_MASS_KG_PER_MOL
        ) / 3600
    sim._outflow_exchange = sim._open_outflow_oxygen()
    partials = sim._surface_backpressure_vector_for_flux(EvaporationFlux(species_kg_hr=rates))
    published = sim._surface_backpressure_diagnostic
    if other:
        from simulator.overhead import read_hour_wall_oxygen_partial_Pa

        sim._lock_surface_wall_oxygen(partials)
        reservoir = sim._refresh_oxygen_reservoir_transport_pO2_for_vapor()
        assert read_hour_wall_oxygen_partial_Pa(melt) == pytest.approx(cover - other)
        assert reservoir.headspace_transport_pO2_bar * 1e5 == pytest.approx(cover - other)
    sim._settle_outflow_oxygen(0.)
    assert sim._surface_backpressure_diagnostic is published
    report = sim._redox_source_breakdown_diagnostic()
    split = report["fe_redox_respeciation"]
    assert split == report["fe_redox_respeciation_attempts"][-1]
    assert split["released_o2_mol"] == pytest.approx(q)
    u = split["melt_o2_uptake_mol"]
    p = cover - other + film * (q - u)
    assert split["interface_oxygen_Pa"] == pytest.approx(p)
    assert split["post_uptake_oxygen_Pa"] == pytest.approx(p)
    if rated and fugacity == 500.:
        assert u == pytest.approx(-.020, rel=1e-10)
        assert split["outlet_limited"]
        assert any(n["kind"] == "melt_o2_release_outlet_limited" for n in report["notices"])
    elif q:
        assert u == pytest.approx((1 - math.exp(-1)) * math.log(p / fugacity))
        if rated:
            assert -.020 < u < 0.
            assert not split.get("outlet_limited")
        else:
            assert u == pytest.approx(-.02148 if q < 0 else -.07156, abs=1e-5)
    else:
        assert u == pytest.approx(-.05)
        assert p > 5.


def test_stagnant_wall_transport(monkeypatch):
    from simulator.overhead import read_hour_wall_oxygen_partial_Pa, store_hour_wall_oxygen_partial_Pa
    from simulator.state import Atmosphere, EvaporationFlux

    sim = _split_sim(monkeypatch, temperature=1400.)
    sim.melt.atmosphere = Atmosphere.HARD_VACUUM
    opening = {"O2": .001}
    sim.atom_ledger.load_external_mol("process.overhead_gas", opening,
                                      source="test", material_origin="feedstock")
    store_hour_wall_oxygen_partial_Pa(sim.melt, opening, host=sim, lock=True)
    partials = sim._surface_backpressure_vector_for_flux(EvaporationFlux(species_kg_hr={"SiO2": .001}))
    sim._lock_surface_wall_oxygen(partials)
    reservoir = sim._refresh_oxygen_reservoir_transport_pO2_for_vapor()
    expected = .001 * GAS_CONSTANT * 1673.15
    assert read_hour_wall_oxygen_partial_Pa(sim.melt) == pytest.approx(expected)
    assert reservoir.headspace_transport_pO2_bar * 1e5 == pytest.approx(expected)


@pytest.mark.parametrize("debit", [.5, 2.])
def test_fixed_sweep_consumes_inlet_oxygen_without_publishing(monkeypatch, debit):
    from simulator.core import OXYGEN_MOLAR_MASS_KG_PER_MOL
    from simulator.overhead import clear_hour_wall_oxygen
    from simulator.state import Atmosphere, EvaporationFlux

    sim = _split_sim(monkeypatch)
    melt = sim.melt
    melt.atmosphere = Atmosphere.PN2_SWEEP
    melt.p_total_mbar = 1.
    melt.pO2_mbar = 1 / 37  # 1 mol/h O2 per 36 mol/h N2
    clear_hour_wall_oxygen(melt)
    notice = melt._hour_wall_oxygen_notice = {"reason": "no_headspace_volume"}
    trial = sim._fixed_flux_surface_state(EvaporationFlux(
        species_kg_hr={"O2": -debit * OXYGEN_MOLAR_MASS_KG_PER_MOL},
    ))
    oxygen = max(0., 1 - debit)
    assert trial["partial_pressures_Pa"].get("O2", 0.) == pytest.approx(100 * oxygen / (36 + oxygen))
    assert not hasattr(melt, "_hour_wall_oxygen_cache")
    assert melt._hour_wall_oxygen_notice is notice


@pytest.mark.parametrize("fugacity", [7.5, 10.])
def test_zero_source_keeps_downstream_boundary(monkeypatch, fugacity):
    from simulator.core import OXYGEN_MOLAR_MASS_KG_PER_MOL
    from simulator.state import EvaporationFlux

    sim = _split_sim(monkeypatch)
    sim.melt.p_total_mbar = sim.melt.pO2_mbar = .05
    sim.overhead_model._downstream_pressure_override = 10 / 1e5
    monkeypatch.setattr(sim.overhead_model, "_duct_conductances", lambda *args: ({"O2": 1 / 3600}, "declared"))
    monkeypatch.setattr(sim, "_melt_redox_source_capacity_mol_per_ln_fO2", lambda **kw: 1.)
    monkeypatch.setattr(sim, "_oxygen_exchange_effective_melt_depth_m", lambda: .072)
    sim._refresh_oxygen_reservoir_without_exchange(
        melt_intrinsic_fO2_log=math.log10(fugacity / 1e5), reference_T_K=1873.15,
    )
    sim.atom_ledger.load_external_mol("process.overhead_gas", {"O2": .3},
                                      source="test", material_origin="feedstock")
    for q in (-1e-9, 0., 1e-9):
        trial = sim._fixed_flux_surface_state(EvaporationFlux(
            species_kg_hr={"O2": q * OXYGEN_MOLAR_MASS_KG_PER_MOL},
        ))
        assert trial["partial_pressures_Pa"]["O2"] == pytest.approx(10.)
    sim._outflow_exchange = sim._open_outflow_oxygen()
    # At 7.5 Pa the true root consumes opening stock beyond the .1 mol source.
    sim._surface_backpressure_vector_for_flux(EvaporationFlux(
        species_kg_hr={"O2": .1 * OXYGEN_MOLAR_MASS_KG_PER_MOL},
    ))
    # An hour books the released O2 before it settles the melt's uptake.
    sim.atom_ledger.load_external_mol("process.overhead_gas", {"O2": .1},
                                      source="test", material_origin="feedstock")
    sim._settle_outflow_oxygen(0.)
    split = sim._redox_source_breakdown_diagnostic()["fe_redox_respeciation"]
    assert split["melt_o2_uptake_mol"] == pytest.approx((1 - math.exp(-1)) * math.log(10 / fugacity))
    assert split["post_uptake_oxygen_Pa"] == pytest.approx(10.)
