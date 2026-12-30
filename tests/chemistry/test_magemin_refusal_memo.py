"""A remembered refusal must have the same authority as a live dispatch."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from simulator.chemistry.kernel import ChemistryIntent
from simulator.chemistry.kernel.dto import IntentResult
from simulator.composition_projection import _projected_liquidus_refusal_reason
from simulator.engine_binding_admission import (
    BindingIdentity,
    publish_live_backend_admission,
    write_gate_curve_memo_record,
)
from simulator.evaporation import _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
from simulator.reduced_real_determinism import (
    GateCurveProviderOutcome,
    PT0DeterminismStore,
)
from tests.binding_admission_fixtures import install_synthetic_binding_receipt
from tests.chemistry.test_evaporation_freeze_gate import (
    _build_freeze_gate_sim,
    _freeze_gate_key_for_current_state,
    _install_magemin_subprocess_gate,
    _lunar_composition_projected_diagnostic,
)
from tests.chemistry.test_liquid_feo_current_domain import _liquid_feo_bulk


@pytest.fixture
def refusal_runs(
    monkeypatch, tmp_path, vapor_pressure_data, feedstocks_data, setpoints_data,
):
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
    calls = []

    def build(silica=50.0, *, alternate=None):
        sim = _build_freeze_gate_sim(
            vapor_pressure_data, feedstocks_data, setpoints_data,
            enabled=True, liquid_fraction_provider='magemin',
        )
        _install_magemin_subprocess_gate(sim, monkeypatch)
        sim.inventory.inert_melt_components_kg.pop('NiO', None)
        _liquid_feo_bulk(sim, silica, nio_wt_pct=2.0 if silica else 0.0)
        sim.melt.temperature_C = 600.0
        sim._freeze_gate_shared_curve_cache = shared
        original = sim._dispatch_only

        def dispatch(intent, *args, **kwargs):
            if intent != ChemistryIntent.GATE_LIQUID_FRACTION:
                return original(intent, *args, **kwargs)
            calls.append(sim.melt.hour)
            if silica:
                diagnostic, _ = _lunar_composition_projected_diagnostic(sim)
            else:
                diagnostic = {'backend_status_reason': 'silicate_window'}
            return IntentResult(
                intent=intent, status='out_of_domain', diagnostic=diagnostic,
            )

        if alternate is None:
            monkeypatch.setattr(sim, '_dispatch_only', dispatch)
        else:
            primary, backup = sim._chem_registry.gate_provider_order
            monkeypatch.setattr(primary, 'dispatch', lambda req: dispatch(req.intent))
            monkeypatch.setattr(backup, 'dispatch', alternate)
        return sim

    return build, calls, shared


@pytest.mark.parametrize('silica', [50.0, 0.0])
def test_refused_floor_across_hours_and_core_memo(refusal_runs, silica):
    build, calls, shared = refusal_runs
    sim = build(silica)
    first = sim._freeze_gate_curve_record()
    assert first['provider_outcome'] == GateCurveProviderOutcome.STABLE_REFUSAL
    assert first['curve']['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    key, = shared
    assert key.magemin_domain_identity.refusal_reason == (
        'composition_projected_over_threshold' if silica else 'silicate_window'
    )
    shared.clear()
    sim.melt.hour += 1
    assert sim._freeze_gate_curve_record() == {**first, 'disposition': 'memo-hit'}
    sim._freeze_gate_liquid_fraction_curve_memo = {}
    assert sim._melt_redox_liquidus_gate_record()['disposition'] == 'memo-hit'
    sim._freeze_gate_liquid_fraction_cache = None
    assert sim._melt_redox_liquidus_gate_record()['disposition'] == 'memo-hit'
    assert len(calls) == 1


@pytest.mark.parametrize(('nio_wt_pct', 'dispatches'), [
    (2.000001, 1),  # Much less than half a mol-fraction bucket.
    (2.1, 2),  # Control crossing several buckets.
])
def test_projection_refusal_uses_composition_buckets(
    refusal_runs, nio_wt_pct, dispatches,
):
    build, calls, _ = refusal_runs
    sim = build()
    first = sim._freeze_gate_curve_record()
    first_key = _freeze_gate_key_for_current_state(sim)
    sim.melt.hour += 1
    _liquid_feo_bulk(sim, 50.0, nio_wt_pct=nio_wt_pct)
    second_key = _freeze_gate_key_for_current_state(sim)
    if dispatches == 1:
        assert first_key == second_key
    else:
        assert first_key.composition_mol_fractions != second_key.composition_mol_fractions
    _, notice = _lunar_composition_projected_diagnostic(sim)
    current_reason = _projected_liquidus_refusal_reason(notice)
    assert current_reason != first['curve']['gate_provider_refusal']['reason']
    second = sim._freeze_gate_curve_record()
    assert len(calls) == dispatches
    if dispatches == 1:
        assert second == {**first, 'disposition': 'memo-hit'}
    else:
        assert second['curve']['gate_provider_refusal']['reason'] == current_reason


def test_same_hour_projection_pin_survives_amount_drift_until_threshold(refusal_runs):
    build, calls, _ = refusal_runs
    sim = build()
    floor = sim._establish_melt_redox_gate_authority_for_current_hour()
    pinned = sim._melt_redox_gate_authority_tick_verdict_identity
    assert pinned.projection_threshold_verdict == 'refused'

    _liquid_feo_bulk(sim, 50.0, nio_wt_pct=2.000001)
    current, _ = sim._melt_redox_gate_current_pin_verdict()
    assert current.refusal_reason != pinned.refusal_reason
    # A memo hit after invalidation would also leave the dispatch count at one.
    assert sim._resolved_melt_redox_gate_authority() is floor
    assert len(calls) == 1

    _liquid_feo_bulk(sim, 50.0, nio_wt_pct=0.999)
    current, _ = sim._melt_redox_gate_current_pin_verdict()
    assert current.projection_threshold_verdict == 'clear'
    assert sim._melt_redox_gate_current_hour_pin() == (False, None, True)


def test_fresh_projection_refusal_keeps_exact_amounts(refusal_runs):
    """Control for the published reason and live domain identity."""
    build, _, _ = refusal_runs
    sim = build()
    _liquid_feo_bulk(sim, 50.0, nio_wt_pct=2.009797544444966)
    _, notice = _lunar_composition_projected_diagnostic(sim)
    expected = _projected_liquidus_refusal_reason(notice)
    curve = sim._freeze_gate_curve_record()['curve']
    assert curve['gate_provider_refusal']['reason'] == expected
    assert curve['composition_projected_notice']['reason'] == expected
    assert sim._freeze_gate_current_magemin_domain_identity.refusal_reason == expected


def test_shared_projection_floor_preserves_authority(refusal_runs):
    build, calls, shared = refusal_runs

    def resolve(nio_wt_pct):
        sim = build(85.0)
        _liquid_feo_bulk(sim, 85.0, nio_wt_pct=nio_wt_pct)
        sim.melt.temperature_C = 1400.0
        record = sim._freeze_gate_curve_record()
        curve = record['curve']
        assert curve['composition_projected_notice']['reason'].startswith(
            'composition_projected_over_threshold:'
        )
        diagnostic = sim._apply_fe_redox_respeciation(gate_authority=curve)
        assert diagnostic['reason'] == 'no_admissible_liquidus_authority'
        return curve, record['law_disclosures'], diagnostic['liquidus_authority_notice']

    original = resolve(2.0)
    warm = resolve(2.000001)
    assert len(calls) == 1
    assert warm[:2] == original[:2]
    shared.clear()
    cold = resolve(2.000001)
    assert len(calls) == 2
    assert cold[2]['provider_refusal_reason'] != original[2]['provider_refusal_reason']
    assert warm[2] == cold[2]


@pytest.mark.parametrize('silica', [0.0, 50.0])
def test_refused_silica_stays_out_of_pt0_capture(refusal_runs, monkeypatch, silica):
    """Over-threshold projection with in-band silica is the capture control."""
    build, calls, _ = refusal_runs
    captures = []
    store = SimpleNamespace(
        capture_enabled=True,
        capture_gate_curve=lambda sim, **kwargs: captures.append(sim),
    )
    producer, receiver = build(silica), build(silica)
    for sim in (producer, receiver):
        monkeypatch.setattr(sim, '_pt0_store', lambda: store)
    assert producer._freeze_gate_curve_record()['disposition'] == 'live'
    assert producer._freeze_gate_curve_record()['disposition'] == 'memo-hit'
    assert receiver._freeze_gate_curve_record()['disposition'] == 'memo-hit'
    receiver._freeze_gate_liquid_fraction_curve_memo = {}
    assert receiver._melt_redox_liquidus_gate_record()['disposition'] == 'memo-hit'
    receiver._freeze_gate_liquid_fraction_cache = None
    assert receiver._melt_redox_liquidus_gate_record()['disposition'] == 'memo-hit'
    assert len(calls) == 1
    # A remembered refusal is never captured: it may carry the amounts of
    # another melt in the same bucket. Only the live computation is.
    assert captures == ([producer] if silica else [])


def test_neighbours_floor_does_not_collide_in_pt0(refusal_runs, tmp_path):
    """The real store refuses a second payload under one exact key."""
    build, calls, shared = refusal_runs
    store = PT0DeterminismStore('capture', db_path=tmp_path / 'neighbour.db')

    def resolve(nio_wt_pct, capture):
        sim = build()
        _liquid_feo_bulk(sim, 50.0, nio_wt_pct=nio_wt_pct)
        if capture:
            # Production publishes the binding when it creates the backend.
            publish_live_backend_admission(sim.backend)
            sim.configure_pt0_determinism_store(store)
        return sim._freeze_gate_curve_record()['disposition']

    assert resolve(2.000001, True) == 'live'
    assert len(store.capture_sequence) == 1
    shared.clear()
    assert resolve(2.0, False) == 'live'
    assert resolve(2.000001, True) == 'memo-hit'
    assert len(store.capture_sequence) == 1
    assert len(calls) == 2


@pytest.mark.parametrize('change', [
    {'refusal_reason': 'silicate_window'},
    {'projection_threshold_verdict': 'clear'},
    {'silica_verdict': 'refused'},
])
def test_changed_domain_dispatches_again(refusal_runs, monkeypatch, change):
    """Control for the full domain key even with unchanged composition."""
    build, calls, _ = refusal_runs
    sim = build()
    sim._freeze_gate_curve_record()
    identity = sim._freeze_gate_current_magemin_domain_identity
    changed = replace(identity, **change)
    assert changed != identity
    monkeypatch.setattr(
        sim, '_freeze_gate_magemin_domain_identity_and_reason',
        lambda *args, **kwargs: (changed, changed.refusal_reason),
    )
    sim._freeze_gate_curve_record()
    assert len(calls) == 2


def _solved_curve():
    return {
        'source': 'gate_liquid_fraction', 'status': 'ok',
        'solidus_T_C': 900.0, 'liquidus_T_C': 1300.0,
        'path': ((900.0, 0.0), (1300.0, 1.0)),
    }


def test_solved_record_cannot_answer_refusal(refusal_runs):
    """Control with a solved record under the exact refused key."""
    build, calls, shared = refusal_runs
    sim = build()
    key = _freeze_gate_key_for_current_state(sim)
    shared[key] = write_gate_curve_memo_record(
        sim, _solved_curve(), provider_outcome=GateCurveProviderOutcome.PRODUCED,
    )
    shared[key]['law_disclosures'] = []
    assert sim._freeze_gate_curve_record()['disposition'] == 'live'
    assert len(calls) == 1


def test_shared_floor_yields_to_this_runs_hold(refusal_runs):
    """Control for the live hold-before-floor precedence."""
    build, calls, shared = refusal_runs

    def alternate(request):
        if sim.melt.hour == first_hour:
            return IntentResult(
                intent=request.intent, status='ok',
                diagnostic={'solidus_T_C': 900.0, 'liquidus_T_C': 1300.0},
            )
        return IntentResult(intent=request.intent, status='unavailable')

    sim = build(alternate=alternate)
    first_hour = sim.melt.hour
    solved = sim._freeze_gate_curve_record()['curve']
    step = solved['gate_provider_step_down']
    assert step['realized_provider'] == 'alphamelts-diagnostic'
    assert step['magemin_sourced'] is True
    # Projection is refused, but in-band silica permits a matching hold.
    # Refused silica itself cannot match under MAGEMinDomainIdentity.matches.
    assert not shared
    floor = build()._freeze_gate_curve_record()
    sim.melt.hour += 1
    assert _freeze_gate_key_for_current_state(sim) in shared
    held = sim._freeze_gate_curve_record()
    assert held['curve']['source'] == solved['source']
    assert held['curve']['gate_provider_refusal']['qualification'] == (
        'held_last_good_curve'
    )
    assert len(calls) == 3
    assert list(shared.values()) == [floor]
    assert sim._freeze_gate_liquid_fraction_cache is None


def test_old_domain_guard_breaks_single_dispatch(refusal_runs, monkeypatch):
    """Mutation control. Both core and evaporation must consult the owner."""
    build, calls, _ = refusal_runs
    sim = build()
    sim._freeze_gate_liquid_fraction_curve_memo = {}
    sim._melt_redox_liquidus_gate_record()
    assert len(calls) == 1
    sim.melt.hour += 1
    monkeypatch.setattr(
        sim, '_freeze_gate_memo_domain_allows',
        lambda reason, *args: reason is None,
    )
    sim._melt_redox_liquidus_gate_record()
    assert len(calls) == 2
