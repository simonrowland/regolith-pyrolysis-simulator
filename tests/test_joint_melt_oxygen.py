"""Independent two-vapour sweep and crown balances."""
import math

import pytest
from scipy.optimize import brentq, root

from simulator.core import AccountingError
from simulator.overhead import O2_KG_PER_MOL, OverheadConfigurationError
from simulator.state import Atmosphere, CampaignPhase, EvaporationFlux
from tests.test_surface_outlet import AREA, _split_sim, _sweep


@pytest.mark.parametrize("f,inlet", [(1., 0.), (12., 0.), (1., .1)])
def test_joint_sweep(monkeypatch, f, inlet):
    sim = _split_sim(monkeypatch)
    sim.atom_ledger.load_external_mol("process.cleaned_melt", {"Fe2O3": 1.},
                                      source="test", material_origin="feedstock")
    sim._refresh_oxygen_reservoir_without_exchange(
        melt_intrinsic_fO2_log=math.log10(f / 1e5), reference_T_K=1873.15,
    )
    records = _vapours()
    coefficient = 4.62 * (1 - math.exp(-1 / 1.111))

    def balances(values):
        p, fe, mg = values
        net = inlet + (fe + mg) / 2 - coefficient * math.log(p / f)
        total = 36 + fe + mg + net
        return (p - 1000 * net / total,
                fe - .01 * (16 * math.sqrt(4 / p) - 1000 * fe / total),
                mg - .01 * (8 * math.sqrt(4 / p) - 1000 * mg / total))

    expected = root(balances, [f, .1, .05], tol=1e-12)
    assert expected.success
    p, fe, mg = expected.x
    exchange = sim._open_outflow_oxygen()
    result = _sweep(sim.overhead_model, 1000., 36., records, exchange=exchange,
                    carrier_inlet_o2_flow_mol_s=inlet / 3600)
    interface = result["conductance_state"]["interface_oxygen_Pa"]
    assert interface == pytest.approx(p, rel=1e-9)
    for sp, rate in (("Fe", fe), ("Mg", mg)):
        assert result["flows_mol_s"][sp] * 3600 == pytest.approx(rate, rel=1e-9)
        priced = result["closed_form_terms"][sp]["oxygen_partial_Pa"]
        assert priced == pytest.approx(interface, rel=1e-9)
    assert exchange.uptake == pytest.approx(coefficient * math.log(p / f), rel=1e-9)
    assert (exchange.uptake > 0) == (f == 1.)


@pytest.mark.parametrize("liquid,capacity", [(False, 4.62), (True, 0.)])
def test_inactive_exchange_keeps_sweep(monkeypatch, liquid, capacity):
    from tests.test_surface_outlet import _h200

    sim = _split_sim(monkeypatch, liquid=liquid)
    monkeypatch.setattr(sim, "_melt_redox_source_capacity_mol_per_ln_fO2", lambda **kw: capacity)
    records, fixed = _h200()
    args = sim.overhead_model, 1000., 36., records
    expected = _sweep(*args, **fixed)
    exchange = sim._open_outflow_oxygen()
    assert _sweep(*args, **fixed, exchange=exchange) == expected
    assert exchange.uptake == 0.


def _vapours():
    # Each species has K=.01 mol/(h Pa). Both release 1/2 O2.
    return [dict(species=sp, molar_mass_kg_mol=m, nu_o2=.5, r_melt=0., r_gas=0.,
                 r_interface=AREA * 3600 / (.01 * m), p_o2_ref_Pa=4.,
                 p_o2_exponent=-.5, p_eq_ref_Pa=eq)
            for sp, m, eq in (("Fe", .055845, 16.), ("Mg", .024305, 8.))]


def test_joint_crown(monkeypatch):
    sim = _split_sim(monkeypatch, crown=True)
    sim._refresh_oxygen_reservoir_without_exchange(
        melt_intrinsic_fO2_log=math.log10(20 / 1e5), reference_T_K=1873.15,
    )
    exchange = sim._open_outflow_oxygen()
    # Cold, fully sticking crown. No reflected vapour, O2 escape 0.1 mol/(h Pa).
    records = [dict(r, sink_Pa=0.) for r in _vapours()]
    state = dict(status="ok", regime="crown_capture",
                 crown_geometry=dict(T_melt_K=1873.15, T_crown_K=300., A_crown_m2=AREA,
                                     alpha_crown=1., view_factor=.9),
                 conductance_mol_s_Pa=dict(Fe=1., Mg=1., O2=.1 / 3600))
    result = sim.overhead_model._solve_duct_nested_surface_balance(
        records=records, cover_Pa=1000., cover_oxygen_Pa=20., area_m2=AREA,
        reference_film_pressure_Pa=1000., oxygen_species="O2", oxygen_sink_Pa=0.,
        conductance_at_total_pressure=lambda p: state, iteration_count=[0], exchange=exchange,
    )
    coefficient = 4.62 * (1 - math.exp(-1 / 1.111))
    p = brentq(lambda x: .1 * (x - 20) + coefficient * math.log(x / 20)
               - .5 * .01 * (16 + 8) * math.sqrt(4 / x), 20, 21)
    assert exchange.uptake == pytest.approx(coefficient * math.log(p / 20), rel=1e-9)
    assert result["conductance_state"]["interface_oxygen_Pa"] == pytest.approx(p, rel=1e-9)
    for term in result["closed_form_terms"].values():
        assert term["oxygen_partial_Pa"] == pytest.approx(p, rel=1e-9)


# Staged h5, opening f=1e-4 Pa and C_m a=0.8103 mol. At 1.0331481e-4 Pa
# U=0.8103 ln(1.0331481)=0.02643 mol, leaving about 2.84e-6 mol for
# escape. Settlement converts 4U FeO to 2U Fe2O3.
def _opening(monkeypatch, **kwargs):
    sim = _split_sim(monkeypatch, **kwargs)
    sim._outflow_exchange = x = sim._open_outflow_oxygen()
    x.base, x.coefficient, x.high = -6., .1, 1.
    return sim, x


def _duct(sim, x, rates, conductance):
    records = [dict(species=sp, molar_mass_kg_mol=mass, nu_o2=nu,
                    p_o2_exponent=-nu, p_eq_ref_Pa=2*rate, p_o2_ref_Pa=1.,
                    r_melt=0., r_gas=0., r_interface=AREA*3600/mass, sink_Pa=0.)
               for sp, mass, nu, rate in rates]
    if len(records) == 1:
        # Same 1/sqrt(p) curve. The batch trial alone would give 2 mol/h.
        records[0].update(p_eq_ref_Pa=4., p_o2_ref_Pa=.25)

    def funded(flows):
        fe = flows['Fe'] * 3600
        # In the three-vapour case the pressure-independent resistance
        # contributes 30% at 1 Pa, giving .5/(.3+.7 sqrt(p)).
        flows['Fe'] = (min(2., fe) if len(records) == 1 else fe/(.7+.6*fe)) / 3600
        return flows

    escape = {r['species']: 1/3600 for r in records}
    escape['O2'] = conductance/3600
    return sim.overhead_model._solve_duct_nested_surface_balance(
        records=records, cover_Pa=100., area_m2=AREA, reference_film_pressure_Pa=100.,
        oxygen_species='O2', oxygen_sink_Pa=0., iteration_count=[0], exchange=x,
        conductance_at_total_pressure=lambda p: dict(status='ok', regime='duct',
            command_Pa=100., conductance_mol_s_Pa=escape),
        flow_transform=funded,
    )


def test_fixed_release_bound(monkeypatch):
    sim, x = _opening(monkeypatch)
    x.low, x.base, x.coefficient = -2., math.log10(1.7939e-5)+.524/math.log(10), 1.
    sim.overhead_model._equipment_kg_s = 2.2*O2_KG_PER_MOL/3600
    first = []
    source = sim.overhead_model._duct_source_at_pressure

    def observe(*args, **kwargs):
        state = source(*args, **kwargs)
        first.append(state['closed_form_terms']['Fe']['oxygen_partial_Pa'])
        return state

    monkeypatch.setattr(sim.overhead_model, '_duct_source_at_pressure', observe)
    _duct(sim, x, [('Fe', .055845, .5, 1.)], .5)
    assert first[0] == x.floor_Pa
    assert x.pressure == pytest.approx(1.)
    assert x.uptake == 0.


def test_remaining_iron(monkeypatch):
    sim, x = _opening(monkeypatch)
    x.high, x.coefficient = .25, 1.
    _duct(sim, x, [('Fe', .055845, .5, .50), ('SiO', .044, .5, .20),
                   ('Na', .023, .25, .20)], .15)
    def fe(p):
        return .5/(.3+.7*math.sqrt(p))

    p = brentq(lambda p: .15*p - .5*fe(p) - .1/math.sqrt(p) - .05/p**.25
               + (1-fe(p))/4, 1., 2.)
    assert x.pressure == pytest.approx(p)
    assert x.uptake == pytest.approx((1-fe(p))/4)


@pytest.mark.parametrize("active", [True, False])
def test_wall_reservation(monkeypatch, active):
    from simulator.condensation import _molar_flow_partials_pa

    sim, x = _opening(monkeypatch)
    x.stock, x.high, x.base = .20, .25, -12.
    x.coefficient = 1. if active else 0.
    _sweep(sim.overhead_model, 100., 36., exchange=x, carrier_inlet_o2_flow_mol_s=.20/3600)
    expected = .20 + .20 - .25 if active else .20
    model = sim.condensation_model
    model.retained_vapor_mol = {'O2': .20}
    assert model._wall_oxygen_budget_mol() == expected

    # One mole Fe with no carrier remainder at 100 Pa. Inspect the
    # advecting mixture before the stored wall pressure is stamped.
    model._species_partial_pressures_configured = True
    model.species_partial_pressures_mbar = {'Fe': 1.}
    model.overhead_pressure_mbar = 1.
    class MixtureCaptured(Exception):
        pass

    def capture(molar_flows, total_pressure_pa, *, background_molar_flow=0.):
        partials = _molar_flow_partials_pa(molar_flows, total_pressure_pa,
                                           background_molar_flow=background_molar_flow)
        raise MixtureCaptured(partials['O2'])

    monkeypatch.setattr('simulator.condensation._molar_flow_partials_pa', capture)
    with pytest.raises(MixtureCaptured) as captured:
        model._route(EvaporationFlux(species_kg_hr={'Fe': .055845}), sim.melt)
    pressure, = captured.value.args
    assert pressure == pytest.approx(100 * expected / (1 + expected))
    if not active:
        assert pressure == _molar_flow_partials_pa({'Fe': 1/3600, 'O2': .2/3600}, 100.)['O2']


def _settle(sim, amount, gas=.10):
    sim._outflow_exchange.uptake = amount
    sim.atom_ledger.load_external_mol('process.overhead_gas', {'O2': gas},
                                     source='test', material_origin='feedstock')
    sim._surface_backpressure_diagnostic = dict(balance_flux_kg_hr={'Fe': .01}, partial_pressures_Pa={})
    sim._settle_outflow_oxygen(0.)
    return sim._redox_source_notices_this_hr


def test_short_credit_errors(monkeypatch):
    sim, _ = _opening(monkeypatch)
    with pytest.raises(AccountingError):
        _settle(sim, .25)


def test_large_gas_stock_does_not_reject_its_own_rounding(monkeypatch):
    sim, x = _opening(monkeypatch)
    # 1e5 - 99999.8 = 0.2 mol, known to ulp(1e5) = 1.5e-11 mol only.
    x.wall_mol = 99999.8
    _settle(sim, .2, gas=1e5)
    taken = sim._redox_source_breakdown_diagnostic()['fe_redox_respeciation']
    assert taken['melt_o2_uptake_mol'] == pytest.approx(.2, abs=1.5e-11)


@pytest.mark.parametrize('stock,credit,count', [
    (1e5, 3e-5, 5), (1400., 2.2738481675332877e-9, 12),
])
def test_small_credits_to_a_gas_stock_do_not_abort(monkeypatch, stock, credit, count):
    sim, x = _opening(monkeypatch)
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas', {'O2': stock}, source='test', material_origin='feedstock')
    for _ in range(count - 1):
        sim.atom_ledger.load_external_mol(
            'process.overhead_gas', {'O2': credit}, source='test', material_origin='feedstock')
    # The solver sums the credits first; the ledger rounds after each one.
    x.wall_mol = stock + count * credit - .2
    _settle(sim, .2, gas=credit)


def test_allowance_follows_the_supply_not_what_the_walls_left(monkeypatch):
    sim, x = _opening(monkeypatch)
    # The hour opened with 1400 mol; 12 credits left it 1.364e-12 mol short
    # (case above). Vapour oxidation then took 1399 mol, the gap stayed.
    x.stock, x.wall_mol = 1400., .8
    _settle(sim, .2, gas=1. - 1.364e-12)


def test_missing_credit_at_the_mass_gate_raises(monkeypatch):
    sim, x = _opening(monkeypatch)
    # 5e-14 of 1e5 mol = 5e-9 mol is the smallest loss the mass gate sees.
    x.wall_mol = 99999.8 + 5e-9
    with pytest.raises(AccountingError, match='solved'):
        _settle(sim, .2, gas=1e5)


def _c0_hour(monkeypatch, rates, pump=1., pipe=1.):
    sim, exchange = _opening(monkeypatch)
    sim.melt.campaign = CampaignPhase.C0
    sim.campaign_mgr.campaigns["C0"] = {"max_hold_hr": 24.}
    monkeypatch.setattr(sim, "_update_temperature", lambda: None)
    monkeypatch.setattr(sim, "_get_equilibrium", lambda *, run_post_equilibrium_sulfsat=True: None)
    monkeypatch.setattr(sim, "_apply_native_fe_saturation_split", lambda **kw: None)
    monkeypatch.setattr(sim, "_open_outflow_oxygen", lambda: exchange)
    flux = EvaporationFlux(species_kg_hr=dict(rates), total_kg_hr=sum(rates.values()))
    monkeypatch.setattr(sim, "_calculate_surface_closed_evaporation", lambda equilibrium: flux)
    monkeypatch.setattr(sim, "_apply_c0_bakeout", lambda **kw: dict(provider_status="ok", pump_scale=pump))
    monkeypatch.setattr(sim, "_c0_pipe_capacity_kg_hr", lambda inlet: pipe)
    return sim, exchange


@pytest.mark.parametrize("rates,pump,pipe", [
    ({"Fe": 2e-6, "TiO": 6e-12}, 1., 1e-6 + 3e-12),
    ({"TiO": 6e-12}, .5, 1.),
    ({"Si": 9.99e-13}, 1., 1.),
])
def test_unbooked_vapour_supplies_no_oxygen(monkeypatch, rates, pump, pipe):
    sim, exchange = _c0_hour(monkeypatch, rates, pump, pipe)
    monkeypatch.setattr(sim, "_melt_redox_liquidus_gate_record", lambda *a, **kw: None)
    # TiO2 -> TiO + 1/2 O2. SiO2 -> Si + O2. The first loses
    # its oxygen leg on scaling, the second its smaller Si leg.
    ratio = .015999 / .063866
    sim.vapor_pressures["oxide_vapors"]["TiO"] = {
        "parent_oxide": "TiO2", "stoich_oxide_per_vapor": 1 + ratio,
        "stoich_O2_per_vapor": ratio,
    }
    sim.vapor_pressures["metals"]["Si"] = {"parent_oxide": "SiO2"}
    sim.atom_ledger.load_external_mol("process.cleaned_melt", {"TiO2": 1., "SiO2": 1.},
                                      source="test", material_origin="feedstock")
    q = sim._surface_backpressure_source_flux(EvaporationFlux(species_kg_hr=rates))
    oxygen = q.species_kg_hr["O2"] / O2_KG_PER_MOL
    # Zero drive for Si makes all fictitious oxygen available to walls.
    pressure = .1 if "Si" in rates else 10.
    exchange.accept(exchange.net(pressure, oxygen / 3600)[1])
    snapshot = sim.step()
    expected = 1e-6 / .055845 / 2 if "Fe" in rates else 0.
    assert sim.condensation_model._wall_oxygen_budget_mol() == 0.
    if expected:
        # Released and fully taken up: the walls see a known zero.
        assert sim._surface_backpressure_diagnostic["duct_wall_pO2_Pa"] == 0.
    assert exchange.uptake == pytest.approx(expected, abs=1e-20)
    released = sim._last_fe_redox_respeciation_diagnostic["released_o2_mol"]
    assert released == pytest.approx(expected, abs=1e-20)
    sp = "Si" if "Si" in rates else "TiO"
    assert sp in sim._last_evaporation_flux_diagnostic["coupled_stoichiometric_leg_floor"]
    assert sp not in snapshot.evap_flux.species_kg_hr
    assert sim.atom_ledger.assert_balanced()


@pytest.mark.parametrize("release", [False, True])
def test_c0_pump_scales_exchange(monkeypatch, release):
    from simulator.accounting import resolve_species_formula

    sim, exchange = _c0_hour(monkeypatch, {"Fe": .02}, pump=.5)
    # FeO -> Fe + 1/2 O2. Halving the Fe rate halves the O2 supply.
    mass = resolve_species_formula("Fe", sim.species_formula_registry).molar_mass_kg_per_mol()
    gas = .01 / mass / 2
    exchange.low = -1.
    pressure = .001 if release else 10.
    exchange.accept(exchange.net(pressure, 2 * gas / 3600)[1])
    assert exchange.uptake < 0 if release else exchange.uptake > gas
    sim.step()
    assert exchange.uptake == pytest.approx(0. if release else gas)
    assert sim.condensation_model._wall_oxygen_budget_mol() == pytest.approx(gas if release else 0.)
    kind = "melt_o2_release_outlet_limited" if release else "melt_o2_stock_limited"
    assert any(n["kind"] == kind and "upper bound" in n["message"]
               for n in sim._redox_source_notices_this_hr)
    assert sim.atom_ledger.assert_balanced()


@pytest.mark.parametrize("fixed", [False, True])
def test_sweep_funding(monkeypatch, fixed):
    sim, x = _opening(monkeypatch)
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.p_total_mbar, sim.melt.pO2_mbar = 1., 1/37
    if fixed:
        sim._surface_backpressure_vector_for_flux(EvaporationFlux(species_kg_hr={}))
    else:
        sim.overhead_model._equipment_kg_s = .000287
        sim.overhead_model._solve_carrier_nested_surface_balance(
            records=[], cover_Pa=100., area_m2=AREA, reference_film_pressure_Pa=100.,
            oxygen_species='O2', carrier_flow=.01, carrier_gas='N2', iteration_count=[0],
            carrier_inlet_o2_flow_mol_s=1/3600, exchange=x)
    u = brentq(lambda u: u-.1*math.log(1000*(1-u)/(37-u)), 0., .9)
    assert x.uptake == pytest.approx(u)
    assert x.pressure == pytest.approx(100*(1-u)/(37-u))


def test_strict_bracket(monkeypatch):
    sim, x = _opening(monkeypatch)
    solve = sim.overhead_model._solve_interface_oxygen
    assert solve(lambda p: p-1, 1-5e-13, [0], x)['partial_pressure_Pa'] == pytest.approx(1.)
    with pytest.raises(OverheadConfigurationError, match='no_finite_root'):
        solve(lambda p: -1., 1., [0], x)


def test_native_reset(monkeypatch):
    sim, x = _opening(monkeypatch)
    x.uptake, x.pressure = .20, 0.
    sim._reset_redox_source_diagnostics_for_hour()
    monkeypatch.setattr(sim.overhead_model, '_duct_conductances',
                        lambda *args: ({'O2': .10/3600}, 'declared'))
    p = sim._surface_backpressure_vector_for_flux(
        EvaporationFlux(species_kg_hr={'O2': .10*O2_KG_PER_MOL}))
    assert p.get('O2', 0.) == pytest.approx(1.)


def test_trial_is_local(monkeypatch):
    _, x = _opening(monkeypatch)
    x.net(1.45, .4/3600)
    assert x.pressure is None and x.uptake == 0.


def test_noop_notice(monkeypatch):
    sim, _ = _opening(monkeypatch)
    assert not _settle(sim, 1e-13)


def test_partial_melt(monkeypatch):
    sim = _split_sim(monkeypatch, temperature=1250., liquid=False)
    monkeypatch.setattr(sim, '_resolved_melt_redox_gate_authority', lambda *a, **kw: {})
    monkeypatch.setattr(sim, '_melt_redox_liquid_fraction_factor', lambda *a, **kw: .35)
    sim._outflow_exchange = sim._open_outflow_oxygen()
    assert sim._outflow_exchange
    notice, = _settle(sim, .01)
    assert notice['kind'] == 'partial_melt_redox_extension'
    assert notice['phi'] == .35


def test_liquid_iron_limits(monkeypatch):
    sim = _split_sim(monkeypatch, temperature=1250., liquid=False)
    monkeypatch.setattr(sim, '_resolved_melt_redox_gate_authority', lambda *a, **kw: {})
    monkeypatch.setattr(sim, '_melt_redox_liquid_fraction_factor', lambda *a, **kw: .35)
    monkeypatch.setattr(sim.atom_ledger, 'mol_by_account', lambda account=None: {'FeO': 1., 'Fe2O3': 1.})
    x = sim._open_outflow_oxygen()
    assert x.high == .35/4
    assert x.low == -.35/2


def test_signed_fixed_sweep(monkeypatch):
    sim, x = _opening(monkeypatch)
    # At the pressure floor the melt would take all available gas.
    x.stock, x.high, x.base, x.coefficient = 1.4, 2., -12., 1.
    sim.overhead_model._fixed_sweep(sim.melt, {'O2': 100/37, 'N2': 3600/37},
                                    .01, 'N2', {'CrO2': 4.4/3600}, 1.1/3600, x)
    assert x.uptake == pytest.approx(1.4 + 1 - 1.1)


def test_mars_wall_debits_after_melt_uptake(monkeypatch):
    # mars_basalt C2A_continuous, final hour of the 24 h SiO run.
    # The separate vapour credits sum one ulp below the surface total.
    # SiO, K2 and Na2 then each debit the remainder in ledger order.
    sim, exchange = _opening(monkeypatch)
    gas = .0825971814838982
    solved = .08258935181966409
    exchange.wall_mol = math.nextafter(gas, math.inf) - solved
    _settle(sim, solved, gas)
    applied = sim._last_fe_redox_respeciation_diagnostic["melt_o2_uptake_mol"]
    assert abs(applied - solved) <= 2 * math.ulp(solved)
    left = sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"]
    for debit in (7.794741877886489e-6, 1.2047698865752344e-11, 3.491030854154455e-8):
        left -= debit
    assert left >= 0.


def test_crown_booking_floor(monkeypatch):
    sim, _ = _opening(monkeypatch, temperature=1467.5, crown=True)
    # Lunar h73. A coproduct below the kg booking floor never reaches the ledger.
    solved, gas = .36554516006932947, .36554516006284865
    assert 0 < (solved - gas)*O2_KG_PER_MOL < 1e-12
    # Once the booking filter has run, a missing leg is an accounting error.
    with pytest.raises(AccountingError, match="Melt O2 solved"):
        _settle(sim, solved, gas)
