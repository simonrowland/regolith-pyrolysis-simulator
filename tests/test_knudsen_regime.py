import math
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from simulator import condensation as condensation_module
from simulator import transport_regime as transport_regime_module
from simulator.condensation import (
    CondensationModel,
    KnudsenRegime,
    KnudsenRegimeRefusal,
)
from simulator.core import PyrolysisSimulator
from simulator.physical_constants import PA_PER_MBAR
from simulator.state import CondensationTrain, EvaporationFlux, MeltState
from simulator.state import Atmosphere, CampaignPhase
from simulator.runner import PyrolysisRun


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def test_knudsen_number_matches_kinetic_theory_known_case():
    pressure_pa = 1000.0
    temperature_K = 1773.15
    pipe_diameter_m = 0.12
    collision_cross_section_m2 = (
        math.pi * condensation_module.N2_COLLISION_DIAMETER_M ** 2
    )

    expected_mean_free_path_m = (
        condensation_module.BOLTZMANN_CONSTANT_J_K
        * temperature_K
        / (math.sqrt(2.0) * collision_cross_section_m2 * pressure_pa)
    )
    expected_knudsen = expected_mean_free_path_m / pipe_diameter_m

    assert condensation_module._mean_free_path_m(
        pressure_pa, temperature_K
    ) == pytest.approx(expected_mean_free_path_m)
    assert condensation_module._knudsen_number(
        pressure_pa, temperature_K, pipe_diameter_m
    ) == pytest.approx(expected_knudsen)


def test_pc_extract_na_profile_knudsen_order_matches_hand_literal():
    pressure_pa = 1000.0
    temperature_K = 1873.15
    pipe_diameter_m = 0.12

    # BUG-013: N2 collision diameter grounded to BSL Table E.1 sigma
    # (3.7e-10 -> 3.798e-10 m); MFP/Kn scale by (3.7/3.798)**2 = 0.94906.
    expected_mean_free_path_m = 4.035348507948186e-5
    expected_knudsen = 3.3627904232901555e-4

    assert condensation_module._mean_free_path_m(
        pressure_pa, temperature_K
    ) == pytest.approx(expected_mean_free_path_m)
    assert condensation_module._knudsen_number(
        pressure_pa, temperature_K, pipe_diameter_m
    ) == pytest.approx(expected_knudsen)
    assert 2.0e-4 < expected_knudsen < 8.0e-4


def test_pressure_band_min_knudsen_order_matches_hand_literal():
    pressure_pa = 500.0
    temperature_K = 1873.15
    pipe_diameter_m = 0.12

    # BUG-013: N2 collision diameter grounded to BSL Table E.1 sigma
    # (3.7e-10 -> 3.798e-10 m); MFP/Kn scale by (3.7/3.798)**2 = 0.94906.
    expected_mean_free_path_m = 8.070697015896373e-5
    expected_knudsen = 6.725580846580311e-4

    assert condensation_module._mean_free_path_m(
        pressure_pa, temperature_K
    ) == pytest.approx(expected_mean_free_path_m)
    assert condensation_module._knudsen_number(
        pressure_pa, temperature_K, pipe_diameter_m
    ) == pytest.approx(expected_knudsen)
    assert 6.0e-4 < expected_knudsen < 8.0e-4


def test_condensation_mean_free_path_output_grid_matches_transport_owner_bit_for_bit():
    pressures_pa = (1.0, 1000.0)
    temperatures_K = (300.0, 1773.15)
    expected_hex = {
        "He": (
            ("0x1.d56d7bbeb626ap-7", "0x1.5ad1abf3cbcaap-4"),
            ("0x1.e0b1a5a078fc9p-17", "0x1.6324871e82dbcp-14"),
        ),
        "N2": (
            ("0x1.a78e0bc6766f7p-8", "0x1.38ed792e00af8p-5"),
            ("0x1.b1b85dfa5469ep-18", "0x1.407019c8b4ed1p-15"),
        ),
        "Ar": (
            ("0x1.e6fe23fb3f8eep-8", "0x1.67cbdbb41af94p-5"),
            ("0x1.f2ae395332bf6p-18", "0x1.706e72626971fp-15"),
        ),
        "Kr": (
            ("0x1.c9588ffedb357p-8", "0x1.51e4954404ddcp-5"),
            ("0x1.d4527ef8af515p-18", "0x1.5a0098d91b82dp-15"),
        ),
        "CO2": (
            ("0x1.895ffe541cfa2p-8", "0x1.22a15e8255fc1p-5"),
            ("0x1.92d0e3aa19939p-18", "0x1.299b008576c4bp-15"),
        ),
        "O2": (
            ("0x1.fc4a582e18f44p-8", "0x1.778803bd93d00p-5"),
            ("0x1.043ea3eea4541p-17", "0x1.808b476a10312p-15"),
        ),
    }

    assert set(expected_hex) == set(condensation_module.CARRIER_GAS_PROPERTIES)
    for carrier_gas, properties in condensation_module.CARRIER_GAS_PROPERTIES.items():
        for pressure_index, pressure_pa in enumerate(pressures_pa):
            for temperature_index, temperature_K in enumerate(temperatures_K):
                expected = expected_hex[carrier_gas][pressure_index][temperature_index]
                actual = condensation_module._mean_free_path_m(
                    pressure_pa,
                    temperature_K,
                    carrier_gas=carrier_gas,
                )
                owner = transport_regime_module.single_species_mean_free_path_m(
                    pressure_pa,
                    temperature_K,
                    properties.collision_diameter_m,
                )

                assert actual.hex() == expected
                assert owner.hex() == expected


def test_condensation_mean_free_path_edge_guards_keep_their_existing_results():
    assert condensation_module._mean_free_path_m(-1.0, 300.0) == math.inf
    assert condensation_module._mean_free_path_m(0.0, 300.0) == math.inf
    assert condensation_module._mean_free_path_m(1.0, -1.0) == 0.0
    assert condensation_module._mean_free_path_m(1.0, 0.0) == 0.0
    assert condensation_module._mean_free_path_m(
        1.0,
        300.0,
        molecular_diameter_m=0.0,
    ) == 0.0


def test_condensation_pressure_floor_output_grid_is_bit_pinned():
    expected_hex = {
        "He": "0x1.1a3df6ef66d89p+6",
        "N2": "0x1.fd52833b8a730p+4",
        "Ar": "0x1.24cd9120e748dp+5",
        "Kr": "0x1.12fa5ace5aa08p+5",
        "CO2": "0x1.d907fa7d77f30p+4",
        "O2": "0x1.319bb0609c9f9p+5",
    }

    assert set(expected_hex) == set(condensation_module.CARRIER_GAS_PROPERTIES)
    for carrier_gas in condensation_module.CARRIER_GAS_PROPERTIES:
        result = condensation_module.minimum_pressure_mbar_for_knudsen(
            gas_temperature_C=1500.0,
            pipe_diameter_m=0.12,
            carrier_gas=carrier_gas,
            knudsen_ceiling=0.01,
        )
        assert result["minimum_pressure_pa"].hex() == expected_hex[carrier_gas]


@pytest.mark.parametrize("campaign_name", ["C4", "C6"])
def test_continuum_pressure_bounds_are_derived_from_operating_point(campaign_name):
    setpoints = yaml.safe_load((DATA_DIR / "setpoints.yaml").read_text())
    campaign = setpoints["campaigns"][campaign_name]
    continuum = campaign["continuum_pressure_bounds"]
    lower_mbar, upper_mbar = continuum["pN2_mbar"]
    temperature_K = float(continuum["gas_temperature_C"]) + 273.15
    pipe_diameter_m = float(continuum["pipe_diameter_m"])
    knudsen_max = float(continuum["knudsen_max"])

    expected_lower_mbar = (
        condensation_module.BOLTZMANN_CONSTANT_J_K
        * temperature_K
        / (
            math.sqrt(2.0)
            * math.pi
            * condensation_module.N2_COLLISION_DIAMETER_M ** 2
            * knudsen_max
            * pipe_diameter_m
        )
        / 100.0
    )

    assert continuum["carrier_gas"] == "N2"
    assert "p_total_mbar" not in continuum
    assert continuum["derived_pN2_floor_mbar"] == pytest.approx(
        expected_lower_mbar,
        rel=2.0e-6,
    )
    assert [lower_mbar, upper_mbar] == pytest.approx([5.0, 15.0])
    assert lower_mbar >= expected_lower_mbar
    pO2_min_mbar, pO2_max_mbar = campaign["pO2_mbar"]
    derived_total_bounds = [
        pO2_min_mbar + lower_mbar,
        pO2_max_mbar + upper_mbar,
    ]
    assert derived_total_bounds[0] - pO2_min_mbar == pytest.approx(lower_mbar)
    assert derived_total_bounds[1] - pO2_max_mbar == pytest.approx(upper_mbar)
    assert condensation_module._knudsen_number(
        lower_mbar * 100.0,
        temperature_K,
        pipe_diameter_m,
    ) <= knudsen_max


@pytest.mark.parametrize(
    ("knudsen_number", "expected"),
    [
        (0.0, KnudsenRegime.VISCOUS),
        (0.009999, KnudsenRegime.VISCOUS),
        (0.01, KnudsenRegime.TRANSITIONAL),
        (9.999999, KnudsenRegime.TRANSITIONAL),
        (10.0, KnudsenRegime.FREE_MOLECULAR),
        (math.inf, KnudsenRegime.FREE_MOLECULAR),
    ],
)
def test_knudsen_regime_classification_boundaries(knudsen_number, expected):
    assert condensation_module.classify_knudsen_regime(knudsen_number) is expected


def test_condensation_knudsen_classifier_is_shared_transport_contract():
    assert (
        condensation_module.classify_knudsen_regime
        is transport_regime_module.classify_knudsen_regime
    )
    assert condensation_module.KnudsenRegime is transport_regime_module.KnudsenRegime


@pytest.mark.parametrize(
    ("knudsen_number", "expected"),
    [
        pytest.param(math.nan, None, id="nan"),
        pytest.param(-1.0, None, id="negative"),
        pytest.param(-math.inf, None, id="negative-infinity"),
        pytest.param(0.0, KnudsenRegime.VISCOUS, id="zero"),
        pytest.param(
            math.inf,
            KnudsenRegime.FREE_MOLECULAR,
            id="positive-infinity",
        ),
    ],
)
def test_condensation_knudsen_classifier_domain_contract(
    knudsen_number,
    expected,
):
    if expected is not None:
        assert condensation_module.classify_knudsen_regime(knudsen_number) is expected
        return

    with pytest.raises(transport_regime_module.TransportRegimeRefusal) as exc_info:
        condensation_module.classify_knudsen_regime(knudsen_number)

    assert exc_info.value.category == "invalid_knudsen_number"
    assert exc_info.value.reason == "invalid_knudsen_number"


def test_true_vacuum_mean_free_path_is_infinite_and_routes_continuously():
    assert math.isinf(condensation_module._mean_free_path_m(0.0, 1773.15))
    assert math.isinf(
        condensation_module._knudsen_number(0.0, 1773.15, 0.12)
    )

    diagnostic = condensation_module.knudsen_regime_diagnostic(
        overhead_pressure_mbar=0.0,
        gas_temperature_C=1500.0,
        pipe_diameter_m=0.12,
    )
    assert diagnostic["status"] == "warning"
    assert diagnostic["regime"] == KnudsenRegime.FREE_MOLECULAR.value
    assert diagnostic["knudsen_number"] is None

    model = CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        overhead_pressure_mbar=0.0,
        species_partial_pressures_mbar={"SiO": 0.0},
        pipe_diameter_m=0.12,
        gas_temperature_C=1500.0,
    )
    assert model.knudsen_regime is KnudsenRegime.FREE_MOLECULAR

    melt = MeltState()
    melt.temperature_C = 1500.0
    flux = EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0)

    result = model.route(flux, melt)
    assert result.knudsen_regime_diagnostic["status"] == "warning"
    assert result.knudsen_regime_diagnostic["regime"] == (
        KnudsenRegime.FREE_MOLECULAR.value
    )
    result.knudsen_regime_diagnostic["segments"][0]["regime"] = "tampered"
    assert model.last_knudsen_regime_diagnostic["segments"][0][
        "regime"
    ] != "tampered"
    assert model.operating_history[-1]["knudsen_regime_diagnostic"][
        "segments"
    ][0]["regime"] != "tampered"


def test_typed_refusal_diagnostics_deep_copy_caller_payloads() -> None:
    from simulator.evaporation import EvaporationFluxRefusal

    source = {"reason": "test", "nested": {"status": "original"}}
    evaporation = EvaporationFluxRefusal("test", source)
    knudsen = KnudsenRegimeRefusal(source)

    source["nested"]["status"] = "tampered"

    assert evaporation.diagnostic["nested"]["status"] == "original"
    assert knudsen.diagnostic["nested"]["status"] == "original"


def test_c2a_knudsen_pressure_floor_recovers_stranded_setpoint():
    model = CondensationModel(CondensationTrain.create_default())

    adjustment = model.adjust_c2a_pressure_setpoint(
        requested_p_total_mbar=1.0e-6,
        pO2_mbar=0.0,
        gas_temperature_C=1600.0,
        pipe_diameter_m=0.12,
        pN2_min_mbar=5.0,
        pN2_max_mbar=15.0,
        carrier_gas="N2",
    )

    assert adjustment["status"] == "applied"
    assert adjustment["requested_p_total_mbar"] == pytest.approx(1.0e-6)
    assert adjustment["minimum_pressure_mbar"] < 5.0
    assert adjustment["applied_pN2_mbar"] == pytest.approx(5.0)
    assert adjustment["applied_p_total_mbar"] == pytest.approx(5.0)
    assert adjustment["formula"] == (
        "k_B*T/(sqrt(2)*pi*d^2*L*Kn_ceiling)"
    )
    applied_kn = condensation_module._knudsen_number(
        adjustment["applied_p_total_mbar"] * 100.0,
        1600.0 + 273.15,
        adjustment["controlling_characteristic_length_m"],
    )
    assert applied_kn < condensation_module.FREE_MOLECULAR_KNUDSEN_MIN


def test_c2a_staged_knudsen_floor_updates_stage_and_sso_evidence():
    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.melt = MeltState(campaign=CampaignPhase.C2A_STAGED)
    sim.melt.p_total_mbar = 1.0e-6
    sim.melt.pO2_mbar = 0.0
    sim.melt.temperature_C = 1600.0
    sim.melt.background_gas_species = "N2"
    sim.melt.background_gas_mole_fraction = 1.0
    sim._condensation_model = CondensationModel(
        CondensationTrain.create_default()
    )
    # The property passes the live train into collection routing.
    # Routing is not under test; the train only has to exist.
    sim.train = sim._condensation_model.train
    sim.overhead = SimpleNamespace(
        composition={"N2": 1.0e-6},
        pressure_mbar=1.0e-6,
        pipe_diameter_m=0.12,
    )
    sim._overhead_model = sim.overhead
    # condensation_model refreshes the collection route and retained
    # vapor before returning. This double only carries the staged gas
    # control dict the floor writes; routing is not under test.
    sim.campaign_mgr = SimpleNamespace(
        apply_collection_route=lambda _melt, _train: None,
        last_c2a_staged_gas_control={
            "stage_name": "sio_window",
            "gas_cover_mode": "pn2_sweep",
            "atmosphere": "PN2_SWEEP",
            "pO2_mbar": 0.0,
            "pN2_mbar": 1.0e-6,
            "p_total_mbar": 1.0e-6,
            "requested_p_total_mbar": 1.0e-6,
            "pn2_band_action": "honored_outside_band",
            "pn2_band_notice": {
                "type": "c2a_staged_pn2_outside_engineering_band",
                "reason": "requested_pN2_outside_engineering_band",
                "authority_level": "extrapolated",
                "requested_p_total_mbar": 1.0e-6,
                "requested_pN2_mbar": 1.0e-6,
                "certified_band": {"pN2_mbar": [5.0, 15.0]},
            },
        }
    )
    sim.atom_ledger = SimpleNamespace(
        physical_mol_by_account=lambda _account: {},
        last_physical_mol_projection={},
    )

    PyrolysisSimulator._apply_c2a_knudsen_pressure_adjustment(sim)

    raw = sim.campaign_mgr.last_c2a_staged_gas_control
    assert raw["pn2_band_action"] == "adjusted_by_knudsen_pressure_floor"
    assert sim.melt.p_total_mbar == pytest.approx(5.0)
    assert raw["pN2_mbar"] == pytest.approx(5.0)
    assert raw["p_total_mbar"] == pytest.approx(5.0)
    assert raw["knudsen_pressure_adjustment"]["reason"] == (
        "c2a_knudsen_pressure_floor"
    )

    from simulator.optimize.sso2_evidence import _stage_gas_payload_from_raw

    evidence = _stage_gas_payload_from_raw(raw, snapshot=SimpleNamespace(hour=1))
    assert evidence["pn2_band_action"] == (
        "adjusted_by_knudsen_pressure_floor"
    )
    assert evidence["pN2_mbar"] == pytest.approx(5.0)
    assert evidence["p_total_mbar"] == pytest.approx(5.0)
    assert evidence["requested_p_total_mbar"] == pytest.approx(1.0e-6)
    assert evidence["pn2_band_notice"] == raw["pn2_band_notice"]


def test_c2a_knudsen_pressure_floor_uses_continuous_transport_for_empty_band():
    model = CondensationModel(CondensationTrain.create_default())

    adjustment = model.adjust_c2a_pressure_setpoint(
        requested_p_total_mbar=1.0e-6,
        pO2_mbar=0.0,
        gas_temperature_C=1600.0,
        pipe_diameter_m=1.0e-8,
        pN2_min_mbar=5.0,
        pN2_max_mbar=15.0,
        carrier_gas="N2",
    )

    assert adjustment["status"] == "warning"
    assert adjustment["reason"] == (
        "c2a_knudsen_pressure_window_continuous_transport"
    )
    assert adjustment["required_pN2_mbar"] > 15.0
    assert "applied_pN2_mbar" not in adjustment
    assert "applied_p_total_mbar" not in adjustment
    assert adjustment["band_max_pN2_mbar"] == pytest.approx(15.0)


def test_unknown_carrier_knudsen_diagnostic_fails_loud():
    with pytest.raises(ValueError, match="Unsupported condensation carrier_gas"):
        condensation_module.knudsen_regime_diagnostic(
            overhead_pressure_mbar=10.0,
            gas_temperature_C=1500.0,
            pipe_diameter_m=0.12,
            carrier_gas="badHe",
        )


def test_blank_carrier_knudsen_diagnostic_fails_loud():
    with pytest.raises(ValueError, match="carrier_gas must be non-empty"):
        condensation_module.knudsen_regime_diagnostic(
            overhead_pressure_mbar=10.0,
            gas_temperature_C=1500.0,
            pipe_diameter_m=0.12,
            carrier_gas="",
        )


def test_blank_explicit_carrier_gas_fails_loud():
    model = CondensationModel(CondensationTrain.create_default())

    with pytest.raises(ValueError, match="carrier_gas must be non-empty"):
        model.configure_operating_conditions(carrier_gas="")


@pytest.mark.parametrize(
    ("carrier_gas", "expected"),
    [
        (None, "N2"),
        ("N2", "N2"),
        ("pN2", "N2"),
        ("N2 sweep", "N2"),
        ("pHe", "He"),
        ("pAr", "Ar"),
        ("pO2", "O2"),
        ("pCO2", "CO2"),
        ("CO2_BACKPRESSURE", "CO2"),
        ("96% CO2", "CO2"),
    ],
)
def test_supported_carrier_gas_aliases_resolve_without_fallback(carrier_gas, expected):
    diagnostic = condensation_module.knudsen_regime_diagnostic(
        overhead_pressure_mbar=10.0,
        gas_temperature_C=1500.0,
        pipe_diameter_m=0.12,
        carrier_gas=carrier_gas,
    )

    assert diagnostic["status"] == "ok"
    assert diagnostic["warnings"] == []
    assert diagnostic["carrier_collision_diameter_m"] == pytest.approx(
        condensation_module._carrier_collision_diameter_m(expected)
    )
    assert PyrolysisSimulator._normalize_condensation_carrier_gas(
        carrier_gas, allow_unset=False
    ) == expected


@pytest.mark.parametrize("carrier_gas", ["badHe", "badCO2"])
def test_invalid_campaign_carrier_gas_fails_before_defaulting_to_n2(carrier_gas):
    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.melt = MeltState(campaign=CampaignPhase.C2A)
    sim.setpoints = {
        "campaigns": {
            "C2A_continuous": {
                "carrier_gas": carrier_gas,
            },
        },
    }

    with pytest.raises(ValueError, match="Unsupported condensation carrier_gas"):
        sim._resolve_condensation_carrier_gas()


def test_controlled_o2_atmosphere_uses_o2_transport_properties():
    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.melt = MeltState(
        campaign=CampaignPhase.C2B,
        atmosphere=Atmosphere.CONTROLLED_O2,
    )
    sim.setpoints = {"campaigns": {"C2B": {}}}

    assert sim._resolve_condensation_carrier_gas() == "O2"


def test_argon_flow_atmosphere_uses_argon_transport_properties():
    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.melt = MeltState(atmosphere=Atmosphere.ARGON_FLOW)
    sim.setpoints = {"campaigns": {}}

    assert sim._resolve_condensation_carrier_gas() == "Ar"


def test_explicit_campaign_pn2_carrier_precedes_controlled_o2_inference():
    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.melt = MeltState(
        campaign=CampaignPhase.C2A,
        atmosphere=Atmosphere.CONTROLLED_O2,
    )
    sim.setpoints = {
        "campaigns": {"C2A_continuous": {"carrier_gas": "pN2"}}
    }

    assert sim._resolve_condensation_carrier_gas() == "N2"


def test_default_setpoint_recipes_are_viscous():
    setpoints = yaml.safe_load((DATA_DIR / "setpoints.yaml").read_text())
    hot_wall_pipe = setpoints["furnace"]["hot_wall_pipe"]
    pipe_diameter_m = float(hot_wall_pipe["typical_cm"]) / 100.0
    failures = []

    for campaign_name, config in setpoints["campaigns"].items():
        if config.get("flow_regime") != "viscous":
            continue
        pressure_mbar = _midpoint(config["p_total_mbar"])
        diagnostic = condensation_module.knudsen_regime_diagnostic(
            overhead_pressure_mbar=pressure_mbar,
            gas_temperature_C=1500.0,
            pipe_diameter_m=pipe_diameter_m,
        )
        if diagnostic["regime"] != KnudsenRegime.VISCOUS.value:
            failures.append({
                "campaign": campaign_name,
                "pressure_mbar": pressure_mbar,
                "pipe_diameter_m": pipe_diameter_m,
                "diagnostic": diagnostic,
            })

    assert failures == []


def test_c2a_recipe_viscous_run_has_no_knudsen_warning():
    run = PyrolysisRun(
        feedstock_id="mars_basalt",
        campaign="C2A",
        hours=1,
        additives_kg={"C": 30.0},
        force_builtin_vapor_pressure=True,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "knudsen-regime-test",
        },
    )
    session = run._start_session()
    session.simulator.melt.temperature_C = 1700.0

    document = run._run_session(session)
    diagnostic = document["run_metadata"]["knudsen_regime_diagnostic"]

    assert document["status"] in {"ok", "partial"}
    assert diagnostic["status"] == "ok"
    assert diagnostic["warnings"] == []
    assert {
        segment["regime"] for segment in diagnostic["segments"]
    } == {KnudsenRegime.VISCOUS.value}


def test_pressure_coating_pareto_diagnostic_uses_actual_kn_gate_and_length():
    run = PyrolysisRun(
        feedstock_id="mars_basalt",
        campaign="C2A",
        hours=1,
        additives_kg={"C": 30.0},
        force_builtin_vapor_pressure=True,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "pressure-pareto-test",
        },
    )
    session = run._start_session()
    session.simulator.melt.temperature_C = 1700.0

    document = run._run_session(session)
    diagnostic = document["run_metadata"]["pressure_coating_pareto_diagnostic"]
    gate = diagnostic["gate"]

    assert diagnostic["schema_version"] == "pressure-coating-pareto-v1"
    assert gate["no_warning_knudsen_threshold"] == pytest.approx(
        condensation_module.VISCOUS_KNUDSEN_MAX
    )
    assert gate["hard_refusal_knudsen_threshold"] == pytest.approx(
        condensation_module.FREE_MOLECULAR_KNUDSEN_MIN
    )
    assert gate["controlling_characteristic_length_m"] == pytest.approx(0.12)
    assert gate["characteristic_length_source"] == (
        "knudsen_regime_diagnostic.segments[*].characteristic_length_m"
    )
    assert diagnostic["current"]["distance_from_no_warning_gate_pressure_factor"] > 1.0
    assert set(diagnostic["by_species"]).issuperset({"Na", "K", "SiO", "Fe"})


@pytest.mark.parametrize("command_mbar", [10., 1e-6])
def test_c2a_recipe_free_molecular_transport_is_continuous(monkeypatch, command_mbar):
    run = PyrolysisRun(
        feedstock_id="mars_basalt",
        campaign="C2A",
        hours=1,
        additives_kg={"C": 30.0},
        force_builtin_vapor_pressure=True,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "knudsen-regime-test",
        },
    )
    session = run._start_session()
    sim = session.simulator
    sim.melt.temperature_C = 1700.0
    if command_mbar == 1e-6:
        # Simulate a stranded regulator. Normal C2A control raises the
        # command to the 5 mbar N2 floor before the chamber is read.
        monkeypatch.setattr(sim, "_apply_c2a_knudsen_pressure_adjustment", lambda: None)
        sim.melt.p_total_mbar = command_mbar
    original_estimate = sim.overhead_model.estimate_transport_state
    transport_reader_pressures = []

    def low_pressure_transport(evap_flux, melt, **kwargs):
        state = dict(original_estimate(evap_flux, melt, **kwargs))
        # Deliberately lower than the C2A command to separate the readers.
        state["pressure_mbar"] = 1.0
        state["vapor_pressure_mbar"] = min(
            float(state["vapor_pressure_mbar"]),
            state["pressure_mbar"],
        )
        transport_reader_pressures.append(state["pressure_mbar"])
        return state

    monkeypatch.setattr(
        sim.overhead_model, "estimate_transport_state", low_pressure_transport
    )
    # A trace inlet leaves the C2A command in control of the chamber.
    monkeypatch.setattr(
        sim,
        "_surface_backpressure_vector_for_committed_flux",
        lambda _flux: {"SiO": 1.0e-6 * PA_PER_MBAR},
    )

    document = run._run_session(session)
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(sim)
    diagnostic = document["run_metadata"]["knudsen_regime_diagnostic"]

    assert document["status"] in {"ok", "partial"}
    # In an outflow hour P = max(command, sum of gas partials).
    # At 1e-6 mbar = 1e-4 Pa, lambda = kT/(sqrt(2) pi d² P)
    # exceeds 100 m for T ~ 1900 K and d ~ 4e-10 m. Kn >> 10 on
    # a decimetre pipe. At 10 mbar lambda falls by seven decades.
    assert transport_reader_pressures
    assert transport_reader_pressures[-1] == pytest.approx(1.0)
    assert sim.melt.p_total_mbar == pytest.approx(command_mbar)
    assert diagnostic["overhead_pressure_mbar"] == pytest.approx(sim.melt.p_total_mbar)
    assert sim.condensation_model.species_partial_pressures_mbar["SiO"] == (
        pytest.approx(1.0e-6)
    )
    assert diagnostic["segments"]
    if command_mbar == 1e-6:
        assert diagnostic["status"] == "warning"
        assert diagnostic["reason"] == "knudsen_outside_viscous_flow"
        assert any(
            segment["regime"] == KnudsenRegime.FREE_MOLECULAR.value
            for segment in diagnostic["segments"]
        )
        return
    assert diagnostic["status"] == "ok"
    assert all(
        segment["regime"] == KnudsenRegime.VISCOUS.value
        for segment in diagnostic["segments"]
    )


def test_direct_condensation_model_with_invalid_kn_refuses_before_routing(
    monkeypatch,
):
    train = CondensationTrain.create_default()
    model = CondensationModel(train, wall_temperature_C=1800.0)
    melt = MeltState()
    melt.temperature_C = 1700.0
    flux = EvaporationFlux(species_kg_hr={"Fe": 1.0}, total_kg_hr=1.0)
    stage_collections = [dict(stage.collected_kg) for stage in model.train.stages]
    operating_history = list(model.operating_history)
    monkeypatch.setattr(
        condensation_module,
        "_knudsen_number",
        lambda *args, **kwargs: -1.0,
    )

    with pytest.raises(transport_regime_module.TransportRegimeRefusal) as exc_info:
        model.route(flux, melt)

    assert exc_info.value.category == "invalid_knudsen_number"
    assert exc_info.value.reason == "invalid_knudsen_number"
    assert [dict(stage.collected_kg) for stage in model.train.stages] == (
        stage_collections
    )
    assert model.operating_history == operating_history


def _midpoint(value):
    if isinstance(value, (list, tuple)):
        return sum(float(item) for item in value) / len(value)
    return float(value)
