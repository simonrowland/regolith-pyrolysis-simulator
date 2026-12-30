"""Production-path regressions for liquid-FeO domain qualification."""

from __future__ import annotations

import pytest

from simulator import engine_binding_admission as admission_module
from simulator import fe_redox as fe_redox_module
from simulator.accounting.formulas import resolve_species_formula
from simulator.accounting.ledger import AtomLedger
from simulator.physical_constants import (
    CELSIUS_TO_KELVIN_OFFSET,
    MBAR_PER_BAR,
)
from tests.chemistry.test_evaporation_freeze_gate import (
    _CLEANED_MELT_ACCOUNT,
    _build_freeze_gate_sim,
    _install_magemin_subprocess_gate,
    _lunar_composition_projected_diagnostic,
)
from simulator.evaporation import _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE

_BASE_A_FEO = {
    'no_pin_extrapolated': 0.2317151957262008,
    'failed_same_hour_pin_refresh': 0.2262023838309322,
    'stale_lookup_then_extrapolated': 0.2317151957262008,
    'fresh_extrapolated': 0.2317151957262008,
    'stable_refusal_floor': 0.05543412502330185,
    'internal_analytical_floor': 0.06704365219510658,
    'hot_read_above_known_liquidus_without_pin': 0.19767374970074492,
}

_EXPECTED_DOMAIN = {
    'no_pin_extrapolated': ('extrapolated', [30.0, 80.0], 'extrapolated'),
    'failed_same_hour_pin_refresh': (
        'extrapolated', [30.0, 80.0], 'extrapolated',
    ),
    'stale_lookup_then_extrapolated': (
        'extrapolated', [30.0, 80.0], 'extrapolated',
    ),
    'fresh_extrapolated': ('extrapolated', [30.0, 80.0], 'extrapolated'),
    'stable_refusal_floor': ('refused', None, 'unknown'),
}


def _liquid_feo_bulk(sim, silica_wt_pct, *, nio_wt_pct=0.0):
    composition_wt_pct = {
        'SiO2': float(silica_wt_pct),
        'MgO': 90.0 - float(silica_wt_pct) - float(nio_wt_pct),
        'FeO': 10.0,
        'NiO': float(nio_wt_pct),
    }
    _load_oxide_bulk(sim, composition_wt_pct)
    return composition_wt_pct


def _load_oxide_bulk(sim, composition_wt_pct):
    composition_mol = {
        species: amount / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
        if amount > 0.0
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        composition_mol,
        source='r26 liquid-FeO current-domain regression',
        material_origin='feedstock',
    )
    sim.atom_ledger = ledger


@pytest.mark.parametrize(
    'scenario',
    (*_BASE_A_FEO, 'alphamelts_liquidus_above'),
)
def test_liquid_feo_activity_uses_current_domain_on_production_paths(
    scenario,
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    provider = (
        'analytical'
        if scenario == 'internal_analytical_floor'
        else 'alphamelts'
        if scenario == 'alphamelts_liquidus_above'
        else 'magemin'
    )
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider=provider,
    )
    if scenario == 'failed_same_hour_pin_refresh':
        from tests.binding_admission_fixtures import (
            install_synthetic_binding_receipt,
        )

        install_synthetic_binding_receipt(
            tmp_path,
            monkeypatch,
            bind_direct_backend=True,
            identity_override=admission_module.BindingIdentity(
                'magemin', 'ig', 'magemin-ig-r1', 'subprocess',
            ),
            provenance_override={
                'binding_provenance_verifiable': True,
                'runtime_version': {
                    'tag': 'value',
                    'value': 'MAGEMin fixture runtime',
                    'reason': None,
                },
                'runtime_artifacts': {
                    'magemin_selected_binary': {'sha256': 'a' * 64},
                },
            },
        )
        monkeypatch.setattr(sim, '_pt0_store', lambda: None, raising=False)
    trace = (
        _install_magemin_subprocess_gate(sim, monkeypatch)
        if provider == 'magemin'
        else None
    )

    if scenario == 'failed_same_hour_pin_refresh':
        _liquid_feo_bulk(sim, 79.999)
        sim._freeze_gate_curve_record()
        sim._establish_melt_redox_gate_authority_for_current_hour()
        assert isinstance(sim._melt_redox_gate_authority_this_tick, dict)
        assert sim._melt_redox_gate_authority_tick_hour == int(sim.melt.hour)
        trace['fail'] = True
        composition = _liquid_feo_bulk(sim, 80.001)
        temperature_C = 1800.0
    elif scenario == 'stale_lookup_then_extrapolated':
        _liquid_feo_bulk(sim, 50.0)
        sim._freeze_gate_curve_record()
        composition = _liquid_feo_bulk(sim, 85.0)
        temperature_C = 1800.0
    elif scenario == 'stable_refusal_floor':
        composition = _liquid_feo_bulk(sim, 0.0)
        floor_curve = sim._establish_melt_redox_gate_authority_for_current_hour()
        assert floor_curve['gate_provider_refusal']['qualification'] == (
            'out_of_domain_kress91_floor_prediction'
        )
        temperature_C = 1300.0
    elif scenario == 'internal_analytical_floor':
        composition = _liquid_feo_bulk(sim, 50.0)
        sim._establish_melt_redox_gate_authority_for_current_hour()
        temperature_C = 1300.0
        domain = sim.liquid_feo_domain_at(
            temperature_C + CELSIUS_TO_KELVIN_OFFSET
        )
        assert (
            domain.domain_identity.projection_threshold_verdict
            == 'not_applicable'
        )
        assert domain.below_liquidus is False
        assert domain.liquidus_unknown is False
    elif scenario == 'hot_read_above_known_liquidus_without_pin':
        composition = _liquid_feo_bulk(sim, 50.0)
        resolved = sim._freeze_gate_curve_record()
        assert resolved['curve']['liquidus_T_C'] < 1750.0
        assert getattr(sim, '_melt_redox_gate_authority_tick_hour', None) is None
        temperature_C = 1750.0
    elif scenario == 'alphamelts_liquidus_above':
        from simulator.chemistry.kernel.capabilities import ChemistryIntent
        from simulator.chemistry.kernel.dto import IntentResult

        composition = _liquid_feo_bulk(sim, 50.0)
        sim._register_freeze_gate_liquid_fraction_providers()
        alphamelts = sim._chem_registry.fallback_for(
            ChemistryIntent.GATE_LIQUID_FRACTION
        )
        calls = []

        def measured_liquidus(request):
            calls.append(request.intent)
            return IntentResult(
                intent=request.intent,
                status='ok',
                diagnostic={
                    'solidus_T_C': 1300.0,
                    'liquidus_T_C': 1700.0,
                },
            )

        monkeypatch.setattr(alphamelts, 'dispatch', measured_liquidus)
        resolved = sim._establish_melt_redox_gate_authority_for_current_hour()
        assert resolved['source'].startswith(
            'gate_liquid_fraction:fallback:alphamelts-diagnostic'
        )
        assert resolved['liquidus_T_C'] == 1700.0
        assert resolved['source'] != _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
        assert calls == [ChemistryIntent.GATE_LIQUID_FRACTION]
        temperature_C = 1750.0
    else:
        composition = _liquid_feo_bulk(sim, 85.0)
        temperature_C = 1800.0

    temperature_K = temperature_C + CELSIUS_TO_KELVIN_OFFSET
    pressure_bar = float(sim.melt.p_total_mbar) / MBAR_PER_BAR
    fO2_log = float(sim._current_melt_redox_fO2_log())
    plain_activity = fe_redox_module.calphad_ferrous_feo_activity_diagnostic(
        comp_wt=composition,
        fO2_log=fO2_log,
        T_K=temperature_K,
        pressure_bar=pressure_bar,
    )['a_FeO_authoritative']
    if scenario in _BASE_A_FEO:
        assert plain_activity == pytest.approx(
            _BASE_A_FEO[scenario], rel=0, abs=1e-15,
        )

    state = sim._native_fe_saturation_state(
        composition,
        fe3_over_sigma_fe=0.1,
        T_K=temperature_K,
        pressure_bar=pressure_bar,
        fO2_log=fO2_log,
    )
    assert state['native_fe_activity'] == plain_activity
    notices = state.get('notices', [])
    identity_notices = [
        notice for notice in notices
        if notice.get('kind') == 'magemin_domain_identity'
    ]
    below_notices = [
        notice for notice in notices
        if notice.get('kind') == 'liquid_model_below_liquidus'
    ]
    liquidus_unknown_notices = [
        notice for notice in notices
        if notice.get('kind') == 'liquidus_unknown'
    ]
    if scenario == 'internal_analytical_floor':
        assert identity_notices == []
        assert liquidus_unknown_notices == []
        assert below_notices == []
        return

    if scenario == 'hot_read_above_known_liquidus_without_pin':
        assert identity_notices == []
        assert below_notices == []
        assert liquidus_unknown_notices == []
        return

    if scenario == 'alphamelts_liquidus_above':
        assert notices == []
        assert state['native_fe_activity'] == plain_activity
        return

    expected_silica, expected_band, expected_authority = _EXPECTED_DOMAIN[
        scenario
    ]
    assert len(identity_notices) == 1
    notice = identity_notices[0]
    assert notice['silica_verdict'] == expected_silica
    assert notice['projection_threshold_verdict'] == (
        'clear'
    )
    assert notice['certified_band'] == (
        None if expected_band is None else {'sio2_wt_pct': expected_band}
    )
    assert notice['authority'] == expected_authority
    if scenario == 'stable_refusal_floor':
        assert notice['liquidus_status'] == 'unknown'
        assert len(liquidus_unknown_notices) == 1
        assert below_notices == []
        assert len(notices) == 2
    if scenario in {
        'no_pin_extrapolated',
        'failed_same_hour_pin_refresh',
        'stale_lookup_then_extrapolated',
        'fresh_extrapolated',
    }:
        assert 'liquidus_status' not in notice
        assert liquidus_unknown_notices == []
        assert below_notices == []
        assert len(notices) == 1
    if scenario in {
        'failed_same_hour_pin_refresh',
        'stale_lookup_then_extrapolated',
    }:
        repeated_state = sim._native_fe_saturation_state(
            composition,
            fe3_over_sigma_fe=0.1,
            T_K=temperature_K,
            pressure_bar=pressure_bar,
            fO2_log=fO2_log,
        )
        assert repeated_state['native_fe_activity'] == plain_activity
        assert repeated_state.get('notices', []) == notices


def test_over_threshold_unmodelled_component_uses_flagged_kress_floor(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.chemistry.kernel import ChemistryIntent
    from simulator.melt_backend.liquidus import LiquidusSampleError

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    _install_magemin_subprocess_gate(sim, monkeypatch)
    sim.inventory.inert_melt_components_kg.pop('NiO', None)
    composition = _liquid_feo_bulk(sim, 50.0, nio_wt_pct=2.0)
    projection_diagnostic, projection_notice = (
        _lunar_composition_projected_diagnostic(sim)
    )
    dropped = {
        row['component']: row['mass_fraction']
        for row in projection_notice['dropped_components']
    }
    assert dropped['NiO'] == pytest.approx(0.02)

    original_dispatch = sim._dispatch_only

    def refuse_projected_bulk(intent, *args, **kwargs):
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            raise LiquidusSampleError(
                'out_of_domain',
                ('MAGEMin refused the projected bulk',),
                projection_diagnostic,
            )
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', refuse_projected_bulk)
    sim.melt.temperature_C = 600.0
    curve = sim._establish_melt_redox_gate_authority_for_current_hour()

    assert curve['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    assert sim._liquid_feo_resolved_curve is curve
    assert sim._liquid_feo_resolved_curve_hour == int(sim.melt.hour)
    refusal = curve['gate_provider_refusal']
    assert refusal['status'] == 'out_of_domain'
    assert refusal['authority'] == 'extrapolated'
    assert refusal['qualification'] == 'out_of_domain_kress91_floor_prediction'
    assert 'composition_projected_over_threshold' in refusal['reason']
    assert sim._freeze_gate_provider_diagnostic['exception_class'] == (
        'LiquidusSampleError'
    )
    assert sim._freeze_gate_provider_diagnostic['exception_message'] == (
        'MAGEMin refused the projected bulk'
    )
    curve_dropped = {
        row['component']: row['mass_fraction']
        for row in curve['composition_projected_notice']['dropped_components']
    }
    assert curve_dropped['NiO'] == pytest.approx(0.02)

    state = sim._native_fe_saturation_state(
        composition,
        fe3_over_sigma_fe=0.1,
        T_K=600.0 + CELSIUS_TO_KELVIN_OFFSET,
        pressure_bar=float(sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=float(sim._current_melt_redox_fO2_log()),
    )
    notices = state.get('notices', [])
    below = [
        notice for notice in notices
        if notice.get('kind') == 'liquid_model_below_liquidus'
    ]
    unknown = [
        notice for notice in notices
        if notice.get('kind') == 'liquidus_unknown'
    ]
    assert len(below) == 1
    assert below[0]['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    assert below[0]['authority'] == 'extrapolated'
    assert unknown == []


def test_timeout_then_magemin_retry_keeps_extrapolated_feo_qualification(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.chemistry.kernel.capabilities import ChemistryIntent
    from simulator.chemistry.kernel.dto import IntentResult
    from simulator.engine_pool import EngineWorkerTimeout
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
        identity_override=admission_module.BindingIdentity(
            'magemin', 'ig', 'magemin-ig-r1', 'subprocess',
        ),
        provenance_override={
            'binding_provenance_verifiable': True,
            'runtime_version': {
                'tag': 'value',
                'value': 'MAGEMin fixture runtime',
                'reason': None,
            },
            'runtime_artifacts': {
                'magemin_selected_binary': {'sha256': 'a' * 64},
            },
        },
    )
    _install_magemin_subprocess_gate(sim, monkeypatch)
    alphamelts_provider = sim._chem_registry.gate_provider_order[1]
    monkeypatch.setattr(
        alphamelts_provider,
        'dispatch',
        lambda request: IntentResult(
            intent=request.intent,
            status='unavailable',
        ),
    )
    monkeypatch.setattr(sim, '_pt0_store', lambda: None, raising=False)
    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    backend = provider._backend
    original_call_magemin = backend._call_magemin
    engine_calls = 0

    def timeout_then_magemin(**kwargs):
        nonlocal engine_calls
        engine_calls += 1
        if engine_calls == 1:
            raise EngineWorkerTimeout(
                'MAGEMin worker', 0.01, phase='job',
            )
        return original_call_magemin(**kwargs)

    monkeypatch.setattr(backend, '_call_magemin', timeout_then_magemin)
    composition = _liquid_feo_bulk(sim, 80.001)
    authority = sim._establish_melt_redox_gate_authority_for_current_hour()
    curve = authority

    assert engine_calls >= 2
    assert curve['gate_provider_step_down']['realized_provider'] == (
        'magemin-shadow'
    )
    assert curve['gate_provider_step_down']['magemin_sourced'] is True
    temperature_C = 1800.0
    temperature_K = temperature_C + CELSIUS_TO_KELVIN_OFFSET
    domain = sim.liquid_feo_domain_at(temperature_K)
    assert domain.domain_identity.silica_verdict == 'extrapolated'
    assert domain.domain_identity.certified_band == (30.0, 80.0)

    activity = sim._native_fe_saturation_state(
        composition,
        fe3_over_sigma_fe=0.1,
        T_K=temperature_K,
        pressure_bar=float(sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=float(sim._current_melt_redox_fO2_log()),
    )
    identity_notices = [
        notice for notice in activity.get('notices', ())
        if notice.get('kind') == 'magemin_domain_identity'
    ]
    assert len(identity_notices) == 1
    assert identity_notices[0]['silica_verdict'] == 'extrapolated'
    assert identity_notices[0]['certified_band'] == {
        'sio2_wt_pct': [30.0, 80.0],
    }

    last_good = sim._freeze_gate_last_good_curve
    assert last_good['magemin_domain_identity'].silica_verdict == (
        'extrapolated'
    )
    assert last_good['curve']['gate_provider_step_down'][
        'magemin_sourced'
    ] is True
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()
    double_timeout_calls = []

    def double_timeout(**_kwargs):
        double_timeout_calls.append(None)
        raise EngineWorkerTimeout('MAGEMin worker', 0.01, phase='job')

    monkeypatch.setattr(backend, '_call_magemin', double_timeout)
    held_record = sim._freeze_gate_curve_record()
    assert len(double_timeout_calls) >= 2
    held_curve = held_record['curve']
    assert held_curve['gate_provider_refusal']['qualification'] == (
        'held_last_good_curve'
    )
    assert held_curve['gate_provider_step_down']['magemin_sourced'] is True
    assert held_curve['gate_provider_step_down']['realized_provider'] == (
        'magemin-shadow'
    )

    sim._clear_melt_redox_gate_authority_for_completed_hour(
        int(sim.melt.hour)
    )
    held_authority = sim._establish_melt_redox_gate_authority_for_current_hour()
    assert held_authority['gate_provider_step_down']['magemin_sourced'] is True
    held_activity = sim._native_fe_saturation_state(
        composition,
        fe3_over_sigma_fe=0.1,
        T_K=temperature_K,
        pressure_bar=float(sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=float(sim._current_melt_redox_fO2_log()),
    )
    assert held_activity['native_fe_activity'] == activity['native_fe_activity']
    held_identity_notices = [
        notice for notice in held_activity.get('notices', ())
        if notice.get('kind') == 'magemin_domain_identity'
    ]
    assert len(held_identity_notices) == 1
    assert held_identity_notices[0]['authority'] == 'extrapolated'
    assert held_identity_notices[0]['certified_band'] == {
        'sio2_wt_pct': [30.0, 80.0],
    }


@pytest.mark.parametrize('prior', [False, True])
def test_silica_free_floor_authority(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data, prior,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data, feedstocks_data, setpoints_data,
        enabled=True, liquid_fraction_provider='magemin',
    )
    _install_magemin_subprocess_gate(sim, monkeypatch)
    if prior:
        _liquid_feo_bulk(sim, 50.0)
        measured = sim._freeze_gate_curve_record()['curve']
        sim.melt.temperature_C = measured['liquidus_T_C'] - 1.0
        diagnostic = sim._apply_fe_redox_respeciation(gate_authority=measured)
        assert diagnostic['reason'] == 'fe_redox_respeciation_not_liquid'

    _liquid_feo_bulk(sim, 0.0)
    sim.melt.temperature_C = 1400.0
    floor = sim._establish_melt_redox_gate_authority_for_current_hour()
    assert floor['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    reason = 'no_admissible_liquidus_authority'
    cold = 1400.0 + CELSIUS_TO_KELVIN_OFFSET
    hot = 1800.0 + CELSIUS_TO_KELVIN_OFFSET
    for temperature, liquid in ((hot, True), (cold, False)):
        assert sim._melt_redox_temperature_shift_is_liquid(
            temperature, gate_authority=floor,
        ) is liquid
        assert sim._melt_redox_liquid_fraction_factor(
            temperature, gate_authority=floor,
        ) == 1.0
        fraction = sim._last_melt_redox_liquid_fraction_diagnostic
        if liquid:
            assert 'upper_bound' not in fraction
        else:
            assert fraction['upper_bound'] is True
            assert fraction['reason'] == reason
    domain = sim.liquid_feo_domain_at(cold)
    assert domain.liquidus_unknown and domain.below_liquidus is None
    assert domain.reason == reason
    diagnostic = sim._apply_fe_redox_respeciation(gate_authority=floor)
    assert diagnostic['reason'] == reason
    assert diagnostic['respeciation_status'] == 'withheld_' + reason
    assert 'sub_liquid_respeciation_deferred' not in str(diagnostic)
    notice = diagnostic['liquidus_authority_notice']
    assert notice['temperature_C'] == pytest.approx(1400.0)
    assert notice['sio2_wt_pct'] == 0.0
    assert notice['certified_band']['sio2_wt_pct'] == [30.0, 80.0]
    refusal_reason = floor['gate_provider_refusal']['reason']
    assert notice['provider_refusal_reason'] == refusal_reason
    assert sum(notice['evaluated_composition_wt_pct'].values()) == pytest.approx(100.0)
    assert notice['magemin_domain_identity']['silica_verdict'] != 'in_band'
    assert notice['melt_fO2_log'] == sim._current_melt_redox_fO2_log()
    assert notice['rejected_candidates'] == [
        {'candidate': 'magemin_gate', 'reason': refusal_reason},
        {
            'candidate': _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE,
            'reason': 'silica_outside_certified_band',
        },
    ]
    event = sim._apply_native_fe_saturation_split(gate_authority=floor)
    assert event['native_fe_event_reason'] == reason
    assert 'not_liquid' not in event['native_fe_event']

    # d-517 amendment 4: where the floor itself says not liquid, the rule has
    # nothing to withhold and today's verdict and labels stay.
    sim.melt.temperature_C = 1100.0
    below = 1100.0 + CELSIUS_TO_KELVIN_OFFSET
    assert not sim._melt_redox_temperature_shift_is_liquid(
        below, gate_authority=floor,
    )
    assert sim._last_melt_regime_diagnostic.get('reason') != reason
    assert sim._melt_redox_liquid_fraction_factor(below, gate_authority=floor) == 0.0
    assert 'upper_bound' not in sim._last_melt_redox_liquid_fraction_diagnostic
    domain = sim.liquid_feo_domain_at(below)
    assert domain.below_liquidus is True and not domain.liquidus_unknown
    diagnostic = sim._apply_fe_redox_respeciation(gate_authority=floor)
    assert diagnostic['reason'] == 'fe_redox_respeciation_not_liquid'
    assert diagnostic['respeciation_status'] == 'skipped_solid'
    assert 'liquidus_authority_notice' not in diagnostic
    event = sim._apply_native_fe_saturation_split(gate_authority=floor)
    assert event['native_fe_event'] == 'deferred_not_liquid_for_redox'


@pytest.mark.parametrize('composition, verdict', [
    ({'SiO2': 79.5, 'Fe2O3': 10, 'MgO': 10.5}, 'extrapolated'),
    ({'SiO2': 29.8, 'Fe2O3': 10, 'MgO': 60.2}, 'in_band'),
    ({'SiO2': 29, 'Fe2O3': 50, 'MgO': 21}, 'in_band'),
    ({'SiO2': 82, 'MgO': 18, 'Fe': 4}, 'refused'),
])
def test_floor_follows_evaluated_gate_bulk(
    vapor_pressure_data, feedstocks_data, setpoints_data, composition, verdict,
):
    from simulator.chemistry.kernel import ChemistryIntent

    sim = _build_freeze_gate_sim(
        vapor_pressure_data, feedstocks_data, setpoints_data,
        enabled=True, liquid_fraction_provider='magemin',
    )
    _load_oxide_bulk(sim, composition)
    inputs = sim._silicate_provider_melt_inputs(ChemistryIntent.GATE_LIQUID_FRACTION)
    evaluated = {}
    identity, _ = sim._freeze_gate_magemin_domain_identity_and_reason(
        inputs, evaluated_bulk=evaluated,
    )
    assert identity.silica_verdict == verdict
    if 'Fe' in composition:
        # The metal triggers forbidden-species refusal but is outside the oxide basis.
        assert evaluated['SiO2'] == pytest.approx(82.0)
    floor = sim._freeze_gate_kress_floor_curve(None, [])
    assert sim._melt_redox_temperature_shift_is_liquid(
        1400.0 + CELSIUS_TO_KELVIN_OFFSET, gate_authority=floor,
    ) is (verdict == 'in_band')


def test_live_and_shared_magemin_floor_have_same_authority(
    monkeypatch, tmp_path, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from simulator.chemistry.kernel.dto import IntentResult
    from simulator.engine_binding_admission import BindingIdentity
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    # A result is shared between runs only when its MAGEMin runtime is known.
    install_synthetic_binding_receipt(
        tmp_path, monkeypatch, bind_direct_backend=True,
        identity_override=BindingIdentity(
            'magemin', 'ig', 'magemin-ig-r1', 'subprocess',
        ),
        provenance_override={
            'binding_provenance_verifiable': True,
            'runtime_version': {
                'tag': 'value', 'value': 'MAGEMin fixture runtime', 'reason': None,
            },
            'runtime_artifacts': {
                'magemin_selected_binary': {'sha256': 'a' * 64},
            },
        },
    )
    shared = {}
    notices = []
    calls = []

    def refuse(request):
        calls.append(request.intent)
        return IntentResult(
            intent=request.intent, status='out_of_domain',
            diagnostic={'backend_status_reason': 'silicate_window'},
        )

    for disposition in ('live', 'memo-hit'):
        sim = _build_freeze_gate_sim(
            vapor_pressure_data, feedstocks_data, setpoints_data,
            enabled=True, liquid_fraction_provider='magemin',
        )
        _install_magemin_subprocess_gate(sim, monkeypatch)
        _liquid_feo_bulk(sim, 85.0)
        sim.melt.temperature_C = 1400.0
        sim._freeze_gate_shared_curve_cache = shared
        for provider in sim._chem_registry.gate_provider_order:
            monkeypatch.setattr(provider, 'dispatch', refuse)
        record = sim._freeze_gate_curve_record()
        assert record['disposition'] == disposition
        assert shared
        diagnostic = sim._apply_fe_redox_respeciation(gate_authority=record['curve'])
        assert diagnostic['reason'] == 'no_admissible_liquidus_authority'
        notices.append(diagnostic['liquidus_authority_notice'])
        if disposition == 'live':
            live_calls = len(calls)
    assert len(calls) == live_calls > 0
    assert notices[0] == notices[1]


def test_magemin_floor_preserves_deferred_char_lance(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from simulator.account_ids import SOLID_CHAR_CARBON_ACCOUNT
    from simulator.core import CHAR_SPECIES, OXYGEN_MOLAR_MASS_KG_PER_MOL
    from simulator.state import CampaignPhase

    def run(reject):
        sim = _build_freeze_gate_sim(
            vapor_pressure_data, feedstocks_data, setpoints_data,
            enabled=True, liquid_fraction_provider='magemin' if reject else 'analytical',
        )
        _liquid_feo_bulk(sim, 85.0)
        floor = sim._freeze_gate_kress_floor_curve(None, [])
        if not reject:
            assert sim._melt_redox_temperature_shift_is_liquid(
                1400.0 + CELSIUS_TO_KELVIN_OFFSET, gate_authority=floor,
            )
            # Compare the same capacity and dose with the old deferred path.
            monkeypatch.setattr(
                sim, '_melt_redox_temperature_shift_is_liquid', lambda *a, **kw: False,
            )
        sim.atom_ledger.load_external_mol(
            SOLID_CHAR_CARBON_ACCOUNT, {CHAR_SPECIES: 1.0},
            source='char lance regression', material_origin='feedstock',
        )
        # _liquid_feo_bulk replaced the ledger; the kernel commits to its own.
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim.melt.temperature_C = 1400.0
        sim.melt.p_total_mbar = 10.0
        sim.melt.campaign = CampaignPhase.C0
        sim._refresh_oxygen_reservoir_without_exchange(
            melt_intrinsic_fO2_log=-8.0, reference_T_K=1873.15,
        )
        sim.campaign_mgr.overrides.setdefault('C0', {}).update({
            'o2_bubbler_kg_per_hr': 2.0 * OXYGEN_MOLAR_MASS_KG_PER_MOL,
            'o2_bubbler_eta_absorb_default': 1.0,
            'o2_bubbler_target_fO2_log': -4.0,
        })
        dose = sim._apply_o2_bubbler(gate_authority=floor)
        assert dose['reason'] == (
            'no_admissible_liquidus_authority' if reject else 'deferred_not_liquid'
        )
        assert sim._current_melt_redox_reference_T_K() == 1873.15
        assert sim._current_melt_redox_fO2_log() == -8.0
        assert dose['fe_redox_absorbed_mol'] == 0.0
        assert dose['char_lance_o2_mol'] > 0
        assert dose['passthrough_mol'] > 0
        return dose['char_lance_o2_mol'], dose['passthrough_mol'], sim.atom_ledger.mol_by_account()

    assert run(True) == run(False)
