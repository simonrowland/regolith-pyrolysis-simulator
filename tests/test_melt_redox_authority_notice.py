from __future__ import annotations

import copy

import pytest

from simulator.fe_redox import RedoxState
from simulator.melt_backend.magemin import MAGEMinDomainIdentity
from tests.test_sso_r_r20_state import _make_sim


def test_changed_magemin_identity_withholds_respeciation_but_keeps_evaporation_floor(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1400.0
    current_redox_state = RedoxState.absolute(
        sim._current_melt_redox_fO2_log(),
    )
    held_redox_state = RedoxState.absolute(
        float(current_redox_state.log_fO2) + 0.1,
    )
    held_identity = MAGEMinDomainIdentity(
        'in_band', 'clear', (0.0, 20.0), None,
    )
    current_identity = MAGEMinDomainIdentity(
        'refused', 'refused', None, 'silica_domain',
    )
    sim._freeze_gate_last_good_curve = {
        'curve': {'source': 'gate_liquid_fraction:magemin'},
        'magemin_domain_identity': held_identity,
        'redox_state_identity': held_redox_state,
    }
    sim._freeze_gate_current_magemin_domain_identity = current_identity
    sim._liquid_fraction_provider = 'magemin'
    floor_curve = {
        'source': 'kress91_liquid_calibration_floor',
        'solidus_T_C': 1200.0,
        'liquidus_T_C': 1200.000001,
        'path': ((1200.0, 0.0), (1200.000001, 1.0)),
        'gate_provider_refusal': {
            'qualification': None,
            'reason': 'MAGEMin silica domain refusal',
        },
    }
    monkeypatch.setattr(
        sim,
        '_resolved_melt_redox_gate_authority',
        lambda authority: authority,
    )

    before_ledger = copy.deepcopy(sim.atom_ledger.mol_by_account())
    before_transitions = len(sim.atom_ledger.transitions)
    sim._fe_redox_respeciation_diagnostics_this_hr = []
    result = sim._apply_fe_redox_respeciation(gate_authority=floor_curve)

    assert result['respeciation_status'] == (
        'withheld_no_admissible_liquidus_authority'
    )
    assert len(sim.atom_ledger.transitions) == before_transitions
    assert sim.atom_ledger.mol_by_account() == before_ledger
    notice = result['liquidus_authority_notice']
    assert sim._fe_redox_respeciation_diagnostics_this_hr[-1][
        'liquidus_authority_notice'
    ] == notice
    assert notice['type'] == 'no_admissible_liquidus_authority'
    assert notice['status'] == 'action_withheld'
    assert notice['reason'] == 'no_admissible_liquidus_authority'
    assert notice['held_curve_rejection'] == 'identity_mismatch'
    assert notice['kress_floor_rejection'] == 'out_of_domain'
    assert notice['current_magemin_identity']['silica_verdict'] == 'refused'
    assert notice['held_magemin_identity']['silica_verdict'] == 'in_band'
    assert notice['current_redox_state_identity']['kind'] == 'absolute'
    assert notice['held_redox_state_identity']['kind'] == 'absolute'
    assert notice['current_redox_state_identity']['log_fO2'] == (
        current_redox_state.log_fO2
    )
    assert notice['held_redox_state_identity']['log_fO2'] == (
        held_redox_state.log_fO2
    )
    assert 'does not assert' in notice['message']
    assert notice['composition_wt_pct'] == sim.melt.composition_wt_pct()

    assert sim._freeze_gate_liquid_fraction_factor(
        gate_authority=floor_curve,
    ) == pytest.approx(1.0)
    assert sim._last_freeze_gate_diagnostic['source'] == (
        'kress91_liquid_calibration_floor'
    )


def test_absolute_fo2_change_is_not_a_held_curve_identity_mismatch(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1400.0
    current_redox_state = RedoxState.absolute(
        sim._current_melt_redox_fO2_log(),
    )
    held_redox_state = RedoxState.absolute(
        float(current_redox_state.log_fO2) + 0.1,
    )
    identity = MAGEMinDomainIdentity(
        'in_band', 'clear', (0.0, 20.0), None,
    )
    sim._freeze_gate_last_good_curve = {
        'curve': {'source': 'gate_liquid_fraction:magemin'},
        'magemin_domain_identity': identity,
        'redox_state_identity': held_redox_state,
    }
    sim._freeze_gate_current_magemin_domain_identity = identity
    floor_curve = {
        'source': 'kress91_liquid_calibration_floor',
        'solidus_T_C': 1200.0,
        'liquidus_T_C': 1200.000001,
        'path': ((1200.0, 0.0), (1200.000001, 1.0)),
        'gate_provider_refusal': {
            'qualification': None,
            'reason': 'no current liquidus record',
        },
    }
    monkeypatch.setattr(
        sim,
        '_resolved_melt_redox_gate_authority',
        lambda authority: authority,
    )

    notice = sim._no_admissible_liquidus_authority_notice(
        floor_curve,
        sim.melt.temperature_C + 273.15,
    )
    assert notice['held_curve_rejection'] == 'no_matching_held_curve'
    assert notice['current_redox_state_identity']['kind'] == 'absolute'
    assert notice['held_redox_state_identity']['kind'] == 'absolute'
    assert sim._fe_redox_respeciation_has_liquid_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=floor_curve,
    )
