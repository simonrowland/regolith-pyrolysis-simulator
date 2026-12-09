from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from engines.engine_commissioning import PUBLISHED_AUTHORITY_OUTSIDE
from simulator.accounting.stage0_inventory import STAGE0_RELEASE_KINETICS
from simulator.campaigns import (
    CAMPAIGN_DEPLETION_SIGNAL_INVALID_REFUSAL_REASON,
    CampaignEndpointRefusal,
    CampaignHoldAcquisitionRefusal,
    CampaignHoldTargetRefusal,
    CampaignManager,
    c0_exit_record,
    c0_exit_run_notice,
)
from simulator.core import PyrolysisSimulator
from simulator.runner import _attach_c0_exit_notice
from simulator.state import (
    BatchRecord,
    CampaignPhase,
    CondensationTrain,
    EvaporationFlux,
    HourSnapshot,
    MeltState,
)


DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def _setpoints() -> dict:
    return yaml.safe_load((DATA_DIR / "setpoints.yaml").read_text()) or {}


def _melt(
    campaign: CampaignPhase,
    hour: int,
    *,
    temperature_C: float = 25.0,
    composition_kg: dict[str, float] | None = None,
    voltage_V: float = 0.0,
    current_A: float = 100.0,
    low_current_hours: int = 0,
) -> MeltState:
    return MeltState(
        campaign=campaign,
        campaign_hour=hour,
        temperature_C=temperature_C,
        composition_kg=composition_kg or {
            "SiO2": 50.0,
            "Al2O3": 20.0,
            "CaO": 30.0,
        },
        mre_voltage_V=voltage_V,
        mre_current_A=current_A,
        mre_low_current_hours=low_current_hours,
    )


def _flux(total_kg_hr: float = 0.0, **species_kg_hr: float) -> EvaporationFlux:
    return EvaporationFlux(
        total_kg_hr=total_kg_hr,
        species_kg_hr=species_kg_hr,
    )


def test_t155_delta_materializes_once_at_phase_entry_and_defaults_stay_equal():
    defaults = _setpoints()
    manager = CampaignManager(copy.deepcopy(defaults))
    melt = _melt(CampaignPhase.C2B, 0)
    assert manager._get_base_temp_target(CampaignPhase.C2B, 0, melt) == (1480.0, 10.0)
    assert manager._get_base_temp_target(CampaignPhase.C5, 0, melt) == (1575.0, 5.0)
    assert manager._get_base_temp_target(CampaignPhase.C6, 0, melt)[0] == 1400.0

    patched = copy.deepcopy(defaults)
    patched["campaigns"]["C2B"]["target_delta_below_ceiling_C"] = 20.0
    patched["campaigns"]["C5"]["target_delta_below_ceiling_C"] = 50.0
    before = copy.deepcopy(patched)
    manager = CampaignManager(patched)
    manager.configure_campaign(melt, CampaignPhase.C2B)
    assert manager._get_base_temp_target(CampaignPhase.C2B, 0, melt) == (1460.0, 10.0)
    manager.configure_campaign(melt, CampaignPhase.C5)
    assert manager._get_base_temp_target(CampaignPhase.C5, 0, melt) == (1600.0, 5.0)
    assert patched == before


def test_t155_delta_translates_below_low_hardware_ceiling_without_low_clamp():
    patched = _setpoints()
    patched["furnace_max_T_C"] = 1300.0
    patched["campaigns"]["C2B"]["target_delta_below_ceiling_C"] = 20.0
    manager = CampaignManager(patched)
    melt = _melt(CampaignPhase.C2B, 0)
    manager.configure_campaign(melt, CampaignPhase.C2B)
    assert manager._get_base_temp_target(CampaignPhase.C2B, 0, melt)[0] == 1280.0


def test_c2a_staged_endpoint_refuses_unknown_species():
    manager = CampaignManager(_setpoints())

    with pytest.raises(ValueError, match="unknown species"):
        manager._c2a_staged_log_slope_depletion_complete(
            species=("TypoSpecies",),
            evap_flux=_flux(),
            epsilon_per_hr=0.01,
        )


def test_c2a_staged_endpoint_prevalidates_all_species_before_yield_mutation():
    manager = CampaignManager(_setpoints())
    manager._c2a_staged_cumulative_yield_mol_by_species = {"Na": 2.0}
    manager._c2a_staged_last_log_slope_by_species = {"Na": 0.25}
    before_yield = dict(manager._c2a_staged_cumulative_yield_mol_by_species)
    before_slopes = dict(manager._c2a_staged_last_log_slope_by_species)

    with pytest.raises(ValueError, match="unknown species"):
        manager._c2a_staged_log_slope_depletion_complete(
            species=("Na", "TypoSpecies"),
            evap_flux=_flux(Na=1.0),
            epsilon_per_hr=0.01,
        )

    assert manager._c2a_staged_cumulative_yield_mol_by_species == before_yield
    assert manager._c2a_staged_last_log_slope_by_species == before_slopes


@pytest.mark.parametrize("depletion_mode", ["log_slope", "legacy_decay"])
def test_c2a_staged_unresolved_species_does_not_count_as_depleted(
    depletion_mode: str,
) -> None:
    setpoints = _setpoints()
    staged = setpoints["campaigns"]["C2A_staged"]
    staged["max_hold_hr"] = 10
    if depletion_mode == "legacy_decay":
        staged["depletion_flux_decay_fraction"] = 0.5
    else:
        staged["depletion_flux_decay_fraction"] = 0.0
    staged["stages"] = [{
        "name": "alkali_early_fe",
        "duration_h": 10,
        "target_C": 1250,
        "ramp_rate_C_per_hr": 600,
        "depletion_log_slope_epsilon_per_hr": (
            0.01 if depletion_mode == "log_slope" else 0.0
        ),
        "endpoint": {"flux_decay_species": ["Na"], "min_hold_h": 1},
    }]
    manager = CampaignManager(setpoints)
    vapour_overlay = {
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": "Na",
            "hour": 0,
            "reason": "channel_refused",
        }],
    }
    manager._c2a_staged_cumulative_yield_mol_by_species = {"Na": 1.0}
    manager._c2a_staged_peak_flux_by_species = {"Na": 1.0}

    assert manager.check_endpoint(
        _melt(CampaignPhase.C2A_STAGED, 0, temperature_C=1250.0),
        _flux(total_kg_hr=1.0, K=1.0),
        CondensationTrain(),
        BatchRecord(),
        vapour_overlay=vapour_overlay,
    ) is False
    assert manager._c2a_staged_stage_idx == 0
    assert manager._c2a_staged_cumulative_yield_mol_by_species["Na"] == 1.0
    assert manager._c2a_staged_peak_flux_by_species["Na"] == 1.0


@pytest.mark.parametrize(
    (
        "campaign",
        "hour",
        "temperature_C",
        "flux",
        "record",
        "composition_kg",
        "voltage_V",
        "current_A",
        "low_current_hours",
        "expected",
    ),
    [
        # Without a computed prediction, C0 remains incomplete until its
        # configured maximum-hold backstop.
        (CampaignPhase.C0, 9, 940.0, _flux(), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C0, 10, 940.0, _flux(), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C0, 25, 25.0, _flux(), BatchRecord(), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C0B, 3, 1199.9, _flux(), BatchRecord(), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C0B, 3, 1200.0, _flux(), BatchRecord(), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C2A, 18, 25.0, _flux(0.1), BatchRecord(), None, 0.0, 100.0, 0, False),
        # SC-109: unarmed sub-threshold flux must NOT soft-complete (was True).
        (CampaignPhase.C2A, 18, 25.0, _flux(0.099), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C2A, 30, 25.0, _flux(99.0), BatchRecord(), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C2A_STAGED, 7, 25.0, _flux(), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C2A_STAGED, 8, 25.0, _flux(), BatchRecord(), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C2B, 8, 25.0, _flux(Fe=0.05), BatchRecord(), None, 0.0, 100.0, 0, False),
        # SC-109: unarmed / missing-species zero rate must NOT soft-complete.
        (CampaignPhase.C2B, 8, 25.0, _flux(Fe=0.049), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C2B, 20, 25.0, _flux(Fe=9.0), BatchRecord(), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C3_K, 2, 25.0, _flux(), BatchRecord(path="A_staged"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C3_K, 3, 25.0, _flux(), BatchRecord(path="A_staged"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C3_K, 12, 25.0, _flux(), BatchRecord(path="A"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C3_K, 25, 25.0, _flux(), BatchRecord(path="B"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C3_NA, 3, 25.0, _flux(), BatchRecord(path="A_staged"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C3_NA, 18, 25.0, _flux(), BatchRecord(path="A"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C3_NA, 35, 25.0, _flux(), BatchRecord(path="B"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C4, 6, 25.0, _flux(Mg=0.02), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C4, 6, 25.0, _flux(Mg=0.019), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C4, 20, 25.0, _flux(Mg=9.0), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C5, 14, 25.0, _flux(), BatchRecord(branch="two"), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C5, 15, 25.0, _flux(), BatchRecord(branch="two"), None, 0.0, 100.0, 0, False),
        (CampaignPhase.C5, 10, 25.0, _flux(), BatchRecord(branch="two"), None, 1.6, 4.0, 1, False),
        # SC-109: unarmed low-current consecutive hours must NOT soft-complete.
        (CampaignPhase.C5, 10, 25.0, _flux(), BatchRecord(branch="two"), None, 1.6, 4.0, 3, False),
        (CampaignPhase.C5, 800, 25.0, _flux(), BatchRecord(branch="two"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C5, 799, 25.0, _flux(), BatchRecord(branch="one"), None, 0.0, 100.0, 0, True),
        (CampaignPhase.C5, 800, 25.0, _flux(), BatchRecord(branch="one"), None, 0.0, 100.0, 0, True),
        # Inventory evidence in docs-private/research/2026-07-18-c6primary/
        # report.md:20-22 records zero provider transitions while every C6
        # snapshot remained in transport-limited preheat. Depletion and the
        # reaction-hold cap therefore cannot complete C6 at 25 C.
        (
            CampaignPhase.C6,
            0,
            25.0,
            _flux(),
            BatchRecord(),
            {"SiO2": 10.0, "Al2O3": 7.5, "CaO": 82.5},
            0.0,
            100.0,
            0,
            False,
        ),
        (
            CampaignPhase.C6,
            0,
            25.0,
            _flux(),
            BatchRecord(),
            {"SiO2": 10.0, "Al2O3": 7.4, "CaO": 82.6},
            0.0,
            100.0,
            0,
            False,
        ),
        (CampaignPhase.C6, 20, 25.0, _flux(), BatchRecord(), None, 0.0, 100.0, 0, False),
        (CampaignPhase.MRE_BASELINE, 0, 25.0, _flux(), BatchRecord(), None, 2.44, 9.0, 2, False),
        # SC-109: unarmed low current at min voltage must NOT soft-complete.
        (CampaignPhase.MRE_BASELINE, 0, 25.0, _flux(), BatchRecord(), None, 2.45, 9.0, 2, False),
        (CampaignPhase.MRE_BASELINE, 120, 25.0, _flux(), BatchRecord(), None, 0.0, 100.0, 0, True),
    ],
)
def test_configured_campaign_endpoints_match_legacy_trip_points(
    campaign: CampaignPhase,
    hour: int,
    temperature_C: float,
    flux: EvaporationFlux,
    record: BatchRecord,
    composition_kg: dict[str, float] | None,
    voltage_V: float,
    current_A: float,
    low_current_hours: int,
    expected: bool,
):
    manager = CampaignManager(_setpoints())
    melt = _melt(
        campaign,
        hour,
        temperature_C=temperature_C,
        composition_kg=composition_kg,
        voltage_V=voltage_V,
        current_A=current_A,
        low_current_hours=low_current_hours,
    )

    assert manager.check_endpoint(
        melt,
        flux,
        CondensationTrain(),
        record,
        atom_ledger=(
            _c4_ledger() if campaign == CampaignPhase.C4 else None
        ),
    ) is expected


def _assert_computed_c0_exit_notice(notice: dict) -> None:
    assert notice["outcome"] == "incomplete"
    assert notice["backstop"] == "computed_exit"
    assert notice["kinetics"] == STAGE0_RELEASE_KINETICS
    assert notice["release_curves"] == "uncertified (t-1417)"
    assert notice["ticket"] == "t-1417"
    assert notice["authority"] == PUBLISHED_AUTHORITY_OUTSIDE
    message = str(notice["message"])
    assert "fiat-ledgered" in message
    assert "uncertified" in message
    assert "t-1417" in message
    assert str(notice["authority"]) in message
    assert notice["alkali_retention_budget_fraction"] == 1.0e-3
    assert notice["budget_authority"] == "owner:d-244"
    assert notice["phase_state_ticket"] == "t-1460"
    assert "liquid-law extrapolated" in notice["phase_state"]
    assert notice["ramp_authority"] == "owner_fiat"
    assert notice["ramp_model_bounded"] is False
    assert notice["ramp_C_per_hr"] == float(
        _setpoints()["campaigns"]["C0"]["dT_dt_C_per_hr"]
    )


def test_c0_computed_exit_uses_temperature_and_evacuation_bound():
    manager = CampaignManager(_setpoints())
    prediction = {
        "T_exit_C": 900.0,
        "T_exit_reached_hr": 4.375,
        "t_evac_hr": 8.0,
        "forecast_engine": "internal-analytical",
        "requested_exit_window_hr": 8.0,
        "runtime_exit_window_hr": 8.0,
        "alkali_retention_budget_fraction": 1.0e-3,
        "budget_authority": "owner:d-244",
        "phase_state": "unknown; analytical liquid-law extrapolated",
        "phase_state_ticket": "t-1460",
        "release_curves": "uncertified (t-1417)",
    }
    manager.c0_exit_prediction = prediction
    assert manager.check_endpoint(
        _melt(CampaignPhase.C0, 6, temperature_C=900.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is False
    assert manager.last_c0_exit is None

    assert manager.check_endpoint(
        _melt(CampaignPhase.C0, 7, temperature_C=899.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is False
    assert manager.last_c0_exit is None

    inventory_diagnostic = {
        "targets": [{
            "key": "H2O",
            "remaining_kg": 1.0,
            "remaining_fraction": 0.5,
            "status": "ok",
            "remaining_accounts": ["process.stage0_volatile_feed"],
        }],
        "aggregate_remaining_fraction": 0.5,
        "stage0_release_kinetics": "diagnostic_only",
    }
    assert manager.check_endpoint(
        _melt(CampaignPhase.C0, 7, temperature_C=900.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
        transport_state={"target_inventory_diagnostic": inventory_diagnostic},
    ) is True
    notice = manager.last_c0_exit
    _assert_computed_c0_exit_notice(notice)
    assert notice["forecast_engine"] == "internal-analytical"
    assert notice["T_exit_C"] == 900.0
    assert notice["t_evac_hr"] == 8.0
    assert notice["unreleased_inventory_at_exit"] == {
        "targets": [{
            "key": "H2O",
            "remaining_kg": 1.0,
            "remaining_fraction": 0.5,
            "status": "ok",
        }],
    }
    assert "aggregate_remaining_fraction" not in notice["unreleased_inventory_at_exit"]
    assert "remaining_accounts" not in notice["unreleased_inventory_at_exit"]["targets"][0]
    assert notice["sulfates_routed_to"] == "melt_or_C0b"
    sim = SimpleNamespace(campaign_mgr=manager)
    assert c0_exit_run_notice(sim) == notice
    metadata: dict = {}
    _attach_c0_exit_notice(metadata, sim)
    _attach_c0_exit_notice(metadata, sim)
    assert list(metadata) == ["c0_exit"]
    assert metadata["c0_exit"] == notice

    backstop = CampaignManager(_setpoints())
    backstop.c0_exit_prediction = {
        **prediction,
        "t_evac_hr": 56.0,
        "runtime_exit_window_hr": 56.0,
        "evacuation_max_hold_hr": 25.0,
        "evacuation_bound_unmet": True,
        "evacuation_bound_unmet_hr": 31.0,
        "evacuation_unreleased_gas_mass_kg": 21.0,
        "evacuation_unreleased_gas_inventory_kg": {"H2O": 21.0},
    }
    assert backstop.check_endpoint(
        _melt(CampaignPhase.C0, 25, temperature_C=25.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is True
    assert backstop.last_c0_exit["outcome"] == "incomplete"
    assert backstop.last_c0_exit["backstop"] == "maximum_hold"
    assert backstop.last_c0_exit["T_exit_C"] == 900.0
    assert backstop.last_c0_exit["t_evac_hr"] == 56.0
    assert backstop.last_c0_exit["evacuation_bound_unmet"] is True
    assert backstop.last_c0_exit["evacuation_bound_unmet_hr"] == 31.0
    assert backstop.last_c0_exit["evacuation_unreleased_gas_mass_kg"] == 21.0
    assert backstop.last_c0_exit["evacuation_unreleased_gas_inventory_kg"] == {
        "H2O": 21.0
    }
    assert backstop.last_c0_exit["evacuation_bound_backstop_fired"] is True
    assert c0_exit_run_notice(SimpleNamespace(campaign_mgr=backstop)) == (
        backstop.last_c0_exit
    )


def test_c0_exit_forecast_engine_is_optional_and_closed():
    prediction = {
        "T_exit_C": 900.0,
        "t_evac_hr": 8.0,
        "prediction_status": "ok",
    }
    kwargs = {
        "kinetics": STAGE0_RELEASE_KINETICS,
        "backstop": "computed_exit",
        "ramp_C_per_hr": 200.0,
    }

    legacy_notice = c0_exit_record(prediction=prediction, **kwargs)
    assert "forecast_engine" not in legacy_notice

    recorded_notice = c0_exit_record(
        prediction={**prediction, "forecast_engine": "internal-analytical"},
        **kwargs,
    )
    assert recorded_notice["forecast_engine"] == "internal-analytical"

    refusal_detail = {
        "exception_class": "TypeError",
        "exception_message": "cannot pickle '_thread.lock' object",
    }
    refused_notice = c0_exit_record(
        prediction={
            **prediction,
            "forecast_context_refusal_detail": refusal_detail,
        },
        **kwargs,
    )
    assert "forecast_context_refusal_detail" not in refused_notice
    assert "TypeError" in refused_notice["message"]
    assert refusal_detail["exception_message"] in refused_notice["message"]

    with pytest.raises(ValueError, match="unknown C0 forecast engine"):
        c0_exit_record(
            prediction={**prediction, "forecast_engine": "free-text-engine"},
            **kwargs,
        )


def test_c0_exit_forecast_does_not_raise_for_scalar_temperature_range():
    sim = SimpleNamespace(
        campaign_mgr=SimpleNamespace(
            _campaign_config=lambda _campaign: {
                "alkali_retention_budget_fraction": 1.0e-3,
                "temp_range_C": 900.0,
            }
        )
    )
    sim._build_c0_forecast_context = lambda: (sim, "")
    sim._evaluate_c0_exit_forecast = (
        lambda **kwargs: PyrolysisSimulator._evaluate_c0_exit_forecast(
            sim, **kwargs
        )
    )

    prediction = PyrolysisSimulator._predict_c0_exit(sim)

    assert prediction["T_exit_C"] is None
    assert prediction["prediction_status"] == (
        "unavailable_invalid_temperature_range"
    )


def test_c0_first_melt_backstop_beats_the_maximum_hold():
    manager = CampaignManager(_setpoints())
    manager.c0_first_melt_backstop = True
    assert manager.check_endpoint(
        _melt(CampaignPhase.C0, 25, temperature_C=940.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is True
    assert manager.last_c0_exit["outcome"] == "incomplete"
    assert manager.last_c0_exit["backstop"] == "first_melt"
    assert manager.last_c0_exit["kinetics"] == STAGE0_RELEASE_KINETICS
    assert c0_exit_run_notice(SimpleNamespace(campaign_mgr=manager)) == (
        manager.last_c0_exit
    )


def test_c0_operator_max_hours_stays_an_incomplete_hold():
    manager = CampaignManager(_setpoints())
    manager.overrides["C0"] = {"max_hours": 1.0}
    assert manager.check_endpoint(
        _melt(CampaignPhase.C0, 0, temperature_C=940.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is True
    assert manager.last_c0_exit["outcome"] == "incomplete"
    assert manager.last_c0_exit["backstop"] == "maximum_hold"
    assert manager.last_c0_exit["kinetics"] == STAGE0_RELEASE_KINETICS
    assert manager.last_c0_exit["release_curves"] == "uncertified (t-1417)"
    assert c0_exit_run_notice(SimpleNamespace(campaign_mgr=manager)) == (
        manager.last_c0_exit
    )


def test_c0_first_melt_beats_an_operator_max_hours_override():
    manager = CampaignManager(_setpoints())
    manager.overrides["C0"] = {"max_hours": 1.0}
    manager.c0_first_melt_backstop = True
    assert manager.check_endpoint(
        _melt(CampaignPhase.C0, 0, temperature_C=20.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is True
    assert manager.last_c0_exit["outcome"] == "incomplete"
    assert manager.last_c0_exit["backstop"] == "first_melt"
    assert manager.last_c0_exit["kinetics"] == STAGE0_RELEASE_KINETICS
    assert c0_exit_run_notice(SimpleNamespace(campaign_mgr=manager)) == (
        manager.last_c0_exit
    )


def test_c0_first_melt_stays_ahead_of_computed_exit_and_max_hold():
    manager = CampaignManager(_setpoints())
    manager.overrides["C0"] = {"max_hours": 1.0}
    manager.c0_first_melt_backstop = True
    manager.c0_exit_prediction = {
        "T_exit_C": 900.0,
        "runtime_exit_window_hr": 1.0,
    }
    assert manager.check_endpoint(
        _melt(CampaignPhase.C0, 0, temperature_C=900.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is True
    assert manager.last_c0_exit["backstop"] == "first_melt"
    assert manager.last_c0_exit["T_exit_C"] == 900.0
    assert c0_exit_run_notice(SimpleNamespace(campaign_mgr=manager)) == (
        manager.last_c0_exit
    )


def _c4_snapshot(*, temperature_C: float, mg_rate: float) -> HourSnapshot:
    return HourSnapshot(
        campaign=CampaignPhase.C4,
        temperature_C=temperature_C,
        evap_flux=_flux(Mg=mg_rate),
    )


def _c4_ledger(
    *,
    feedstock_na_atom_mol: float = 800.0,
    additive_na_atom_mol: float = 200.0,
    residual_na_atom_mol: float = 1.0,
    residual_mg_atom_mol: float = 500.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        external_loads=(
            SimpleNamespace(
                account="process.raw_feedstock",
                origin_atom_moles={"feedstock": {"Na": feedstock_na_atom_mol}},
            ),
            SimpleNamespace(
                account="reservoir.reagent.Na",
                origin_atom_moles={"reagent": {"Na": additive_na_atom_mol}},
            ),
        ),
        atom_moles_by_account=lambda account: (
            {"Na": residual_na_atom_mol, "Mg": residual_mg_atom_mol}
            if account == "process.cleaned_melt"
            else {}
        ),
    )


def test_c4_na_endpoint_uses_005_percent_of_feedstock_and_additive_na() -> None:
    setpoints = _setpoints()
    manager = CampaignManager(setpoints)
    ledger = _c4_ledger(residual_na_atom_mol=0.5)

    assert setpoints["outdoor_alkali_loss_limit_fraction_of_feed"] == 0.0005
    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 0, temperature_C=1220.0),
        _flux(Mg=0.0),
        CondensationTrain(),
        BatchRecord(),
        atom_ledger=ledger,
    ) is True

    termination = manager.last_c4_termination
    assert manager.last_campaign_stop == {
        "stop_reason": "endpoint_met",
        "detail": "na_residual",
    }
    assert termination["outcome"] == "endpoint_met"
    assert termination["stop_reason"] == "endpoint_met"
    assert termination["feed_na_atom_mol"] == pytest.approx(1000.0)
    assert termination["na_endpoint_threshold_atom_mol"] == pytest.approx(0.5)
    assert termination["completed_window_hr"] == 0.0
    assert termination["residual_melt"]["Na_kg"] > 0.0
    assert termination["residual_melt"]["Mg_kg"] > 0.0
    assert termination["residual_melt"]["flag"] == "endpoint_met"


def test_c4_acquired_low_rate_is_ineligible_until_signal_arms() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(snapshots=[
        _c4_snapshot(temperature_C=1580.0, mg_rate=0.019)
        for _ in range(5)
    ])

    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 5, temperature_C=1580.0),
        _flux(Mg=0.019),
        CondensationTrain(),
        record,
        atom_ledger=_c4_ledger(),
    ) is False


def test_c4_acquired_high_rate_arms_without_ending() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(snapshots=[
        _c4_snapshot(temperature_C=1580.0, mg_rate=0.019)
        for _ in range(5)
    ])

    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 5, temperature_C=1580.0),
        _flux(Mg=0.021),
        CondensationTrain(),
        record,
        atom_ledger=_c4_ledger(),
    ) is False


def test_c4_max_hold_without_signal_has_distinct_outcome() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(snapshots=[
        _c4_snapshot(temperature_C=1580.0, mg_rate=0.0)
        for _ in range(19)
    ])

    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 19, temperature_C=1580.0),
        _flux(Mg=0.0),
        CondensationTrain(),
        record,
        atom_ledger=_c4_ledger(),
    ) is True
    assert manager.last_c4_termination["outcome"] == "max_hold_no_signal"
    assert manager.last_c4_termination["stop_reason"] == "time_cap"
    assert manager.last_c4_termination["residual_melt"]["flag"] == "time_cap"


def test_c4_acquisition_cap_advances_with_flagged_residual() -> None:
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_target_acquisition_hr"] = 1.0
    manager = CampaignManager(setpoints)
    sim = object.__new__(PyrolysisSimulator)
    sim.campaign_mgr = manager
    sim.melt = _melt(CampaignPhase.C4, 1, temperature_C=1220.0)
    sim.train = CondensationTrain()
    sim.record = BatchRecord()
    sim.atom_ledger = _c4_ledger()
    sim.overhead = SimpleNamespace()
    sim.pending_decision = None
    sim.paused_for_decision = False
    sim._last_c4_refusal_diagnostic = {}
    sim._c4_campaign_refused = False

    assert sim._check_campaign_endpoint(_flux(Mg=0.0)) is True
    assert sim._c4_campaign_refused is False
    assert sim.campaign_endpoint_refused() is False
    assert manager.last_c4_termination["stop_reason"] == "time_cap"
    assert manager.last_c4_termination["completed_window_hr"] == 0.0
    assert manager.last_c4_termination["residual_melt"]["flag"] == "time_cap"
    assert manager.last_c4_termination["residual_melt"]["Na_kg"] > 0.0
    assert manager.last_c4_termination["residual_melt"]["Mg_kg"] > 0.0
    assert manager.get_next_campaign(CampaignPhase.C4, sim.record) == (
        CampaignPhase.C2A
    )


def test_c4_transport_hold_hours_do_not_burn_acquisition_budget() -> None:
    """Loop-3 full transport holds must not spend max_target_acquisition_hr.

    b-147 Pref_GF leaves ~17 kg C3 overhead holdup into C4; controlled_o2
    pipe capacity ~0.35 kg/hr zeros the ramp for tens of hours. The 120 h
    acquisition budget is preheat opportunity, not holdup-drain wall clock.
    """
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_target_acquisition_hr"] = 3.0
    manager = CampaignManager(setpoints)
    # Three prior hours fully transport-throttled below the window.
    hold_snaps = [
        HourSnapshot(
            campaign=CampaignPhase.C4,
            temperature_C=1150.0,
            evap_flux=_flux(Mg=0.0),
            nominal_ramp_rate_C_hr=10.0,
            actual_ramp_rate_C_hr=0.0,
            throttle_reason=(
                "equipment incompatibility [controlled_o2_no_equipment] "
                "saturated (5000%)"
            ),
        )
        for _ in range(3)
    ]
    # Wall campaign hour 3 (completed=4) would cap under wall-clock
    # semantics; opportunity hours are still 0 (all holds + current hold).
    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 3, temperature_C=1150.0),
        _flux(Mg=0.0),
        CondensationTrain(),
        BatchRecord(snapshots=hold_snaps),
        transport_state={
            "binding_cause": "controlled_o2_no_equipment",
            "saturation_pct": 5000.0,
            "nominal_ramp_rate_C_hr": 10.0,
            "actual_ramp_rate_C_hr": 0.0,
            "throttle_reason": (
                "equipment incompatibility [controlled_o2_no_equipment] "
                "saturated (5000%)"
            ),
        },
        atom_ledger=_c4_ledger(),
    ) is False

    # Three prior heating hours (no throttle) + current heating hour at
    # T still below window → opportunity=4 >= limit 3 → time cap.
    heat_snaps = [
        HourSnapshot(
            campaign=CampaignPhase.C4,
            temperature_C=1200.0 + 10.0 * i,
            evap_flux=_flux(Mg=0.0),
            nominal_ramp_rate_C_hr=10.0,
            actual_ramp_rate_C_hr=10.0,
            throttle_reason="",
        )
        for i in range(3)
    ]
    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 3, temperature_C=1230.0),
        _flux(Mg=0.0),
        CondensationTrain(),
        BatchRecord(snapshots=heat_snaps),
        transport_state={
            "binding_cause": "controlled_o2_no_equipment",
            "saturation_pct": 0.0,
            "nominal_ramp_rate_C_hr": 10.0,
            "actual_ramp_rate_C_hr": 10.0,
            "throttle_reason": "",
        },
        atom_ledger=_c4_ledger(),
    ) is True
    assert manager.last_c4_termination["stop_reason"] == "time_cap"
    assert manager.last_c4_termination["acquisition_opportunity_hr"] == 4.0
    assert manager.last_c4_termination["completed_campaign_hour"] == 4.0
    assert manager.last_c4_termination["residual_melt"]["flag"] == "time_cap"
    assert manager.last_campaign_stop == {
        "stop_reason": "time_cap",
        "detail": "c4_target_window_not_acquired",
    }


def test_c4_post_acquisition_process_wall_is_a_time_cap() -> None:
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_process_wall_clock_hr"] = 3.0
    manager = CampaignManager(setpoints)
    record = BatchRecord(snapshots=[
        _c4_snapshot(temperature_C=1580.0, mg_rate=0.021),
        _c4_snapshot(temperature_C=1570.0, mg_rate=0.0),
    ])

    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 2, temperature_C=1570.0),
        _flux(Mg=0.0),
        CondensationTrain(),
        record,
        atom_ledger=_c4_ledger(),
    ) is True
    assert manager.last_c4_termination["outcome"] == "c4_process_window_lost"
    assert manager.last_c4_termination["stop_reason"] == "time_cap"
    assert manager.last_c4_termination["elapsed_hours"] == 3.0
    assert manager.last_c4_termination["completed_window_hr"] == 1.0
    assert manager.last_c4_termination["current_in_window"] is False
    assert manager.last_c4_termination["process_wall_clock_limit_source"] == (
        "setpoint:C4.max_process_wall_clock_hr"
    )


def test_c4_continuously_in_window_wall_clock_exhaustion_is_distinct() -> None:
    """Operator max_hold can exceed process wall clock; still-in-window
    exhaustion must not be mislabeled process_window_lost."""
    setpoints = _setpoints()
    # Process ceiling 40 h; operator max_hours becomes max_hold via
    # _max_hold_hr and is intentionally larger than the process ceiling.
    setpoints["campaigns"]["C4"]["max_process_wall_clock_hr"] = 40.0
    manager = CampaignManager(setpoints)
    manager.overrides["C4"] = {"max_hours": 100.0}
    # 39 prior in-window snapshots + current in-window tick = 40 h wall.
    record = BatchRecord(snapshots=[
        _c4_snapshot(temperature_C=1580.0, mg_rate=1.0)
        for _ in range(39)
    ])

    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 39, temperature_C=1580.0),
        _flux(Mg=1.0),
        CondensationTrain(),
        record,
        atom_ledger=_c4_ledger(),
    ) is True
    assert manager.last_c4_termination["outcome"] == (
        "c4_process_wall_clock_exhausted"
    )
    assert manager.last_c4_termination["stop_reason"] == "time_cap"
    assert manager.last_c4_termination["elapsed_hours"] == 40.0
    assert manager.last_c4_termination["completed_window_hr"] == 40.0
    assert manager.last_c4_termination["current_in_window"] is True
    assert manager.last_c4_termination["operator_max_hold_hr"] == 100.0
    assert manager.last_c4_termination["process_wall_clock_limit_hr"] == 40.0
    assert manager.last_c4_termination["temperature_C"] == 1580.0
    assert manager.last_c4_termination["residual_melt"]["flag"] == "time_cap"


def test_c4_rise_then_decay_ends_after_in_window_minimum() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(snapshots=[
        _c4_snapshot(temperature_C=1580.0, mg_rate=0.021),
        *[
            _c4_snapshot(temperature_C=1580.0, mg_rate=0.02)
            for _ in range(4)
        ],
    ])

    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 5, temperature_C=1580.0),
        _flux(Mg=0.019),
        CondensationTrain(),
        record,
        atom_ledger=_c4_ledger(),
    ) is True
    assert manager.last_c4_termination["outcome"] == "mg_signal_depleted"


@pytest.mark.parametrize("invalid_limit", [float("nan"), float("inf"), 0.0, -1.0])
def test_c4_configured_acquisition_ceiling_requires_finite_positive_value(
    invalid_limit: float,
) -> None:
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_target_acquisition_hr"] = invalid_limit
    manager = CampaignManager(setpoints)

    with pytest.raises(
        ValueError,
        match="C4.max_target_acquisition_hr must be finite and positive",
    ):
        manager.check_endpoint(
            _melt(CampaignPhase.C4, 0, temperature_C=1220.0),
            _flux(Mg=0.0),
            CondensationTrain(),
            BatchRecord(),
            atom_ledger=_c4_ledger(),
        )


@pytest.mark.parametrize("invalid_limit", [float("nan"), float("inf"), 0.0, -1.0])
def test_c4_process_wall_clock_ceiling_requires_finite_positive_value(
    invalid_limit: float,
) -> None:
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_process_wall_clock_hr"] = invalid_limit
    manager = CampaignManager(setpoints)

    with pytest.raises(
        ValueError,
        match="C4.max_process_wall_clock_hr must be finite and positive",
    ):
        manager.check_endpoint(
            _melt(CampaignPhase.C4, 0, temperature_C=1580.0),
            _flux(Mg=0.0),
            CondensationTrain(),
            BatchRecord(),
            atom_ledger=_c4_ledger(),
        )


def test_c4_missing_feed_na_ledger_remains_a_typed_refusal() -> None:
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_target_acquisition_hr"] = 1.0
    sim = object.__new__(PyrolysisSimulator)
    sim.campaign_mgr = CampaignManager(setpoints)
    sim.melt = _melt(CampaignPhase.C4, 0, temperature_C=1220.0)
    sim.train = CondensationTrain()
    sim.record = BatchRecord()
    sim.atom_ledger = None
    sim.overhead = SimpleNamespace()
    sim.pending_decision = object()
    sim.paused_for_decision = True
    sim._last_c4_refusal_diagnostic = {}
    sim._c4_campaign_refused = False
    sim._last_c6_refusal_diagnostic = {}
    sim._c6_campaign_refused = False

    assert sim._check_campaign_endpoint(_flux(Mg=0.0)) is True
    assert sim._c4_campaign_refused is True
    assert sim.campaign_endpoint_refused() is True
    assert sim._c6_campaign_refused is False
    assert sim._last_c6_refusal_diagnostic == {}
    assert sim.pending_decision is None
    assert sim.paused_for_decision is False
    assert sim._last_c4_refusal_diagnostic["campaign"] == "C4"
    assert sim._last_c4_refusal_diagnostic["diagnostic"]["reason_refused"] == (
        "c4_feed_na_ledger_missing"
    )


def test_c6_current_at_target_tick_can_satisfy_composition_endpoint() -> None:
    manager = CampaignManager(_setpoints())
    melt = _melt(
        CampaignPhase.C6,
        0,
        temperature_C=1400.0,
        composition_kg={"SiO2": 10.0, "Al2O3": 7.4, "CaO": 82.6},
    )

    assert manager.check_endpoint(
        melt,
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is True


def test_c6_max_hold_counts_only_provider_dispatch_ticks() -> None:
    manager = CampaignManager(_setpoints())
    melt = _melt(CampaignPhase.C6, 80, temperature_C=1400.0)
    preheat = [
        HourSnapshot(campaign=CampaignPhase.C6, temperature_C=1150.0)
        for _ in range(40)
    ]
    at_hold = [
        HourSnapshot(
            campaign=CampaignPhase.C6,
            temperature_C=1400.0,
            c6_at_hold_target=True,
        )
        for _ in range(19)
    ]

    assert manager.check_endpoint(
        melt,
        _flux(),
        CondensationTrain(),
        BatchRecord(snapshots=[*preheat, *at_hold[:-1]]),
    ) is False
    assert manager.check_endpoint(
        melt,
        _flux(),
        CondensationTrain(),
        BatchRecord(snapshots=[*preheat, *at_hold]),
    ) is True


def test_c6_ramping_schedule_counts_only_tick_dispatch_evidence() -> None:
    manager = CampaignManager(_setpoints())
    manager.overrides["C6"] = {
        "lab_schedule": {
            "id": "c6-ramping-hold-clock",
            "duration_h": 2.0,
            "interpolation": "piecewise_linear",
            "interpolation_source_class": "assumption_with_sensitivity_marker",
            "interpolation_citation_id": "test",
            "interpolation_extraction_note": "ramping C6 regression",
            "furnace_ceiling_C": 1600.0,
            "melt_temperature_C": [
                {"t_h": 0.0, "value": 1200.0, "unit": "C"},
                {"t_h": 2.0, "value": 1400.0, "unit": "C"},
            ],
            "chamber_pressure_mbar": [
                {"t_h": 0.0, "value": 1.0, "unit": "mbar"},
                {"t_h": 2.0, "value": 1.0, "unit": "mbar"},
            ],
            "gas_boundary": {
                "background_gas": {
                    "species": "Ar",
                    "mole_fraction": 1.0,
                    "source_class": "assumption_with_sensitivity_marker",
                    "citation_id": "test",
                    "digest": "c6-ramp-argon",
                },
                "imposed_flow": {
                    "value": 0.3,
                    "unit": "NL_min",
                    "source_class": "assumption_with_sensitivity_marker",
                    "citation_id": "test",
                    "digest": "c6-ramp-flow",
                },
                "pressure_control": {
                    "mode": "flow_through_with_pump",
                    "source_class": "assumption_with_sensitivity_marker",
                    "citation_id": "test",
                    "digest": "c6-ramp-pressure",
                },
            },
        }
    }
    manager.setpoints["campaigns"]["C6"]["max_hold_hr"] = 2.0
    prior_melt = _melt(CampaignPhase.C6, 0, temperature_C=1400.0)
    current_melt = _melt(CampaignPhase.C6, 1, temperature_C=1400.0)
    prior_target, _ = manager.get_temp_target(
        CampaignPhase.C6, 0, prior_melt
    )
    current_target, _ = manager.get_temp_target(
        CampaignPhase.C6, 1, current_melt
    )
    assert prior_target == pytest.approx(1300.0)
    assert current_target == pytest.approx(1400.0)
    assert manager.c6_at_hold_target(prior_target, 1400.0) is False
    assert manager.c6_at_hold_target(current_target, 1400.0) is True

    late_acquisition = HourSnapshot(
        campaign=CampaignPhase.C6,
        temperature_C=1400.0,
        c6_at_hold_target=False,
    )
    assert manager.check_endpoint(
        current_melt,
        _flux(),
        CondensationTrain(),
        BatchRecord(snapshots=[late_acquisition]),
    ) is False


@pytest.mark.parametrize(
    "temperature_C",
    [float("nan"), float("inf"), float("-inf")],
)
def test_c6_nonfinite_temperature_refuses_before_endpoint(
    temperature_C: float,
) -> None:
    manager = CampaignManager(_setpoints())
    melt = _melt(CampaignPhase.C6, 0, temperature_C=temperature_C)

    with pytest.raises(CampaignHoldTargetRefusal, match="c6_hold_target_nonfinite"):
        manager.check_endpoint(
            melt,
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        )


@pytest.mark.parametrize(
    "hold_target_C",
    [float("nan"), float("inf"), float("-inf")],
)
def test_c6_nonfinite_hold_target_refuses_shared_dispatch_predicate(
    hold_target_C: float,
) -> None:
    with pytest.raises(CampaignHoldTargetRefusal, match="c6_hold_target_nonfinite"):
        CampaignManager.c6_at_hold_target(hold_target_C, 1400.0)


def test_c6_operator_max_hours_is_typed_acquisition_refusal() -> None:
    manager = CampaignManager(_setpoints())
    manager.overrides["C6"] = {"max_hours": 2.0}
    transport = {
        "binding_cause": "controlled_o2_no_equipment",
        "saturation_pct": 202.0,
        "evap_exceeds_transport": True,
    }

    assert manager.check_endpoint(
        _melt(CampaignPhase.C6, 0, temperature_C=1150.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
        transport_state=transport,
    ) is False
    with pytest.raises(CampaignHoldAcquisitionRefusal) as refusal:
        manager.check_endpoint(
            _melt(CampaignPhase.C6, 1, temperature_C=1150.0),
            _flux(),
            CondensationTrain(),
            BatchRecord(),
            transport_state=transport,
        )
    assert refusal.value.diagnostic["unacquired_hold_target_C"] == 1400.0
    assert refusal.value.diagnostic["acquisition_limit_source"] == (
        "operator_override:C6.max_hours"
    )
    assert refusal.value.diagnostic["binding_transport_state"] == transport

    # At target, the current tick has dispatched thermite before endpoint
    # evaluation, so the same operator wall clock is a successful escape.
    assert manager.check_endpoint(
        _melt(CampaignPhase.C6, 1, temperature_C=1400.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
        transport_state=transport,
    ) is True


def test_c6_configured_target_acquisition_ceiling_is_default_backstop() -> None:
    manager = CampaignManager(_setpoints())

    assert manager.check_endpoint(
        _melt(CampaignPhase.C6, 118, temperature_C=1150.0),
        _flux(),
        CondensationTrain(),
        BatchRecord(),
    ) is False
    with pytest.raises(CampaignHoldAcquisitionRefusal) as refusal:
        manager.check_endpoint(
            _melt(CampaignPhase.C6, 119, temperature_C=1150.0),
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        )
    assert refusal.value.diagnostic["acquisition_limit_hr"] == 120.0
    assert refusal.value.diagnostic["acquisition_limit_source"] == (
        "setpoint:C6.max_target_acquisition_hr"
    )


@pytest.mark.parametrize(
    "invalid_limit",
    [float("nan"), float("inf"), 0.0, -1.0],
)
def test_c6_configured_acquisition_ceiling_refuses_nonfinite_or_nonpositive(
    invalid_limit: float,
) -> None:
    setpoints = _setpoints()
    setpoints["campaigns"]["C6"]["max_target_acquisition_hr"] = invalid_limit
    manager = CampaignManager(setpoints)

    with pytest.raises(
        ValueError,
        match="max_target_acquisition_hr must be finite and positive",
    ):
        manager.check_endpoint(
            _melt(CampaignPhase.C6, 0, temperature_C=1150.0),
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        )


@pytest.mark.parametrize("invalid_limit", [float("nan"), float("inf")])
def test_c6_operator_acquisition_ceiling_refuses_nonfinite(
    invalid_limit: float,
) -> None:
    manager = CampaignManager(_setpoints())
    manager.overrides["C6"] = {"max_hours": invalid_limit}

    with pytest.raises(ValueError, match="C6.max_hours must be finite"):
        manager.check_endpoint(
            _melt(CampaignPhase.C6, 0, temperature_C=1150.0),
            _flux(),
            CondensationTrain(),
            BatchRecord(),
        )


def test_zero_runtime_max_hours_uses_configured_campaign_default():
    manager = CampaignManager(_setpoints())
    manager.overrides["C2A"] = {"max_hours": 0.0}
    melt = _melt(CampaignPhase.C2A, 0)

    assert (
        manager.check_endpoint(
            melt,
            _flux(99.0),
            CondensationTrain(),
            BatchRecord(),
        )
        is False
    )


def test_c5_low_current_endpoint_is_gated_on_final_rung():
    # The C5 cell dispatches at the stage voltage cap for EVERY ladder hold
    # (2026-07-06 rung fix), so at-cap + low-current no longer means "ladder
    # done" by itself. The endpoint's low-current signal must only count on
    # the FINAL declared rung; earlier rungs' depletion belongs to the
    # ladder-advance logic. SC-109: also requires a prior high-current arm.
    manager = CampaignManager(_setpoints())
    armed_record = BatchRecord(
        branch="two",
        snapshots=[
            HourSnapshot(
                campaign=CampaignPhase.C5,
                mre_voltage_V=1.6,
                mre_declared_rung_V=1.45,
                mre_current_A=20.0,
            )
        ],
    )
    unarmed_record = BatchRecord(branch="two")

    def melt_at_cap(low_hours: int) -> MeltState:
        return _melt(
            CampaignPhase.C5,
            10,
            voltage_V=1.6,
            current_A=4.0,
            low_current_hours=low_hours,
        )

    early_rung = melt_at_cap(3)
    early_rung.mre_c5_on_final_rung = False
    assert manager.check_endpoint(
        early_rung, _flux(), CondensationTrain(), armed_record
    ) is False

    final_rung = melt_at_cap(3)
    final_rung.mre_c5_on_final_rung = True
    final_rung.mre_declared_rung_V = 1.45
    assert manager.check_endpoint(
        final_rung, _flux(), CondensationTrain(), armed_record
    ) is True

    # Unarmed continuous low current on final rung still refuses soft complete.
    unarmed_final = melt_at_cap(3)
    unarmed_final.mre_c5_on_final_rung = True
    unarmed_final.mre_declared_rung_V = 1.45
    assert manager.check_endpoint(
        unarmed_final, _flux(), CondensationTrain(), unarmed_record
    ) is False

    earlier_rung_only = BatchRecord(
        branch="two",
        snapshots=[
            HourSnapshot(
                campaign=CampaignPhase.C5,
                mre_voltage_V=1.6,
                mre_declared_rung_V=0.75,
                mre_current_A=20.0,
            )
        ],
    )
    earlier_armed_final = melt_at_cap(3)
    earlier_armed_final.mre_c5_on_final_rung = True
    earlier_armed_final.mre_declared_rung_V = 1.45
    assert manager.check_endpoint(
        earlier_armed_final,
        _flux(),
        CondensationTrain(),
        earlier_rung_only,
    ) is False

    legacy = melt_at_cap(3)
    assert legacy.mre_c5_on_final_rung is None
    legacy.mre_declared_rung_V = 1.45
    assert manager.check_endpoint(
        legacy, _flux(), CondensationTrain(), armed_record
    ) is True

    complete = _melt(CampaignPhase.C5, 10, voltage_V=0.0, current_A=0.0)
    complete.mre_c5_ladder_complete = True
    assert manager.check_endpoint(
        complete, _flux(), CondensationTrain(), unarmed_record
    ) is True


def test_campaign_endpoint_caps_and_classes_are_materialized():
    campaigns = _setpoints()["campaigns"]

    assert campaigns["C0"]["max_hold_hr"] == 25
    assert campaigns["C0b_p_cleanup"]["max_hold_hr"] == 3
    assert campaigns["C2A_continuous"]["max_hold_hr"] == 30
    assert campaigns["C2A_staged"]["max_hold_hr"] == 9
    assert campaigns["C2B"]["max_hold_hr"] == 20
    assert campaigns["C3"]["max_hold_hr"]["C3_K"] == {
        "A_staged": 3,
        "A": 12,
        "default": 25,
    }
    assert campaigns["C3"]["max_hold_hr"]["C3_NA"] == {
        "A_staged": 3,
        "A": 18,
        "default": 35,
    }
    assert campaigns["C4"]["max_hold_hr"] == 20
    assert campaigns["C5"]["max_hold_hr"] == {
        "branch_two": 800,
        "branch_one": 800,
    }
    assert campaigns["mre_baseline"]["max_hold_hr"] == 120
    assert campaigns["C6"]["max_target_acquisition_hr"] == 120
    assert campaigns["C6"]["max_hold_hr"] == 20

    assert {
        key: campaigns[key]["termination_class"]
        for key in (
            "C0",
            "C0b_p_cleanup",
            "C2A_continuous",
            "C2A_staged",
            "C2B",
            "C3",
            "C4",
            "C5",
            "mre_baseline",
            "C6",
        )
    } == {
        "C0": "C",
        "C0b_p_cleanup": "C",
        "C2A_continuous": "C",
        "C2A_staged": "A",
        "C2B": "C",
        "C3": "A",
        "C4": "C",
        "C5": "A",
        "mre_baseline": "C",
        "C6": "A",
    }


# ---------------------------------------------------------------------------
# SC-109 regressions: soft completion requires affirmative signal arming
# ---------------------------------------------------------------------------


def test_sc109_c2a_soft_endpoint_refuses_unarmed_subthreshold_flux() -> None:
    """Fail-open input: continuous rate always below threshold after min_hold."""
    manager = CampaignManager(_setpoints())
    melt = _melt(CampaignPhase.C2A, 18)
    # OLD behaviour completed on absence of high flux; must stay incomplete.
    assert manager.check_endpoint(
        melt, _flux(0.0), CondensationTrain(), BatchRecord()
    ) is False
    assert manager.check_endpoint(
        melt, _flux(0.099), CondensationTrain(), BatchRecord()
    ) is False


def test_sc109_c2a_soft_endpoint_completes_only_after_flux_arm_then_decay() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[
            HourSnapshot(
                campaign=CampaignPhase.C2A,
                evap_flux=_flux(0.5),
            )
        ]
    )
    melt = _melt(CampaignPhase.C2A, 18)
    assert manager.check_endpoint(
        melt, _flux(0.05), CondensationTrain(), record
    ) is True


def test_c2a_soft_endpoint_holds_when_any_current_flux_channel_is_unresolved() -> None:
    manager = CampaignManager(_setpoints())
    vapour_overlay = {
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": "Na",
            "hour": 18,
            "reason": "channel_refused",
        }],
    }
    record = BatchRecord(
        snapshots=[HourSnapshot(campaign=CampaignPhase.C2A, evap_flux=_flux(0.5))]
    )

    assert manager.check_endpoint(
        _melt(CampaignPhase.C2A, 18),
        _flux(total_kg_hr=0.05, SiO=0.05),
        CondensationTrain(),
        record,
        vapour_overlay=vapour_overlay,
    ) is False


@pytest.mark.parametrize(
    ("reason", "expected"),
    (("missing_evidence", False), ("missing_channel_contract", True)),
    ids=("uncallable-activity-vetoes", "structural-contract-is-excluded"),
)
def test_c2a_vetoes_uncallable_activity_but_excludes_missing_contract(
    reason: str,
    expected: bool,
) -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[
            HourSnapshot(
                campaign=CampaignPhase.C2A,
                evap_flux=_flux(0.5),
            )
        ]
    )
    vapour_overlay = {
        "notices": [
            {
                "kind": "vapour_batch_unresolved",
                "species": "K",
                "hour": 18,
                "reason": reason,
            }
        ]
    }

    assert manager.check_endpoint(
        _melt(CampaignPhase.C2A, 18),
        _flux(total_kg_hr=0.05, K=0.05),
        CondensationTrain(),
        record,
        vapour_overlay=vapour_overlay,
    ) is expected


def test_sc109_c2b_soft_endpoint_refuses_missing_species_zero_rate() -> None:
    """Fail-open input: Fe key absent → rate defaults 0.0 after min_hold."""
    manager = CampaignManager(_setpoints())
    melt = _melt(CampaignPhase.C2B, 8)
    # species_kg_hr has no Fe → .get defaults 0.0 (the old fail-open path).
    assert manager.check_endpoint(
        melt, _flux(total_kg_hr=1.0, SiO=1.0), CondensationTrain(), BatchRecord()
    ) is False


def test_sc109_c2b_soft_endpoint_completes_only_after_fe_arm_then_decay() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[
            HourSnapshot(
                campaign=CampaignPhase.C2B,
                evap_flux=_flux(Fe=0.2),
            )
        ]
    )
    melt = _melt(CampaignPhase.C2B, 8)
    assert manager.check_endpoint(
        melt, _flux(Fe=0.01), CondensationTrain(), record
    ) is True


def test_c2b_armed_fe_endpoint_holds_when_fe_flux_is_unresolved() -> None:
    manager = CampaignManager(_setpoints())
    vapour_overlay = {
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": "Fe",
            "hour": 8,
            "reason": "channel_refused",
        }],
    }
    record = BatchRecord(
        snapshots=[HourSnapshot(campaign=CampaignPhase.C2B, evap_flux=_flux(Fe=0.2))]
    )

    assert manager.check_endpoint(
        _melt(CampaignPhase.C2B, 8),
        _flux(total_kg_hr=0.5, SiO=0.5),
        CondensationTrain(),
        record,
        vapour_overlay=vapour_overlay,
    ) is False


def test_sc109_mre_baseline_soft_endpoint_refuses_unarmed_low_current() -> None:
    manager = CampaignManager(_setpoints())
    melt = _melt(
        CampaignPhase.MRE_BASELINE,
        0,
        voltage_V=2.45,
        current_A=0.0,
        low_current_hours=10,
    )
    assert manager.check_endpoint(
        melt, _flux(), CondensationTrain(), BatchRecord()
    ) is False


def test_sc109_mre_baseline_soft_endpoint_completes_after_peak_then_decay() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[
            HourSnapshot(
                campaign=CampaignPhase.MRE_BASELINE,
                mre_voltage_V=2.45,
                mre_current_A=50.0,
            )
        ]
    )
    melt = _melt(
        CampaignPhase.MRE_BASELINE,
        0,
        voltage_V=2.45,
        current_A=1.0,
        low_current_hours=2,
    )
    assert manager.check_endpoint(
        melt, _flux(), CondensationTrain(), record
    ) is True


def test_sc109_mre_baseline_earlier_rung_arm_does_not_authorize_terminal_decay() -> None:
    manager = CampaignManager(_setpoints())
    earlier_rung_only = BatchRecord(
        snapshots=[
            HourSnapshot(
                campaign=CampaignPhase.MRE_BASELINE,
                mre_voltage_V=1.5,
                mre_current_A=50.0,
            )
        ]
    )
    melt = _melt(
        CampaignPhase.MRE_BASELINE,
        0,
        voltage_V=2.45,
        current_A=1.0,
        low_current_hours=2,
    )

    assert manager.check_endpoint(
        melt,
        _flux(),
        CondensationTrain(),
        earlier_rung_only,
    ) is False


def test_c4_permanent_transport_hold_ends_on_time_cap() -> None:
    """A permanent transport hold must cap and advance, not spin.

    The opportunity clock excludes hold hours, so without a bound a
    zero-capacity / regenerating-holdup plant never terminates C4. The
    held-hours wall caps when wall − opportunity ≥ acquisition_limit +
    process_limit (setpoint-sourced budgets; finite drains stay under it —
    the honest CI Pref_GF path holds ~50-90 h against a 100 h budget).
    """
    setpoints = _setpoints()
    setpoints["campaigns"]["C4"]["max_target_acquisition_hr"] = 3.0
    setpoints["campaigns"]["C4"]["max_process_wall_clock_hr"] = 2.0
    manager = CampaignManager(setpoints)
    throttle = {
        "binding_cause": "controlled_o2_no_equipment",
        "saturation_pct": 5000.0,
        "nominal_ramp_rate_C_hr": 10.0,
        "actual_ramp_rate_C_hr": 0.0,
        "throttle_reason": (
            "equipment incompatibility [controlled_o2_no_equipment] "
            "saturated (5000%)"
        ),
    }
    hold_snap = HourSnapshot(
        campaign=CampaignPhase.C4,
        temperature_C=1150.0,
        evap_flux=_flux(Mg=0.0),
        nominal_ramp_rate_C_hr=10.0,
        actual_ramp_rate_C_hr=0.0,
        throttle_reason=throttle["throttle_reason"],
    )
    # Completed hour 4 (campaign hour 3) < 3+2 budget: no stop yet
    # (opportunity stays 0; held hours = completed hours here).
    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 3, temperature_C=1150.0),
        _flux(Mg=0.0),
        CondensationTrain(),
        BatchRecord(snapshots=[hold_snap] * 3),
        transport_state=throttle,
        atom_ledger=_c4_ledger(),
    ) is False
    # Completed hour 5 (campaign hour 4) >= 3+2: time cap.
    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 4, temperature_C=1150.0),
        _flux(Mg=0.0),
        CondensationTrain(),
        BatchRecord(snapshots=[hold_snap] * 4),
        transport_state=throttle,
        atom_ledger=_c4_ledger(),
    ) is True
    assert manager.last_c4_termination["outcome"] == (
        "c4_preheat_wall_clock_exhausted"
    )
    assert manager.last_c4_termination["stop_reason"] == "time_cap"
    assert manager.last_c4_termination["acquisition_opportunity_hr"] == 0.0
    assert manager.last_c4_termination["residual_melt"]["flag"] == "time_cap"
    assert manager.last_campaign_stop == {
        "stop_reason": "time_cap",
        "detail": "c4_preheat_wall_clock_exhausted",
    }


def test_c6_at_hold_target_none_is_not_at_hold() -> None:
    assert CampaignManager.c6_at_hold_target(None, 1400.0) is False


@pytest.mark.parametrize(
    "hold_target_C, temperature_C",
    [("bad", 1400.0), (1400.0, "bad"), (object(), 1400.0)],
)
def test_c6_nonnumeric_hold_comparison_is_typed_refusal(
    hold_target_C: object,
    temperature_C: object,
) -> None:
    with pytest.raises(CampaignHoldTargetRefusal, match="c6_hold_target_nonfinite"):
        CampaignManager.c6_at_hold_target(hold_target_C, temperature_C)


def _assert_depletion_signal_refused(exc: CampaignEndpointRefusal, name: str) -> None:
    assert exc.reason == CAMPAIGN_DEPLETION_SIGNAL_INVALID_REFUSAL_REASON
    assert exc.diagnostic["signal"] == name


def test_c2a_armed_negative_rate_is_typed_refusal_not_depletion() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[HourSnapshot(campaign=CampaignPhase.C2A, evap_flux=_flux(0.5))]
    )
    with pytest.raises(CampaignEndpointRefusal) as refusal:
        manager.check_endpoint(
            _melt(CampaignPhase.C2A, 18),
            _flux(-1.0),
            CondensationTrain(),
            record,
        )
    _assert_depletion_signal_refused(refusal.value, "C2A.total_kg_hr")


def test_c2a_armed_zero_rate_still_depletes() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[HourSnapshot(campaign=CampaignPhase.C2A, evap_flux=_flux(0.5))]
    )
    assert manager.check_endpoint(
        _melt(CampaignPhase.C2A, 18),
        _flux(0.0),
        CondensationTrain(),
        record,
    ) is True


@pytest.mark.parametrize("bad_rate", [float("nan"), float("inf"), float("-inf")])
def test_c2a_armed_nonfinite_rate_is_typed_refusal(bad_rate: float) -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[HourSnapshot(campaign=CampaignPhase.C2A, evap_flux=_flux(0.5))]
    )
    with pytest.raises(CampaignEndpointRefusal) as refusal:
        manager.check_endpoint(
            _melt(CampaignPhase.C2A, 18),
            _flux(bad_rate),
            CondensationTrain(),
            record,
        )
    _assert_depletion_signal_refused(refusal.value, "C2A.total_kg_hr")


def test_c2a_unarmed_negative_rate_does_not_soft_complete() -> None:
    manager = CampaignManager(_setpoints())
    assert manager.check_endpoint(
        _melt(CampaignPhase.C2A, 18),
        _flux(-1.0),
        CondensationTrain(),
        BatchRecord(),
    ) is False


def test_c2b_armed_negative_fe_rate_is_typed_refusal_not_depletion() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[HourSnapshot(campaign=CampaignPhase.C2B, evap_flux=_flux(Fe=0.2))]
    )
    with pytest.raises(CampaignEndpointRefusal) as refusal:
        manager.check_endpoint(
            _melt(CampaignPhase.C2B, 8),
            _flux(Fe=-1.0),
            CondensationTrain(),
            record,
        )
    _assert_depletion_signal_refused(refusal.value, "C2B.Fe_kg_hr")


def test_c4_armed_negative_mg_rate_is_typed_refusal_not_depletion() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[
            _c4_snapshot(temperature_C=1580.0, mg_rate=1.0) for _ in range(5)
        ]
    )
    with pytest.raises(CampaignEndpointRefusal) as refusal:
        manager.check_endpoint(
            _melt(CampaignPhase.C4, 5, temperature_C=1580.0),
            _flux(Mg=-1.0),
            CondensationTrain(),
            record,
            atom_ledger=_c4_ledger(),
        )
    _assert_depletion_signal_refused(refusal.value, "C4.Mg_kg_hr")


def test_c4_armed_zero_mg_rate_still_depletes() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        snapshots=[
            _c4_snapshot(temperature_C=1580.0, mg_rate=1.0) for _ in range(5)
        ]
    )
    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 5, temperature_C=1580.0),
        _flux(Mg=0.0),
        CondensationTrain(),
        record,
        atom_ledger=_c4_ledger(),
    ) is True
    assert manager.last_c4_termination["outcome"] == "mg_signal_depleted"
    assert manager.last_c4_termination["stop_reason"] == "mg_signal_depleted"


def test_c4_armed_mg_endpoint_holds_when_mg_flux_is_unresolved() -> None:
    manager = CampaignManager(_setpoints())
    vapour_overlay = {
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": "Mg",
            "hour": 5,
            "reason": "channel_refused",
        }],
    }
    record = BatchRecord(
        snapshots=[
            _c4_snapshot(temperature_C=1580.0, mg_rate=1.0)
            for _ in range(5)
        ]
    )

    assert manager.check_endpoint(
        _melt(CampaignPhase.C4, 5, temperature_C=1580.0),
        _flux(total_kg_hr=0.5, SiO=0.5),
        CondensationTrain(),
        record,
        atom_ledger=_c4_ledger(),
        vapour_overlay=vapour_overlay,
    ) is False
    assert manager.last_c4_termination is None


@pytest.mark.parametrize(
    ("campaign", "depletion_mode"),
    [
        (CampaignPhase.C2A, None),
        (CampaignPhase.C2A_STAGED, "log_slope"),
        (CampaignPhase.C2A_STAGED, "legacy_decay"),
        (CampaignPhase.C2B, None),
        (CampaignPhase.C4, None),
    ],
)
def test_core_endpoint_passes_unavailable_vapour_overlay(
    campaign: CampaignPhase,
    depletion_mode: str | None,
) -> None:
    """The simulator-owned current-hour overlay reaches endpoint policy."""
    setpoints = _setpoints()
    if campaign == CampaignPhase.C2A_STAGED:
        staged = setpoints["campaigns"]["C2A_staged"]
        staged["max_hold_hr"] = 10
        staged["depletion_flux_decay_fraction"] = (
            0.5 if depletion_mode == "legacy_decay" else 0.0
        )
        staged["stages"] = [{
            "name": "alkali_early_fe",
            "duration_h": 10,
            "target_C": 1250,
            "ramp_rate_C_per_hr": 600,
            "depletion_log_slope_epsilon_per_hr": (
                0.01 if depletion_mode == "log_slope" else 0.0
            ),
            "endpoint": {"flux_decay_species": ["Na"], "min_hold_h": 1},
        }]
    manager = CampaignManager(setpoints)
    if campaign == CampaignPhase.C2A:
        melt = _melt(campaign, 18)
        record = BatchRecord(snapshots=[
            HourSnapshot(campaign=campaign, evap_flux=_flux(0.5))
        ])
        unavailable_species = "Na"
        current_flux = _flux(total_kg_hr=0.05, SiO=0.05)
        atom_ledger = None
    elif campaign == CampaignPhase.C2A_STAGED:
        melt = _melt(campaign, 0, temperature_C=1250.0)
        manager._c2a_staged_cumulative_yield_mol_by_species = {"Na": 1.0}
        manager._c2a_staged_peak_flux_by_species = {"Na": 1.0}
        record = BatchRecord()
        unavailable_species = "Na"
        current_flux = _flux(total_kg_hr=1.0, K=1.0)
        atom_ledger = None
    elif campaign == CampaignPhase.C2B:
        melt = _melt(campaign, 8)
        record = BatchRecord(snapshots=[
            HourSnapshot(campaign=campaign, evap_flux=_flux(Fe=0.2))
        ])
        unavailable_species = "Fe"
        current_flux = _flux(total_kg_hr=0.5, SiO=0.5)
        atom_ledger = None
    else:
        melt = _melt(campaign, 5, temperature_C=1580.0)
        record = BatchRecord(snapshots=[
            _c4_snapshot(temperature_C=1580.0, mg_rate=1.0)
            for _ in range(5)
        ])
        unavailable_species = "Mg"
        current_flux = _flux(total_kg_hr=0.5, SiO=0.5)
        atom_ledger = _c4_ledger()
    sim = object.__new__(PyrolysisSimulator)
    sim.campaign_mgr = manager
    sim.melt = melt
    sim.train = CondensationTrain()
    sim.record = record
    sim.atom_ledger = atom_ledger
    sim.overhead = SimpleNamespace()
    sim._last_vapour_batch_flux_overlay = {
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": unavailable_species,
            "hour": melt.hour,
            "reason": "channel_refused",
        }],
    }

    assert sim._check_campaign_endpoint(current_flux) is False


def test_c5_armed_negative_current_is_typed_refusal_not_depletion() -> None:
    manager = CampaignManager(_setpoints())
    record = BatchRecord(
        branch="two",
        snapshots=[
            HourSnapshot(
                campaign=CampaignPhase.C5,
                mre_voltage_V=1.6,
                mre_declared_rung_V=1.45,
                mre_current_A=20.0,
            )
        ],
    )
    melt = _melt(
        CampaignPhase.C5,
        10,
        voltage_V=1.6,
        current_A=-1.0,
        low_current_hours=0,
    )
    melt.mre_c5_on_final_rung = True
    melt.mre_declared_rung_V = 1.45
    with pytest.raises(CampaignEndpointRefusal) as refusal:
        manager.check_endpoint(melt, _flux(), CondensationTrain(), record)
    _assert_depletion_signal_refused(refusal.value, "C5.mre_current_A")
