"""Temporary Studio probe for the pre-move stoichiometric FeO fixed point."""

from __future__ import annotations

import json
from types import SimpleNamespace

from simulator.core import PyrolysisSimulator
from simulator.fe_redox import LiquidFeODomain


_COMPOSITIONS_WT_PCT = {
    "markova_1984_first_interval_residual_melt": {
        "SiO2": 44.02,
        "Al2O3": 4.56,
        "FeO": 8.04,
        "MgO": 36.44,
        "CaO": 6.95,
    },
    "basaltic_fe_melt": {
        "SiO2": 45.0,
        "Al2O3": 13.0,
        "CaO": 10.0,
        "MgO": 10.0,
        "FeO": 12.0,
        "TiO2": 3.0,
        "Na2O": 4.0,
        "K2O": 3.0,
    },
    "iron_rich_basalt": {
        "SiO2": 39.0,
        "Al2O3": 8.0,
        "CaO": 7.0,
        "MgO": 6.0,
        "FeO": 36.0,
        "TiO2": 2.5,
        "Na2O": 1.0,
        "K2O": 0.5,
    },
}
_TEMPERATURES_K = (1500.0, 1800.0, 2069.15, 2156.15)
_TOTAL_PRESSURES_BAR = (1.0e-6, 1.0e-3, 1.0)
_LIQUID_DOMAIN_CASES = ("liquid", "near_liquidus")


def test_print_pre_move_stoichiometric_feo_fixed_point_grid() -> None:
    """Print every exact current-method result for the requested grid."""

    simulator = PyrolysisSimulator.__new__(PyrolysisSimulator)
    simulator.melt = SimpleNamespace(
        ambient_pressure_mbar=0.0,
        body="moon",
        p_total_mbar=0.0,
    )

    for composition_name, composition_wt_pct in _COMPOSITIONS_WT_PCT.items():
        for temperature_K in _TEMPERATURES_K:
            temperature_C = temperature_K - 273.15
            for total_pressure_bar in _TOTAL_PRESSURES_BAR:
                simulator.melt.p_total_mbar = total_pressure_bar * 1000.0
                for domain_case in _LIQUID_DOMAIN_CASES:
                    below_liquidus = domain_case == "near_liquidus"
                    liquidus_T_C = temperature_C + (
                        0.5 if below_liquidus else -0.5
                    )
                    domain = LiquidFeODomain(
                        below_liquidus=below_liquidus,
                        temperature_K=temperature_K,
                        liquidus_T_C=liquidus_T_C,
                        solidus_T_C=liquidus_T_C - 100.0,
                        source=f"fixed_point_probe:{domain_case}",
                    )
                    simulator.liquid_feo_domain_at = (
                        lambda _temperature_K, selected_domain=domain: selected_domain
                    )
                    activity = PyrolysisSimulator._consistent_stoich_feo_activity(
                        simulator,
                        temperature_K,
                        comp_wt=composition_wt_pct,
                    )
                    activity_json = "null" if activity is None else repr(float(activity))
                    print(
                        "{" + ",".join(
                            (
                                '"composition":' + json.dumps(composition_name),
                                '"temperature_K":' + repr(float(temperature_K)),
                                '"total_pressure_bar":'
                                + repr(float(total_pressure_bar)),
                                '"liquid_domain_case":' + json.dumps(domain_case),
                                '"below_liquidus":'
                                + ("true" if below_liquidus else "false"),
                                '"liquidus_T_C":' + repr(float(liquidus_T_C)),
                                '"a_feo_stoich":' + activity_json,
                            )
                        )
                        + "}"
                    )
