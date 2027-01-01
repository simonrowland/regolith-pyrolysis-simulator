from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from simulator.backends import BackendSelectionPolicy
from simulator.condensation import (
    _required_record_alpha_s,
    _series_resistance_deposition_flux_mol_m2_s,
    _wall_alpha_record,
)
from simulator.session import SimSession, SimSessionConfig
from simulator.state import (
    Atmosphere,
    EvaporationFlux,
    MOLAR_MASS,
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
)


MULTI_TICK_COUNT = 4
# docs-private/research/2026-11-29-b1338/flux-drop-justification.md (duct)
# and 2026-12-20-b1405/ruling.md (rule 4). Integrating p dp replaces inlet
# pressure by (Pin+Pout)/2 in duct conductance. Near vacuum this halves C
# at fixed Pin, raising the pressure needed for the forced SiO throughput.
# Upstream capture depletes the downstream supply. The measured mass ratio
# includes that flux-density loss as well as the 4.5/4.0 area gain.
# Adding molecular flow to the outlet lowers the line pressure, so less is
# captured upstream: 0.84104 -> 0.84509, and 0.84559 with same-hour O2.
ZERO_COVER_MASS_RATIO_REGEN = 0.8455938792081167
C0_ENDPOINT_SETPOINTS = {
    "temp_range_C": [20, 950],
    "dT_dt_C_per_hr": 200,
    "max_hold_hr": 25,
    "carrier_gas": "Ar",
    "p_total_mbar_default": 1.0,
    "pO2_mbar_default": 0.0,
    "alkali_retention_budget_fraction": 1.0e-3,
}
_ROOT = Path(__file__).resolve().parents[1]


def _silica_feedstocks() -> dict:
    return {
        "silica": {
            "label": "Silica",
            "composition_wt_pct": {"SiO2": 100.0},
        },
    }


def _silica_vapor_pressures() -> dict:
    # The forced SiO EvaporationFlux path under test is independent of melt
    # evaporation channels. Keep the production catalog because the direct
    # condensation route consumes its wall-pressure coverage; no warm-up
    # advance is needed to exercise wall attribution.
    return yaml.safe_load((_ROOT / "data" / "vapor_pressures.yaml").read_text())


def _setpoints() -> dict:
    return {
        "campaigns": {"C0": copy.deepcopy(C0_ENDPOINT_SETPOINTS)},
        "chemistry_kernel": {"allow_unmeasured_alpha_fallback": True},
    }


def _start_session(
    feedstocks: dict | None = None,
    setpoints: dict | None = None,
    vapor_pressures: dict | None = None,
) -> SimSession:
    return SimSession().start(
        SimSessionConfig(
            feedstock_id="silica",
            feedstocks=feedstocks or _silica_feedstocks(),
            setpoints=setpoints or _setpoints(),
            vapor_pressures=vapor_pressures or _silica_vapor_pressures(),
            campaign="C0",
            backend_name="internal-analytical",
            backend_policy=BackendSelectionPolicy.RUNNER_STRICT,
        )
    )


def _wall_attribution(session: SimSession) -> dict[str, dict[str, float]]:
    sim = session.simulator
    kg_by_account = sim.atom_ledger.kg_by_account
    return {
        account: dict(kg_by_account(account))
        for account in PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS
        if kg_by_account(account)
    }


def _route_cold_wall_sio_tick(session: SimSession) -> dict[str, dict[str, float]]:
    sim = session.simulator
    model = sim.condensation_model
    model.configure_operating_conditions(
        wall_temperature_C=900.0,
        pipe_segment_temperatures_C={
            segment.name: 900.0 for segment in model.pipe_segments
        },
    )
    # Force a cold-wall operating point only for the routed tick. Restore the
    # pre-route melt temperature so a subsequent session.advance() does not
    # inherit 1700 C and evaporate pure-SiO2 under the schema-v2 catalogue
    # (that path trips cleaned_melt projection staleness on multi-tick runs).
    prior_melt_C = float(sim.melt.temperature_C)
    sim.melt.temperature_C = 1700.0
    try:
        sim._route_to_condensation(
            EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0)
        )
        return _wall_attribution(session)
    finally:
        sim.melt.temperature_C = prior_melt_C


def _multi_tick_trace(
    feedstocks: dict,
    setpoints: dict,
    vapor_pressures: dict,
) -> list[dict]:
    session = _start_session(feedstocks, setpoints, vapor_pressures)
    trace = []
    for tick in range(MULTI_TICK_COUNT):
        _route_cold_wall_sio_tick(session)
        snapshot = session.snapshot()
        trace.append(
            {
                "tick": tick,
                "wall_accounts": _wall_attribution(session),
                "mass_balance_error_pct": snapshot.mass_balance_error_pct,
            }
        )
    return trace


def _has_runtime_wall_keys(mapping: dict) -> bool:
    if isinstance(mapping, dict):
        for key, value in mapping.items():
            if str(key).startswith("_wall_deposit"):
                return True
            if _has_runtime_wall_keys(value):
                return True
    return False


@pytest.mark.parametrize(
    ("p_total_mbar", "expect_zero_cover_depletion"),
    [(1.0, False), (0.0, True)],
    ids=["owner-cover", "zero-cover"],
)
def test_cold_wall_segment_attribution_matches_configured_geometry_values(
    p_total_mbar, expect_zero_cover_depletion, monkeypatch
):
    setpoints = _setpoints()
    setpoints["campaigns"]["C0"]["p_total_mbar_default"] = p_total_mbar
    session = _start_session(setpoints=setpoints)
    if expect_zero_cover_depletion:
        # Premise: the carrier inlet requires a positive cover partial; a
        # zero total-pressure command supplies none. Algebra: p_Ar=0 cannot
        # pair with positive n_Ar, while the 1 Pa floor at overhead.py:1901
        # is a transport pressure bound, not an inlet-gas source. Units are
        # Pa and mol/s. Limit: this forced zero-cover wall route has no sweep.
        session.simulator.melt.atmosphere = Atmosphere.HARD_VACUUM
    model = session.simulator.condensation_model
    route_owner = model.route
    route_results = []

    def _record_route_owner(*args, **kwargs):
        result = route_owner(*args, **kwargs)
        route_results.append(result)
        return result

    monkeypatch.setattr(model, "route", _record_route_owner)
    attribution = _route_cold_wall_sio_tick(session)

    assert len(route_results) == 1
    route_result = route_results[0]
    sio_wall_kg = float(route_result.wall_deposit_by_species["SiO"])
    sio_fractions_by_account = (
        route_result.wall_deposit_account_fractions_by_species["SiO"]
    )
    expected_sio_kg = {
        account: sio_wall_kg * float(fraction)
        for account, fraction in sio_fractions_by_account.items()
    }
    expected_accounts = set(expected_sio_kg)

    assert set(attribution) == expected_accounts
    for account, sio_kg in expected_sio_kg.items():
        species_kg = attribution[account]
        assert species_kg == {
            "Si": pytest.approx(
                sio_kg * 0.5 * MOLAR_MASS["Si"] / MOLAR_MASS["SiO"]
            ),
            "SiO2": pytest.approx(
                sio_kg * 0.5 * MOLAR_MASS["SiO2"] / MOLAR_MASS["SiO"]
            ),
        }
    assert sum(
        sum(species_kg.values()) for species_kg in attribution.values()
    ) == pytest.approx(sio_wall_kg)
    if expect_zero_cover_depletion:
        downstream = sum(attribution[
            "process.wall_deposit_segment_stage_1_to_stage_2"
        ].values())
        upstream = sum(attribution[
            "process.wall_deposit_segment_stage_0_to_stage_1"
        ].values())
        segment_area_by_account = {
            segment.wall_deposit_account: segment.surface_area_m2
            for segment in session.simulator.condensation_model.pipe_segments
        }
        # At 1700 C, 1 kg/h SiO / (0.044084 kg/mol * 3600 s/h) gives
        # q = 6.30e-3 mol/s. For the 0.12 m bore and 1 m length the
        # viscous limit is q = pi*d^4*(Pin^2-Pout^2)/(256*mu*L*R*T).
        # Studio 1, a42d1096b4 -> e9ea82df76: zero sinks, inlet pressure
        # 42.455095 -> 60.040571 Pa (near sqrt(2) times higher), Kn
        # 0.00959335 -> 0.00678352. Both solves are viscous. The integrated
        # duct law moved the ratio from 0.8624642250049318 to 0.8410417029319671.
        # Algebra: this route's viscous/transitional profile uses
        # p(xi)^2=p_in^2+(p_sink^2-p_in^2)*xi; only Kn>=10 uses a linear p
        # profile. It then applies p_local=p(xi)*(q_arriving/q_inlet) at
        # simulator/condensation.py:9737-9745, 9786-9792. Sequential upstream
        # capture lowers downstream arriving flow and local pressure, so the
        # flux-density drop can outweigh the downstream 4.5/4.0 area ratio.
        # Algebra: m_i=J_i*A_i*M*dt; hence m_down/m_up=(J_down/J_up)*(4.5/4.0),
        # below one when J_down/J_up < 4.0/4.5. Units: J is mol/(m2 s),
        # A is m2, M is kg/mol, and dt is s, yielding kg and a dimensionless
        # ratio. Limit: the approximate regime derivation applies to this
        # forced flux and Ar line.
        throat_m2 = session.simulator.overhead_model.initial_throat_area_m2
        assert segment_area_by_account[
            "process.wall_deposit_segment_stage_0_to_stage_1"
        ] == pytest.approx(throat_m2 * 4.0)
        assert segment_area_by_account[
            "process.wall_deposit_segment_stage_1_to_stage_2"
        ] == pytest.approx(throat_m2 * 4.5)
        assert 0.0 < downstream < upstream
        assert downstream / upstream == pytest.approx(
            ZERO_COVER_MASS_RATIO_REGEN, rel=1.0e-9
        )

    stage_capture_kg = sum(session.simulator.atom_ledger.kg_by_account(
        "process.condensation_train"
    ).values())
    assert stage_capture_kg > 0.0
    assert session.simulator.atom_ledger.kg_by_account(
        "process.wall_deposit"
    ) == {}
    overhead_kg = session.simulator.atom_ledger.kg_by_account("process.overhead_gas").get("SiO", 0.0)
    assert stage_capture_kg + sio_wall_kg + overhead_kg == pytest.approx(1.0)


def test_repeated_in_process_runs_keep_wall_attribution_deterministic():
    feedstocks = _silica_feedstocks()
    setpoints = _setpoints()
    vapor_pressures = _silica_vapor_pressures()

    first_run = _multi_tick_trace(feedstocks, setpoints, vapor_pressures)
    second_run = _multi_tick_trace(feedstocks, setpoints, vapor_pressures)

    assert first_run == second_run
    assert not _has_runtime_wall_keys(vapor_pressures)
    assert not _has_runtime_wall_keys(setpoints)
    assert not _has_runtime_wall_keys(feedstocks)


def test_parallel_simsessions_isolate_shared_wall_route_inputs():
    feedstocks = _silica_feedstocks()
    setpoints = _setpoints()
    vapor_pressures = _silica_vapor_pressures()
    source_snapshots = {
        "feedstocks": copy.deepcopy(feedstocks),
        "setpoints": copy.deepcopy(setpoints),
        "vapor_pressures": copy.deepcopy(vapor_pressures),
    }

    left = _start_session(feedstocks, setpoints, vapor_pressures)
    right = _start_session(feedstocks, setpoints, vapor_pressures)

    left_attribution = _route_cold_wall_sio_tick(left)
    assert _wall_attribution(right) == {}
    right_attribution = _route_cold_wall_sio_tick(right)

    assert left_attribution == right_attribution
    assert feedstocks == source_snapshots["feedstocks"]
    assert setpoints == source_snapshots["setpoints"]
    assert vapor_pressures == source_snapshots["vapor_pressures"]
