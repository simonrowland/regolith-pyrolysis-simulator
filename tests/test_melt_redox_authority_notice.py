from __future__ import annotations

import copy

import pytest

from simulator.fe_redox import RedoxState
from simulator.melt_backend.magemin import MAGEMinDomainIdentity
from simulator.oxygen_buffers import FE_FEO_BUFFER_STANDARD
from tests.test_sso_r_r20_state import _make_sim


def _d497_case(monkeypatch, *, current_sio2, held=True, held_redox_state=None):
    sim = _make_sim()
    sim.melt.temperature_C = 1400.0
    current_redox_state = RedoxState.absolute(
        sim._current_melt_redox_fO2_log(),
    )
    held_composition = {'SiO2': 31.0, 'FeO': 55.0, 'Fe2O3': 14.0}
    current_composition = {
        'SiO2': current_sio2,
        'FeO': 55.0,
        'Fe2O3': 14.0,
    }
    sim.melt.composition_wt_pct = lambda: dict(current_composition)
    sim._liquid_fraction_provider = 'magemin'
    sim._freeze_gate_current_magemin_domain_identity = (
        MAGEMinDomainIdentity(
            'extrapolated', 'clear', (30.0, 80.0), None,
        )
    )
    held_curve = {
        'source': 'gate_liquid_fraction:magemin',
        'solidus_T_C': 1200.0,
        'liquidus_T_C': 1300.0,
        'path': ((1200.0, 0.0), (1300.0, 1.0)),
    }
    sim._freeze_gate_last_good_curve = (
        {
            'provider': 'magemin',
            'realized_provider': 'magemin',
            'curve': held_curve,
            'composition_wt_pct': held_composition,
            'redox_state_identity': (
                current_redox_state
                if held_redox_state is None
                else held_redox_state
            ),
            'magemin_domain_identity': MAGEMinDomainIdentity(
                'in_band', 'clear', None, None,
            ),
        }
        if held
        else None
    )
    floor_curve = {
        'source': 'kress91_liquid_calibration_floor',
        'solidus_T_C': 1200.0,
        'liquidus_T_C': 1200.000001,
        'path': ((1200.0, 0.0), (1200.000001, 1.0)),
        'gate_provider_refusal': {
            'qualification': 'out_of_domain_kress91_floor_prediction',
            'reason': 'silicate_window',
        },
    }
    monkeypatch.setattr(
        sim,
        '_resolved_melt_redox_gate_authority',
        lambda authority: authority,
    )
    return sim, floor_curve, held_composition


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


def test_missing_fe_gate_curve_clears_stale_regime_diagnostic() -> None:
    sim = _make_sim()
    sim._last_melt_regime_diagnostic = {
        'status': 'liquidus_unavailable_domain_refusal',
        'liquidus_authority_notice': {'reason': 'stale'},
    }
    sim._resolved_melt_redox_gate_authority = lambda _authority: None

    assert not sim._fe_redox_respeciation_has_liquid_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=None,
    )
    assert sim._last_melt_regime_diagnostic == {}


def test_d497_uses_held_curve_with_flag_and_runs_respeciation(monkeypatch) -> None:
    sim, floor_curve, held_composition = _d497_case(
        monkeypatch,
        current_sio2=28.5,
    )
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 1000.0},
        source='fund d-497 respeciation test',
        material_origin='feedstock',
    )
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -2.1
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    sim._freeze_gate_last_good_curve['redox_state_identity'] = (
        RedoxState.absolute(sim._current_melt_redox_fO2_log())
    )
    before = len(sim.atom_ledger.transitions)

    result = sim._apply_fe_redox_respeciation(gate_authority=floor_curve)

    assert len(sim.atom_ledger.transitions) > before
    assert result['gate_authority']['source'] == 'gate_liquid_fraction:magemin'
    notice = result['liquidus_authority_notice']
    assert notice['type'] == 'held_curve_silica_edge_extrapolation'
    assert notice['authority'] == 'extrapolated'
    assert notice['held_curve_evaluation_composition_wt_pct'] == held_composition
    assert notice['current_sio2_wt_pct'] == 28.5
    assert notice['certified_band_sio2_wt_pct'] == (30.0, 80.0)
    assert notice['distance_outside_band_wt_pct'] == pytest.approx(1.5)
    assert notice['window_is_certified'] is False
    assert sim._fe_redox_respeciation_diagnostics_this_hr[-1][
        'liquidus_authority_notice'
    ] == notice


def test_d497_withholds_held_curve_below_five_wt_pct_edge_window(
    monkeypatch,
) -> None:
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=24.9,
    )

    assert not sim._fe_redox_respeciation_has_liquid_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=floor_curve,
    )
    notice = sim._last_melt_regime_diagnostic['liquidus_authority_notice']
    assert notice['type'] == 'no_admissible_liquidus_authority'
    assert notice['held_curve_rejection'] == 'identity_mismatch'


def test_d497_withholds_held_curve_when_redox_identity_changes(
    monkeypatch,
) -> None:
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.0,
        held_redox_state=RedoxState.buffer_offset(
            FE_FEO_BUFFER_STANDARD,
            0.2,
        ),
    )

    assert not sim._fe_redox_respeciation_has_liquid_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=floor_curve,
    )
    notice = sim._last_melt_regime_diagnostic['liquidus_authority_notice']
    assert notice['type'] == 'no_admissible_liquidus_authority'
    assert notice['held_curve_rejection'] == 'identity_mismatch'


def test_d497_without_held_curve_keeps_d496_null_action(monkeypatch) -> None:
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.0,
        held=False,
    )

    assert not sim._fe_redox_respeciation_has_liquid_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=floor_curve,
    )
    notice = sim._last_melt_regime_diagnostic['liquidus_authority_notice']
    assert notice['type'] == 'no_admissible_liquidus_authority'
    assert notice['held_curve_rejection'] == 'no_matching_held_curve'
