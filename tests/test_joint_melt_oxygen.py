"""Independent two-vapour sweep and crown balances."""
import math

import pytest
from scipy.optimize import root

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
    from scipy.optimize import brentq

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


def test_short_credit_moves_only_funded_iron(monkeypatch):
    from tests.test_surface_outlet import _split_hour

    applied, report, sim = _split_hour(monkeypatch, credit=.1)
    notice, = report["notices"]
    assert notice["kind"] == "melt_o2_stock_limited"
    assert notice["solved_uptake_mol"] == sim._outflow_exchange.uptake > applied
    assert notice["applied_uptake_mol"] == applied == pytest.approx(.1)
