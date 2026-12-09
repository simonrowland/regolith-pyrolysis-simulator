from __future__ import annotations

import copy

import pytest

from simulator.fe_redox import RedoxState
from simulator.melt_backend.magemin import MAGEMinDomainIdentity
from simulator.oxygen_buffers import FE_FEO_BUFFER_STANDARD
from tests.test_sso_r_r20_state import _make_sim


def _d497_case(
    monkeypatch,
    *,
    current_sio2,
    held=True,
    held_redox_state=None,
    current_redox_state=None,
):
    sim = _make_sim()
    sim.melt.temperature_C = 1400.0
    current_redox_state = current_redox_state or RedoxState.absolute(
        sim._current_melt_redox_fO2_log()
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
        'redox_state_identity': current_redox_state,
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
        'redox_state_identity': current_redox_state,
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


@pytest.mark.parametrize('held_log_fO2', [-2.04, -1.95])
def test_absolute_fo2_change_within_uncertified_window_uses_held_curve(
    monkeypatch,
    held_log_fO2,
) -> None:
    current = RedoxState.absolute(-2.00)
    held = RedoxState.absolute(held_log_fO2)
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.5,
        current_redox_state=current,
        held_redox_state=held,
    )
    authority = {
        **floor_curve,
        'verdict_identity': MAGEMinDomainIdentity(
            'extrapolated', 'clear', (30.0, 80.0), None,
        ),
        'redox_state_identity': current,
    }

    assert sim._fe_redox_respeciation_has_liquid_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=authority,
    )
    notice = sim._last_melt_regime_diagnostic['liquidus_authority_notice']
    assert sim._last_melt_regime_diagnostic[
        'liquidus_authority_notice'
    ]['type'] == 'held_curve_silica_edge_extrapolation'
    assert notice['uncertified_default_absolute_redox_window_log10'] == 0.05


def test_absolute_fo2_far_change_withholds_held_curve(monkeypatch) -> None:
    current = RedoxState.absolute(-2.0)
    held = RedoxState.absolute(-8.0)
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.5,
        current_redox_state=current,
        held_redox_state=held,
    )
    authority = {
        **floor_curve,
        'verdict_identity': MAGEMinDomainIdentity(
            'extrapolated', 'clear', (30.0, 80.0), None,
        ),
        'redox_state_identity': current,
    }

    transitions_before = len(sim.atom_ledger.transitions)
    result = sim._apply_fe_redox_respeciation(gate_authority=authority)

    assert len(sim.atom_ledger.transitions) == transitions_before
    notice = result['liquidus_authority_notice']
    assert notice['type'] == 'no_admissible_liquidus_authority'
    assert notice['status'] == 'action_withheld'


def test_mixed_redox_identity_kinds_withhold_held_curve(monkeypatch) -> None:
    current = RedoxState.absolute(-2.0)
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.5,
        current_redox_state=current,
        held_redox_state=RedoxState.buffer_offset(
            FE_FEO_BUFFER_STANDARD, 0.0,
        ),
    )
    authority = {
        **floor_curve,
        'verdict_identity': MAGEMinDomainIdentity(
            'extrapolated', 'clear', (30.0, 80.0), None,
        ),
        'redox_state_identity': current,
    }

    transitions_before = len(sim.atom_ledger.transitions)
    result = sim._apply_fe_redox_respeciation(gate_authority=authority)

    assert len(sim.atom_ledger.transitions) == transitions_before
    notice = result['liquidus_authority_notice']
    assert notice['type'] == 'no_admissible_liquidus_authority'
    assert notice['status'] == 'action_withheld'


def test_unchanged_buffer_relative_redox_admits_silica_edge(monkeypatch) -> None:
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.1)
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.5,
        current_redox_state=state,
        held_redox_state=state,
    )
    authority = {
        **floor_curve,
        'verdict_identity': MAGEMinDomainIdentity(
            'extrapolated', 'clear', (30.0, 80.0), None,
        ),
        'redox_state_identity': state,
    }

    assert sim._fe_redox_respeciation_has_liquid_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=authority,
    )
    assert sim._last_melt_regime_diagnostic[
        'liquidus_authority_notice'
    ]['type'] == 'held_curve_silica_edge_extrapolation'


def test_d497_matches_h139_domain_identity_as_one_silica_component(
    monkeypatch,
) -> None:
    state = RedoxState.absolute(-2.0)
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.5,
        current_redox_state=state,
        held_redox_state=state,
    )
    held_identity = MAGEMinDomainIdentity(
        'in_band', 'clear', None, None,
    )
    current_identity = MAGEMinDomainIdentity(
        'extrapolated', 'clear', (30.0, 80.0), None,
    )
    sim._freeze_gate_last_good_curve['magemin_domain_identity'] = held_identity
    authority = {
        **floor_curve,
        'verdict_identity': current_identity,
        'redox_state_identity': state,
    }

    selected, is_liquid = sim._resolve_fe_redox_respeciation_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=authority,
    )

    assert selected['source'] == 'gate_liquid_fraction:magemin'
    assert is_liquid is True
    assert sim._last_melt_regime_diagnostic[
        'liquidus_authority_notice'
    ]['type'] == 'held_curve_silica_edge_extrapolation'


@pytest.mark.parametrize(
    'changed_field',
    ('projection_threshold_verdict', 'refusal_reason'),
)
def test_d497_rejects_non_silica_domain_identity_changes(
    monkeypatch,
    changed_field,
) -> None:
    state = RedoxState.absolute(-2.0)
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.5,
        current_redox_state=state,
        held_redox_state=state,
    )
    held_identity = MAGEMinDomainIdentity(
        'in_band', 'clear', None, None,
    )
    current_identity = MAGEMinDomainIdentity(
        'extrapolated',
        'refused' if changed_field == 'projection_threshold_verdict' else 'clear',
        (30.0, 80.0),
        'silica_domain' if changed_field == 'refusal_reason' else None,
    )
    sim._freeze_gate_last_good_curve['magemin_domain_identity'] = held_identity
    authority = {
        **floor_curve,
        'verdict_identity': current_identity,
        'redox_state_identity': state,
    }

    assert sim._d497_held_curve_silica_edge_extrapolation(authority) is None


def test_missing_runtime_redox_identity_stays_unknown(monkeypatch) -> None:
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.5,
    )
    floor_curve.pop('redox_state_identity')

    assert sim._melt_redox_state_identity_for_gate(floor_curve) is None


def test_r42_fe_authority_uses_instance_liquid_predicate(monkeypatch) -> None:
    sim, floor_curve, _ = _d497_case(
        monkeypatch,
        current_sio2=28.5,
    )
    calls = []

    def instance_predicate(T_K, *, gate_authority):
        calls.append((T_K, gate_authority))
        return True

    monkeypatch.setattr(
        sim,
        '_melt_redox_temperature_shift_is_liquid',
        instance_predicate,
    )

    selected, is_liquid = sim._resolve_fe_redox_respeciation_authority(
        sim.melt.temperature_C + 273.15,
        gate_authority=floor_curve,
    )

    assert is_liquid is True
    assert selected['source'] == 'gate_liquid_fraction:magemin'
    assert len(calls) == 1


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
    current_redox_state = RedoxState.absolute(
        sim._current_melt_redox_fO2_log()
    )
    sim._freeze_gate_last_good_curve['redox_state_identity'] = (
        current_redox_state
    )
    floor_curve['redox_state_identity'] = current_redox_state
    owner_calls = []
    real_owner = sim._resolve_fe_redox_respeciation_authority

    def record_owner_call(T_K, **kwargs):
        owner_calls.append((T_K, kwargs.get('gate_authority')))
        return real_owner(T_K, **kwargs)

    monkeypatch.setattr(
        sim,
        '_resolve_fe_redox_respeciation_authority',
        record_owner_call,
    )
    before = len(sim.atom_ledger.transitions)

    result = sim._apply_fe_redox_respeciation(gate_authority=floor_curve)

    assert len(owner_calls) == 1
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


def test_h139_real_gate_failure_uses_shared_d497_identity_decision(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from simulator.chemistry.kernel import ChemistryIntent

    sim = _make_sim()
    sim.melt.temperature_C = 1400.0
    held_domain = {
        'silica_verdict': 'in_band',
        'certified_band': None,
        'projection_threshold_verdict': 'clear',
        'refusal_reason': None,
    }
    current_domain = {
        'silica_verdict': 'extrapolated',
        'certified_band': (30.0, 80.0),
        'projection_threshold_verdict': 'clear',
        'refusal_reason': None,
    }
    held_identity = MAGEMinDomainIdentity(**held_domain)
    current_identity = MAGEMinDomainIdentity(**current_domain)
    current_composition = {
        'SiO2': 28.510233177914213,
        'FeO': 55.0,
        'Fe2O3': 14.0,
    }
    held_composition = {'SiO2': 31.0, 'FeO': 55.0, 'Fe2O3': 14.0}
    current_redox = RedoxState.absolute(-2.0)
    held_redox = RedoxState.absolute(-2.0002451172401443)
    sim.melt.composition_wt_pct = lambda: dict(current_composition)
    sim._current_melt_redox_fO2_log = lambda: -2.0
    sim._liquid_fraction_provider = 'magemin'
    sim._freeze_gate_current_magemin_domain_identity = current_identity
    sim._freeze_gate_last_good_curve = {
        'provider': 'magemin',
        'realized_provider': 'magemin',
        'curve': {
            'source': 'gate_liquid_fraction:magemin',
            'solidus_T_C': 1200.0,
            'liquidus_T_C': 1300.0,
            'path': ((1200.0, 0.0), (1300.0, 1.0)),
        },
        'computed_hour': 138,
        'composition_wt_pct': held_composition,
        'redox_state_identity': held_redox,
        'magemin_domain_identity': held_identity,
    }
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo = {}
    sim._freeze_gate_shared_curve_cache = None
    sim._freeze_gate_held_curve_record = None
    sim._freeze_gate_curve_in_progress = False
    sim._pt0_store = lambda: None
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 1000.0},
        source='fund h139 d-497 gate-failure test',
        material_origin='feedstock',
    )
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -2.1
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    sim._fe_redox_respeciation_diagnostics_this_hr = []

    def current_domain_key(**_kwargs):
        sim._freeze_gate_current_magemin_domain_identity = current_identity
        return ('h139',), None

    monkeypatch.setattr(
        sim, '_freeze_gate_cache_key_and_domain', current_domain_key
    )
    monkeypatch.setattr(
        sim, '_register_freeze_gate_liquid_fraction_providers', lambda: None
    )
    gate_dispatches = []

    def fail_real_gate_dispatch(intent, **_kwargs):
        gate_dispatches.append(intent)
        return SimpleNamespace(
            status='not_converged',
            diagnostic={
                'backend_status_reason': 'engine_not_converged',
                'magemin_sourced': True,
                'gate_provider_step_down': {
                    'failed_providers': [{'provider': 'magemin'}],
                },
            },
            warnings=(),
        )

    monkeypatch.setattr(sim, '_dispatch_only', fail_real_gate_dispatch)
    curve = sim._melt_redox_liquidus_gate_curve(redox_state=current_redox)

    assert gate_dispatches == [ChemistryIntent.GATE_LIQUID_FRACTION]
    assert curve['source'] == 'gate_liquid_fraction:magemin'
    assert curve['gate_provider_refusal']['qualification'] == (
        'd497_held_curve_silica_edge'
    )
    assert 'redox_state_identity' not in curve
    transitions_before = len(sim.atom_ledger.transitions)
    result = sim._apply_fe_redox_respeciation(gate_authority=curve)

    assert len(sim.atom_ledger.transitions) > transitions_before
    assert result['gate_authority']['source'] == 'gate_liquid_fraction:magemin'
    notice = result['liquidus_authority_notice']
    assert notice['type'] == 'held_curve_silica_edge_extrapolation'
    assert notice['current_magemin_identity'] == current_domain
    assert notice['held_magemin_identity'] == held_domain
    assert notice['current_redox_state_identity'] == {
        'kind': 'absolute', 'log_fO2': -2.0,
        'buffer': None, 'delta_log10': None,
    }
    assert notice['held_redox_state_identity'] == {
        'kind': 'absolute', 'log_fO2': -2.0002451172401443,
        'buffer': None, 'delta_log10': None,
    }
    assert notice['current_sio2_wt_pct'] == current_composition['SiO2']
    assert notice['distance_outside_band_wt_pct'] == pytest.approx(
        30.0 - current_composition['SiO2']
    )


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
