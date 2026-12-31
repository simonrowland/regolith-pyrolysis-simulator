"""Regression tests for the default-off evaporation freeze gate."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import replace
import json
import math
import os
from types import SimpleNamespace

import pytest

from simulator import evaporation as evaporation_module
from simulator import engine_binding_admission as admission_module
from simulator import engine_binding_admission
from simulator.accounting.formulas import resolve_species_formula
from simulator.accounting.ledger import AtomLedger
import simulator.fe_redox as fe_redox_module
from simulator.chemistry.kernel import (
    CapabilityProfile,
    ChemistryIntent,
    ChemistryProvider,
    IntentResult,
    IntentResultStatusError,
    ProviderUnavailableError,
)
from simulator.core import PoisonedHourError
from simulator.engine_pool import _EngineSlotUnavailable
from simulator.evaporation import (
    EvaporationFluxRefusal,
    FREEZE_GATE_LIQUIDUS_FRACTION_INCONSISTENT,
    _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE,
)
from simulator.fe_redox import (
    FE_FEO_BUFFER_STANDARD,
    KRESS91_LIQUID_CALIBRATION_MAX_T_C,
    KRESS91_LIQUID_CALIBRATION_MIN_T_C,
    REDOX_STATE_REFERENCE_T_K,
    RedoxState,
    kress91_ln_fO2_temperature_delta,
)
from simulator.melt_backend.base import (
    EquilibriumResult,
    InternalAnalyticalBackend,
    MeltCompositionError,
)
from simulator.melt_backend.liquidus import (
    LIQUIDUS_LIQUID_EPSILON,
)
from simulator.reduced_real_determinism import (
    GateCurveProviderOutcome,
    PT0DeterminismStore,
    canonical_json_bytes,
    gate_curve_memo_record,
    gate_curve_memo_producer_configuration,
    uncacheable_replay_disposition,
)
from simulator.runner import _attach_composition_projected_liquidus_notice
from simulator.state import CampaignPhase, EvaporationFlux
from tests.chemistry.conftest import _build_sim
from tests.chemistry.test_condensation_green_pins import (
    deterministic_gate_payload,
)

_CLEANED_MELT_ACCOUNT = 'process.cleaned_melt'


class _FakeMAGEMinGateFallbackProvider(ChemistryProvider):
    name = 'magemin-shadow'

    def __init__(self, *, status: str = 'ok') -> None:
        self.status = status
        self.requests = []

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id='magemin-shadow',
            intents=frozenset({
                ChemistryIntent.SILICATE_LIQUIDUS,
                ChemistryIntent.SILICATE_EQUILIBRIUM,
                ChemistryIntent.GATE_LIQUID_FRACTION,
            }),
            is_authoritative_for=frozenset({
                ChemistryIntent.GATE_LIQUID_FRACTION,
            }),
            declared_accounts=frozenset({_CLEANED_MELT_ACCOUNT}),
        )

    def dispatch(self, request) -> IntentResult:
        self.requests.append(request)
        assert request.intent is ChemistryIntent.GATE_LIQUID_FRACTION
        assert _CLEANED_MELT_ACCOUNT in request.account_view.accounts
        assert request.account_view.accounts[_CLEANED_MELT_ACCOUNT]
        if self.status != 'ok':
            return IntentResult(
                intent=ChemistryIntent.GATE_LIQUID_FRACTION,
                status=self.status,
                transition=None,
                diagnostic={'backend_status': self.status},
                warnings=('MAGEMin unavailable in test',),
            )
        return IntentResult(
            intent=ChemistryIntent.GATE_LIQUID_FRACTION,
            status='ok',
            transition=None,
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
            },
        )


class _OpaqueGateSupplier(_FakeMAGEMinGateFallbackProvider):
    def __init__(self, liquidus: float) -> None:
        super().__init__()
        self.liquidus = liquidus

    def dispatch(self, request) -> IntentResult:
        result = super().dispatch(request)
        return replace(
            result,
            diagnostic={
                **result.diagnostic,
                'liquidus_T_C': self.liquidus,
            },
        )


class _UnavailableGateProvider(ChemistryProvider):
    name = 'alphamelts-gate-unavailable'

    def __init__(self) -> None:
        self.requests = []

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id='alphamelts-gate-unavailable',
            intents=frozenset({ChemistryIntent.GATE_LIQUID_FRACTION}),
            is_authoritative_for=frozenset({
                ChemistryIntent.GATE_LIQUID_FRACTION,
            }),
            declared_accounts=frozenset({_CLEANED_MELT_ACCOUNT}),
        )

    def dispatch(self, request) -> IntentResult:
        self.requests.append(request)
        raise ProviderUnavailableError('AlphaMELTS gate unavailable in test')


def _set_freeze_gate(setpoints_data: dict, *, enabled: bool) -> dict:
    setpoints = dict(setpoints_data)
    gate = dict(setpoints.get('freeze_gate', {}) or {})
    gate['enabled'] = enabled
    setpoints['freeze_gate'] = gate
    return setpoints


def _equilibrium() -> EquilibriumResult:
    # t-383: Na is standard_reaction_term (L&H liquid-NaO0.5 coherent pair) and
    # refuses pre-RG flux eligibility without NaO0.5 activity evidence. Freeze-gate
    # tests only need a flux-eligible effective-pressure claim; Fe pure-Antoine
    # remains eligible without oxide activity. Mocked EVAPORATION_FLUX diagnostics
    # may still report Na rates independently of this seam claim.
    return EquilibriumResult(
        liquid_fraction=1.0,
        vapor_pressures_Pa={'Fe': 1.0},
        status='ok',
    )


def _build_freeze_gate_sim(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    *,
    enabled: bool,
    liquid_fraction_provider: str | None = None,
):
    setpoints = _set_freeze_gate(setpoints_data, enabled=enabled)
    if liquid_fraction_provider is not None:
        setpoints['chemistry_kernel'] = {
            **setpoints.get('chemistry_kernel', {}),
            'liquid_fraction_provider': liquid_fraction_provider,
        }
    return _build_sim(
        'lunar_mare_low_ti',
        vapor_pressure_data,
        feedstocks_data,
        setpoints,
    )


def _install_magemin_subprocess_gate(sim, monkeypatch):
    from pathlib import Path

    from engines.magemin import MAGEMinShadowProvider
    import simulator.melt_backend.magemin as magemin_module
    from simulator.melt_backend.magemin import MAGEMinBackend

    sim._register_freeze_gate_liquid_fraction_providers()
    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    assert isinstance(provider, MAGEMinShadowProvider)
    trace = {
        'fail': False,
        'provider_diagnostics': [],
        'evaluated_compositions': [],
        'domain_gate_inputs': [],
    }
    original_dispatch = provider.dispatch

    def capture_provider_diagnostic(request):
        result = original_dispatch(request)
        trace['provider_diagnostics'].append(result.diagnostic)
        return result

    monkeypatch.setattr(provider, 'dispatch', capture_provider_diagnostic)
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'subprocess'
    backend._binary_path = Path('/fake/MAGEMin')
    backend._config = {'liquidus_finder_budget_s': 30.0}
    backend.get_engine_version = lambda: 'magemin-test-subprocess'
    original_validate = magemin_module._validate_magemin_projection_with_reason

    def capture_domain_gate_input(composition, **kwargs):
        trace['domain_gate_inputs'].append(dict(composition))
        return original_validate(composition, **kwargs)

    monkeypatch.setattr(
        magemin_module,
        '_validate_magemin_projection_with_reason',
        capture_domain_gate_input,
    )

    def subprocess_result(**kwargs):
        if trace['fail']:
            return {'converged': False}
        projection = kwargs['bulk_projection']
        trace['evaluated_compositions'].append(
            dict(projection.composition_wt_pct)
        )
        fraction = min(
            1.0,
            max(0.0, (float(kwargs['temperature_C']) - 1000.0) / 200.0),
        )
        phases = {}
        if fraction > 0.0:
            phases['liq'] = {'mass_kg': fraction}
        if fraction < 1.0:
            phases['ol'] = {'mass_kg': 1.0 - fraction}
        operating_point = backend._fo2_operating_point(
            kwargs['fO2_log'],
            kwargs['fO2_log'],
            True,
            database=projection.database,
            bulk_components=projection.composition_wt_pct,
        )
        operating_point.update({
            'applied_fO2_buffer': 'qfm',
            'applied_fO2_buffer_n': 0.0,
        })
        return {
            'phases': phases,
            'buffer_warnings': (),
            'operating_point_diagnostics': operating_point,
        }

    backend._call_magemin = subprocess_result
    provider._backend = backend
    provider._backend_initialised = True
    provider._backend_initialization_error = None
    monkeypatch.setattr(provider, '_ensure_backend', lambda: backend)
    return trace


def _freeze_gate_redox_state_pair(*, distinct_buffers, monkeypatch):
    if not distinct_buffers:
        return (
            RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.1),
            RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2),
        )

    lines = dict(fe_redox_module.REDOX_BUFFER_LINES)
    first_buffer = FE_FEO_BUFFER_STANDARD
    second_buffer = 'test_wustite_parallel_line'
    first_line = lines[first_buffer]

    def second_line(T_K):
        return first_line(T_K) + 0.5 + 0.0001 * (
            T_K - REDOX_STATE_REFERENCE_T_K
        )

    lines[second_buffer] = second_line
    monkeypatch.setattr(fe_redox_module, 'REDOX_BUFFER_LINES', lines)
    common_fO2_log = -9.0
    return (
        RedoxState.buffer_offset(
            first_buffer,
            common_fO2_log - first_line(REDOX_STATE_REFERENCE_T_K),
        ),
        RedoxState.buffer_offset(
            second_buffer,
            common_fO2_log - second_line(REDOX_STATE_REFERENCE_T_K),
        ),
    )


def _set_freeze_gate_redox_state(sim, redox_state):
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = redox_state.log_fO2_at(
        REDOX_STATE_REFERENCE_T_K
    )
    sim.melt.oxygen_reservoir.reference_T_K = REDOX_STATE_REFERENCE_T_K
    sim._sync_oxygen_reservoir_mirror()


def _freeze_gate_curve_with_outcome(
    sim,
    curve,
    outcome=GateCurveProviderOutcome.PRODUCED,
):
    from simulator.reduced_real_determinism import (
        record_gate_curve_provider_outcome,
    )

    curve = _freeze_gate_curve_fixture(sim, curve)
    record_gate_curve_provider_outcome(
        sim,
        outcome,
    )
    return dict(curve)


def _freeze_gate_curve_fixture(sim, curve):
    """Give valid fixture bounds the production builder's endpoint path."""
    curve = dict(curve)
    if curve.get('path'):
        return curve
    solidus_T_C = sim._optional_float(curve.get('solidus_T_C'))
    liquidus_T_C = sim._optional_float(curve.get('liquidus_T_C'))
    if solidus_T_C is None or liquidus_T_C is None:
        return curve
    if not (
        math.isfinite(solidus_T_C)
        and math.isfinite(liquidus_T_C)
        and solidus_T_C < liquidus_T_C
    ):
        return curve
    built = sim._freeze_gate_curve_from_bounds(
        solidus_T_C=solidus_T_C,
        liquidus_T_C=liquidus_T_C,
        source=str(curve.get('source') or 'test'),
        reasons=[],
    )
    if built is not None:
        curve['path'] = built['path']
    return curve


def _configure_kernel_liquidus_authority(sim, monkeypatch):
    original_authoritative_for = sim._chem_registry.authoritative_for
    configured_provider = object()
    monkeypatch.setattr(
        sim._chem_registry,
        'authoritative_for',
        lambda intent: (
            configured_provider
            if intent is ChemistryIntent.SILICATE_LIQUIDUS
            else original_authoritative_for(intent)
        ),
    )


def _install_redox_sensitive_gate_curve(sim, calls):
    def produce_curve(
        _reasons,
        *,
        fO2_log,
        repair_notices=None,
        redox_state=None,
    ):
        calls.append((fO2_log, redox_state))
        return _freeze_gate_curve_with_outcome(
            sim,
            {
                'source': 'gate_liquid_fraction:analytical-test',
                'status': 'ok',
                'solidus_T_C': 900.0,
                'liquidus_T_C': 1300.0 + 10.0 * len(calls),
            },
        )

    sim._freeze_gate_curve_from_gate_dispatch = produce_curve


def _build_opaque_gate_supplier_sim(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    liquidus: float,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    supplier = _OpaqueGateSupplier(liquidus)
    sim._chem_registry.register(
        supplier,
        [ChemistryIntent.GATE_LIQUID_FRACTION],
    )
    return sim, supplier


def _configure_tick_authority_retry_sim(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.start_campaign(CampaignPhase.C2A)
    sim.melt.temperature_C = 1600.0
    sim.melt.target_temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1500.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 10_000.0},
        source='test hour authority retry oxygen',
        material_origin="feedstock",
    )
    return sim


def _freeze_gate_key_for_current_state(
    sim,
    *,
    redox_state: RedoxState | None = None,
) -> tuple:
    pressure_bar = float(sim.melt.p_total_mbar) / 1000.0
    fO2_log = float(sim._current_melt_redox_fO2_log())
    redox_key_fO2_log = sim._freeze_gate_redox_key_fO2_log(fO2_log=fO2_log)
    return sim._freeze_gate_cache_key(
        pressure_bar=pressure_bar,
        fO2_log=redox_key_fO2_log,
        redox_state=redox_state,
    )


def _configure_magemin_origin_evidence(
    sim,
    monkeypatch,
    provenance_for_read,
):
    identity = admission_module.BindingIdentity(
        'magemin',
        'ig',
        'magemin-ig-r1',
        'subprocess',
    )
    sim.backend = SimpleNamespace(
        name='MAGEMinBackend',
        get_engine_version=lambda: 'fixture-runtime',
    )
    from simulator.chemistry.kernel import ProviderRegistry

    sim._chem_registry = ProviderRegistry()
    monkeypatch.setattr(
        admission_module,
        'binding_identity_for_backend',
        lambda _backend: identity,
    )
    monkeypatch.setattr(
        admission_module,
        'current_backend_provenance',
        lambda *_args, **_kwargs: provenance_for_read(),
    )
    monkeypatch.setattr(
        admission_module,
        'selected_binding_identities',
        lambda *_args, **_kwargs: (),
    )
    return identity


def _write_gate_receipt_for_test(
    monkeypatch,
    tmp_path,
    identity,
    provenance,
):
    receipt_path = tmp_path / 'gate-origin-receipt.json'
    receipt_path.write_text(
        json.dumps(
            {
                'schema_version': admission_module.RECEIPT_SCHEMA_VERSION,
                'assessed_at': 'test-only',
                'entries': [
                    {
                        'identity': identity.as_dict(),
                        'status': 'admitted',
                        'reason': None,
                        'artifacts': ['freeze_gate_curve'],
                        'comparison': {'status': 'matched', 'artifacts': []},
                        'provenance': provenance,
                    }
                ],
            }
        ),
        encoding='utf-8',
    )
    monkeypatch.setattr(
        admission_module,
        'binding_receipt_path',
        lambda *_args, **_kwargs: receipt_path,
    )


def test_freeze_gate_cache_key_ignores_corpus_version(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )

    monkeypatch.setattr(
        evaporation_module,
        'current_corpus_version',
        lambda: 'corpus-before',
        raising=False,
    )
    before = _freeze_gate_key_for_current_state(sim)
    monkeypatch.setattr(
        evaporation_module,
        'current_corpus_version',
        lambda: 'corpus-after',
        raising=False,
    )
    after = _freeze_gate_key_for_current_state(sim)

    assert before == after


def test_freeze_gate_cache_key_distinguishes_provider_inputs(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.accounting.formulas import SpeciesFormula
    from simulator.evaporation import _FREEZE_GATE_COMPOSITION_SPECIES

    def build_sim():
        return _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )

    baseline_sim = build_sim()
    baseline_key = _freeze_gate_key_for_current_state(baseline_sim)

    water_sim = build_sim()
    oxides_before = water_sim.atom_ledger.project_account_mol(
        _CLEANED_MELT_ACCOUNT
    )
    oxide_total_mol = sum(
        float(oxides_before.get(species, 0.0))
        for species in _FREEZE_GATE_COMPOSITION_SPECIES
    )
    water_sim.atom_ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        {'H2O': oxide_total_mol * 0.004 / 100.0},
        source='b-839 0.004 mol water per 100 mol oxides',
        material_origin='feedstock',
    )
    oxides_after = water_sim.atom_ledger.project_account_mol(
        _CLEANED_MELT_ACCOUNT
    )
    assert {
        species: oxides_after.get(species, 0.0)
        for species in _FREEZE_GATE_COMPOSITION_SPECIES
    } == {
        species: oxides_before.get(species, 0.0)
        for species in _FREEZE_GATE_COMPOSITION_SPECIES
    }
    water_key = _freeze_gate_key_for_current_state(water_sim)
    assert water_key != baseline_key
    assert water_key._replace(
        water_mol_fraction=baseline_key.water_mol_fraction
    ) == baseline_key

    citation_sim = build_sim()
    citation_sim.species_formula_registry = dict(
        citation_sim.species_formula_registry
    )
    citation_sim.species_formula_registry['SiO2'] = SpeciesFormula.from_atoms(
        'SiO2',
        {'Si': 1, 'O': 2},
        source='citation metadata changed',
    )
    assert _freeze_gate_key_for_current_state(citation_sim) == baseline_key

    jitter_sim = build_sim()
    jitter_sim.species_formula_registry = dict(
        jitter_sim.species_formula_registry
    )
    jitter_sim.species_formula_registry['SiO2'] = SpeciesFormula.from_atoms(
        'SiO2',
        {'Si': 1, 'O': 2.0000000000000022},
    )
    assert _freeze_gate_key_for_current_state(jitter_sim) == baseline_key

    formula_sim = build_sim()
    formula_sim.species_formula_registry = dict(
        formula_sim.species_formula_registry
    )
    formula_sim.species_formula_registry['SiO2'] = SpeciesFormula.from_atoms(
        'SiO2', {'Si': 1, 'O': 1}
    )
    formula_key = _freeze_gate_key_for_current_state(formula_sim)
    assert formula_key != baseline_key
    assert formula_key._replace(
        formula_registry_digest=baseline_key.formula_registry_digest
    ) == baseline_key

    inert_sim = build_sim()
    inert_sim.inventory.inert_melt_components_kg['Na2O'] = 1.0
    inert_key = _freeze_gate_key_for_current_state(inert_sim)
    assert inert_key != baseline_key
    assert 'Na2O' in inert_key.inert_species
    assert (
        inert_key.composition_mol_fractions
        != baseline_key.composition_mol_fractions
    )


@pytest.mark.parametrize('species', ['NiO', 'CoO'])
def test_freeze_gate_cache_key_distinguishes_nio_coo_moles(
    species,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.evaporation import _FREEZE_GATE_COMPOSITION_SPECIES

    baseline_sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    changed_sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    baseline_mol = baseline_sim.atom_ledger.project_account_mol(
        _CLEANED_MELT_ACCOUNT
    )
    changed_mol = changed_sim.atom_ledger.project_account_mol(
        _CLEANED_MELT_ACCOUNT
    )
    base_oxide_species = _FREEZE_GATE_COMPOSITION_SPECIES - {'NiO', 'CoO'}
    base_oxide_total = sum(
        float(baseline_mol.get(base_species, 0.0))
        for base_species in base_oxide_species
    )
    trace_mol = base_oxide_total * 0.002
    for sim in (baseline_sim, changed_sim):
        sim.atom_ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            {'NiO': trace_mol, 'CoO': trace_mol},
            source='b-839 fixed nickel and cobalt oxide fractions',
            material_origin='feedstock',
        )
    changed_sim.atom_ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        {species: base_oxide_total * 0.004},
        source=f'b-839 changed {species} fraction',
        material_origin='feedstock',
    )
    baseline_mol = baseline_sim.atom_ledger.project_account_mol(
        _CLEANED_MELT_ACCOUNT
    )
    changed_mol = changed_sim.atom_ledger.project_account_mol(
        _CLEANED_MELT_ACCOUNT
    )
    assert all(
        baseline_mol.get(base_species, 0.0)
        == changed_mol.get(base_species, 0.0)
        for base_species in base_oxide_species
    )
    assert _freeze_gate_key_for_current_state(baseline_sim) != (
        _freeze_gate_key_for_current_state(changed_sim)
    )


# Full 24 h / 12 h / 12 h runner campaigns: review call 294.56 s;
# base run timed out at 310.90 s total under the unchanged 300 s test limit.
@pytest.mark.nightly
def test_shipped_runner_freeze_gate_curve_outputs_are_pinned(monkeypatch):
    import sys

    from simulator.accounting.run_artifact import build_run_artifact
    from simulator.core import (
        PyrolysisSimulator,
        _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
    )
    from simulator.melt_backend.magemin import MAGEMinBackend
    from simulator.runner import PyrolysisRun
    from tests.test_runner_smoke import SCENARIOS

    engine_probe = MAGEMinBackend()
    engine_available = engine_probe.initialize({
        'python_bridge': 'subprocess',
        'warm_worker': False,
    })
    engine_probe.close()
    if not engine_available:
        pytest.skip('shipped curve pins require the MAGEMin engine')

    expected = {
        # Studio-3 actual after the imposed-fO2 liquidus search folds ledger
        # Fe2O3 back onto FeO (the fixed-fO2 solve has an open oxygen budget).
        # The earlier 1042/1375 brackets came from an oxygen-starved bulk
        # (native fO2 about -15.5) accepted before MAGEMin fO2 readback, and
        # after readback the gate held the C0 curve all day. Each record is a
        # committed rebuild; hours that do not move the cache key add none.
        'lunar_mare_low_ti_C0_24h': [
            (
                'C0',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                918.75,
                1370.3125,
                ((918.75, 0.0), (1370.3125, 1.0)),
            ),
            (
                'C0B',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                918.75,
                1370.3125,
                ((918.75, 0.0), (1370.3125, 1.0)),
            ),
            (
                'C2A_STAGED',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                918.75,
                1370.3125,
                ((918.75, 0.0), (1370.3125, 1.0)),
            ),
            (
                'C2A_STAGED',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                920.3125,
                1370.3125,
                ((920.3125, 0.0), (1370.3125, 1.0)),
            ),
            (
                'C2A_STAGED',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                921.875,
                1368.75,
                ((921.875, 0.0), (1368.75, 1.0)),
            ),
            (
                'C3_NA',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                921.875,
                1368.75,
                ((921.875, 0.0), (1368.75, 1.0)),
            ),
            # The 1750 °C hold uses OpenIMCC above the 1950 K switch and leaves
            # 6.73 mol Fe2O3 where the previous package left 6.13. The cache key
            # rounds oxide mole fractions to four decimals: SiO2 ends the hold
            # at 0.4768. The Na dosed in melt hour 17 reduces ferric oxide
            # (Fe2O3 + 2 Na = 2 FeO + Na2O, two more moles of oxide per mole),
            # which moves SiO2 to 0.4767, so hour 18 asks once more and gets
            # the same solidus and liquidus.
            (
                'C3_NA',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                921.875,
                1368.75,
                ((921.875, 0.0), (1368.75, 1.0)),
            ),
            # C4 asks at hour 20 because FeO moves by one step (0.0001).
            (
                'C4',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                921.875,
                1368.75,
                ((921.875, 0.0), (1368.75, 1.0)),
            ),
        ],
        'mars_basalt_C2A_12h': [
            (
                'C2A',
                'gate_liquid_fraction:fallback:magemin-shadow:composition_projected',
                1018.75,
                1320.3125,
                ((1018.75, 0.0), (1320.3125, 1.0)),
            ),
        ],
    }
    ci_scenario = 'ci_carbonaceous_chondrite_C2B_12h'
    ci_curve_row = (
        'C2B',
        'kress91_liquid_calibration_floor',
        1200.0,
        1200.000001,
        ((1200.0, 0.0), (1200.000001, 1.0)),
    )
    # A logical read is one consumer request for gate authority. Resolver
    # acquisition belongs to its caller; a concrete-curve helper is a new
    # request only when that same caller chain did not just resolve the curve.
    # Outflow hours open with the temperature verdict instead of passive
    # exchange. Both standalone Fe reads give way to one settlement that
    # shares its curve with capacity and respeciation. Native Fe and the
    # evaporation gate still read once each. Langmuir requests capacity
    # separately in hours 10 and 11, giving 12 * 4 + 2 = 50 reads.
    expected_logical_gate_reads = {
        (site, hour): 1
        for hour in range(12)
        for site in (
            'simulator.core._melt_redox_temperature_shift_is_liquid',
            'simulator.core._apply_native_fe_saturation_split',
            'simulator.evaporation._freeze_gate_liquid_fraction_factor',
            'simulator.core._settle_outflow_oxygen',
        )
    }
    for hour in (10, 11):
        expected_logical_gate_reads['simulator.core._melt_redox_liquid_fraction_factor', hour] = 1
    observed: dict[str, list[tuple]] = {}
    rebuild_counts: dict[str, int] = {}
    freeze_gate_dispatch_counts: dict[str, int] = {}
    current_scenario = [None]
    equilibrium_count = [0]
    original_record = PyrolysisSimulator._freeze_gate_curve_record
    original_resolve_gate = (
        PyrolysisSimulator._resolved_melt_redox_gate_authority
    )
    original_redox_liquid_fraction = (
        PyrolysisSimulator._melt_redox_liquid_fraction_factor
    )
    original_redox_temperature_shift = (
        PyrolysisSimulator._melt_redox_temperature_shift_is_liquid
    )
    original_equilibrate = MAGEMinBackend.equilibrate
    original_dispatch_only = PyrolysisSimulator._dispatch_only
    original_abandoned_record = PyrolysisSimulator._abandoned_gate_environment_record
    logical_gate_reads: dict[tuple[str, int], list[tuple]] = {}
    resolved_curves = []
    current_read_scope = [None]

    def freeze_gate_curve_row(sim, curve):
        return (
            sim.melt.campaign.name,
            curve['source'],
            curve['solidus_T_C'],
            curve['liquidus_T_C'],
            tuple(tuple(point) for point in curve['path']),
        )

    def read_scope_hour(sim):
        hour = int(sim.melt.hour)
        scope = (current_scenario[0], hour)
        if current_read_scope[0] != scope:
            resolved_curves.clear()
            current_read_scope[0] = scope
        return hour

    def consumer_site(frame):
        module = str(frame.f_globals.get('__name__', ''))
        return f'{module}.{frame.f_code.co_name}'

    def record_gate_read(sim, site, curve, hour):
        logical_gate_reads.setdefault((site, hour), []).append(
            freeze_gate_curve_row(sim, curve)
        )

    def resolved_in_call_chain(caller_frame, curve, hour):
        frame = caller_frame
        while frame is not None:
            if any(
                resolved_frame is frame
                and resolved_curve is curve
                and resolved_hour == hour
                for resolved_frame, resolved_curve, resolved_hour in resolved_curves
            ):
                return True
            frame = frame.f_back
        return False

    def record_curve(sim, *args, **kwargs):
        record = original_record(sim, *args, **kwargs)
        if getattr(sim, '_c0_forecast_context', False):
            # The detached forecast is real, but it is not runner output;
            # including it made a second C0 tuple look like a live curve.
            return record
        deterministic_gate_payload(sim)
        curve = record['curve']
        if current_scenario[0] == 'ci_carbonaceous_chondrite_C2B_12h':
            notice = curve['composition_projected_notice']
            assert notice['authority'] == 'extrapolated'
            assert notice['reason'].startswith('composition_projected_over_threshold:')
            assert sim._freeze_gate_provider_outcome is GateCurveProviderOutcome.STABLE_REFUSAL
        rebuild_counts[current_scenario[0]] = int(
            getattr(sim, '_freeze_gate_cache_rebuild_count', 0)
        )
        if current_scenario[0] != 'ci_carbonaceous_chondrite_C2B_12h':
            observed.setdefault(current_scenario[0], []).append(
                freeze_gate_curve_row(sim, curve)
            )
        return record

    # A sentinel resolver request is assigned to its immediate named consumer
    # site. Remember that exact curve and caller frame so a concrete curve
    # passed to a downstream helper in the same call chain is not counted twice.
    def record_logical_read(sim, *args, **kwargs):
        gate_authority = (
            args[0]
            if args
            else kwargs.get(
                'gate_authority',
                _RESOLVE_MELT_REDOX_GATE_AUTHORITY,
            )
        )
        curve = original_resolve_gate(sim, *args, **kwargs)
        if (
            current_scenario[0] == ci_scenario
            and not getattr(sim, '_c0_forecast_context', False)
            and gate_authority is _RESOLVE_MELT_REDOX_GATE_AUTHORITY
            and isinstance(curve, dict)
        ):
            hour = read_scope_hour(sim)
            caller_frame = sys._getframe(1)
            record_gate_read(
                sim,
                consumer_site(caller_frame),
                curve,
                hour,
            )
            resolved_curves.append((caller_frame, curve, hour))
        return curve

    def record_resolved_capacity_read(
        sim,
        T_K,
        *,
        gate_authority=_RESOLVE_MELT_REDOX_GATE_AUTHORITY,
    ):
        if (
            current_scenario[0] == ci_scenario
            and not getattr(sim, '_c0_forecast_context', False)
            and gate_authority is not _RESOLVE_MELT_REDOX_GATE_AUTHORITY
            and isinstance(gate_authority, dict)
        ):
            hour = read_scope_hour(sim)
            caller_frame = sys._getframe(1)
            if not resolved_in_call_chain(caller_frame, gate_authority, hour):
                record_gate_read(
                    sim,
                    f'{consumer_site(caller_frame)}->_melt_redox_liquid_fraction_factor',
                    gate_authority,
                    hour,
                )
        return original_redox_liquid_fraction(
            sim,
            T_K,
            gate_authority=gate_authority,
        )

    def record_resolved_temperature_shift_read(
        sim,
        T_K,
        *,
        gate_authority=_RESOLVE_MELT_REDOX_GATE_AUTHORITY,
    ):
        if (
            current_scenario[0] == ci_scenario
            and not getattr(sim, '_c0_forecast_context', False)
            and gate_authority is not _RESOLVE_MELT_REDOX_GATE_AUTHORITY
            and isinstance(gate_authority, dict)
        ):
            hour = read_scope_hour(sim)
            caller_frame = sys._getframe(1)
            if not resolved_in_call_chain(caller_frame, gate_authority, hour):
                record_gate_read(
                    sim,
                    f'{consumer_site(caller_frame)}->_melt_redox_temperature_shift_is_liquid',
                    gate_authority,
                    hour,
                )
        return original_redox_temperature_shift(
            sim,
            T_K,
            gate_authority=gate_authority,
        )

    def count_equilibrium(self, *args, **kwargs):
        equilibrium_count[0] += 1
        return original_equilibrate(self, *args, **kwargs)

    def count_freeze_gate_dispatch(sim, intent, *args, **kwargs):
        if (
            intent is ChemistryIntent.GATE_LIQUID_FRACTION
            and not getattr(sim, '_c0_forecast_context', False)
        ):
            name = current_scenario[0]
            freeze_gate_dispatch_counts[name] = (
                freeze_gate_dispatch_counts.get(name, 0) + 1
            )
        return original_dispatch_only(sim, intent, *args, **kwargs)

    def discount_abandoned_dispatch(sim, *args, **kwargs):
        # Called once for a dispatch that timed out and is repeated. Machine
        # load, not a second provider request for the same curve record.
        if not getattr(sim, '_c0_forecast_context', False):
            freeze_gate_dispatch_counts[current_scenario[0]] -= 1
        return original_abandoned_record(sim, *args, **kwargs)

    monkeypatch.setattr(
        PyrolysisSimulator,
        '_abandoned_gate_environment_record',
        discount_abandoned_dispatch,
    )
    monkeypatch.setattr(
        PyrolysisSimulator,
        '_freeze_gate_curve_record',
        record_curve,
    )
    monkeypatch.setattr(
        PyrolysisSimulator,
        '_resolved_melt_redox_gate_authority',
        record_logical_read,
    )
    monkeypatch.setattr(
        PyrolysisSimulator,
        '_melt_redox_liquid_fraction_factor',
        record_resolved_capacity_read,
    )
    monkeypatch.setattr(
        PyrolysisSimulator,
        '_melt_redox_temperature_shift_is_liquid',
        record_resolved_temperature_shift_read,
    )
    monkeypatch.setattr(MAGEMinBackend, 'equilibrate', count_equilibrium)
    monkeypatch.setattr(
        PyrolysisSimulator,
        '_dispatch_only',
        count_freeze_gate_dispatch,
    )

    for scenario in SCENARIOS:
        name = scenario['name']
        current_scenario[0] = name
        equilibrations_before = equilibrium_count[0]
        result = PyrolysisRun(
            feedstock_id=scenario['feedstock_id'],
            campaign=scenario['campaign'],
            hours=scenario['hours'],
            additives_kg=dict(scenario['additives_kg']),
            allow_fallback_vapor=True,
            allow_unmeasured_alpha_fallback=True,
            setpoints_patch={'freeze_gate': {'enabled': True}},
        ).run()
        if name == 'ci_carbonaceous_chondrite_C2B_12h':
            assert result['status'] == 'ok'
            artifact = build_run_artifact(result, run_id='ci-first-call-floor')
            assert len(artifact['timesteps']) == scenario['hours']
            assert rebuild_counts.get(name, 0) == 1
            assert equilibrium_count[0] > equilibrations_before

    observed_read_counts = {
        site_hour: len(curves)
        for site_hour, curves in logical_gate_reads.items()
    }
    assert observed_read_counts == expected_logical_gate_reads, (
        f'observed logical gate reads by site and hour: {observed_read_counts!r}'
    )
    assert all(
        curve == ci_curve_row
        for curves in logical_gate_reads.values()
        for curve in curves
    )
    deterministic_gate_payload(observed)
    # Each committed lunar curve costs one dispatch. Hourly verdicts replay it.
    lunar = 'lunar_mare_low_ti_C0_24h'
    assert freeze_gate_dispatch_counts[lunar] == rebuild_counts[lunar] == len(expected[lunar]), {
        'dispatches': freeze_gate_dispatch_counts,
        'curve_rows': observed.get(lunar),
        'rebuilds': rebuild_counts.get(lunar),
    }
    assert observed == expected


@pytest.fixture
def silica_free_redox_sim(monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data):
    def build():
        sim = _build_freeze_gate_sim(
            vapor_pressure_data, feedstocks_data, setpoints_data,
            enabled=True, liquid_fraction_provider='magemin',
        )
        _install_magemin_subprocess_gate(sim, monkeypatch)
        sim.melt.campaign = CampaignPhase.C4
        sim.melt.temperature_C = 1400.0
        sim.melt.p_total_mbar = 0.2
        sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -8.0
        sim.melt.oxygen_reservoir.reference_T_K = 1673.15
        sim._sync_oxygen_reservoir_mirror()
        sim._reset_redox_source_diagnostics_for_hour()
        ledger = sim.atom_ledger
        ledger.move('remove silica', _CLEANED_MELT_ACCOUNT, 'terminal.offgas', {
            'SiO2': ledger.project_account_kg(_CLEANED_MELT_ACCOUNT)['SiO2'],
        })
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT, {'Fe2O3': 10.0}, material_origin='feedstock',
        )
        sim._project_cleaned_melt_from_atom_ledger()
        gate = sim._establish_melt_redox_gate_authority_for_current_hour()
        assert gate['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
        assert sim.liquid_feo_domain_at(1673.15).reason == 'no_admissible_liquidus_authority'
        return sim

    return build


@pytest.mark.parametrize('positive_margin', [False, True])
def test_crown_na_matches_dosed_reduction_without_liquid_authority(
    silica_free_redox_sim, monkeypatch, positive_margin,
):
    from engines.builtin.metallothermic_step import BuiltinMetallothermicStepProvider
    from simulator.account_ids import CROWN_ACCOUNT

    # The Na/Fe crossover (~1184 C) is below the 1200 C floor. Check the
    # actual refusal first. To exercise a booked source at the same 1400 C
    # gate, give both routes only the favourable Na margin from 1150 C.
    if positive_margin:
        provider = BuiltinMetallothermicStepProvider
        priority = provider._na_thermo_priority

        def favourable_margin(targets, temperature_C, composition_mol):
            order, audit = priority(targets, temperature_C, composition_mol)
            audit['margin'] = priority(targets, 1150.0, composition_mol)[1]['margin']
            return order, audit

        monkeypatch.setattr(provider, '_na_thermo_priority', staticmethod(favourable_margin))

    crown = silica_free_redox_sim()
    dose = silica_free_redox_sim()
    dose.melt.campaign = CampaignPhase.C3_NA
    dose.atom_ledger.load_external_mol(
        'process.reagent_inventory', {'Na': 9.0}, material_origin='feedstock',
    )
    dose.shuttle_Na_inventory_kg = dose._sync_reagent_counter_from_ledger('Na')
    dose._shuttle_inject_Na(
        target_stage='feo_cleanup', liquid_fraction=dose._freeze_gate_liquid_fraction_factor(),
    )
    ledger = crown.atom_ledger
    before = ledger.mol_by_account(_CLEANED_MELT_ACCOUNT)['Fe2O3']
    ledger.load_external_mol(CROWN_ACCOUNT, {'Na': 10.0}, material_origin='feedstock')
    crown._book_crown_exchange({'species': 'Na', 'mol': 1, 'capture_mol': -10}, 0.0)
    after = ledger.mol_by_account(_CLEANED_MELT_ACCOUNT)['Fe2O3']
    if positive_margin:
        assert after < before
    else:
        assert after == before
        assert crown._redox_source_notices_this_hr[-1]['reason'] == 'thermodynamic_margin_nonpositive'
    assert after == pytest.approx(dose.atom_ledger.mol_by_account(_CLEANED_MELT_ACCOUNT)['Fe2O3'])
    assert crown._redox_source_terms_this_hr.get('redox_source:crown_return_Na', 0.0) == pytest.approx(
        -0.5 * (before - after)
    )
    crown._settle_evaporative_redox_after_batch(same_hour_inlet_o2_mol=0.0)
    row = crown._redox_source_breakdown_diagnostic()
    notice, = [n for n in row['notices'] if n['kind'] == 'no_admissible_liquidus_authority']
    assert notice['upper_bound'] is True
    assert row['fe_redox_respeciation']['reason'] == notice['kind']
    assert row['fe_redox_respeciation'].get('o2_credit_mol', 0.0) == 0.0
    assert ledger.assert_balanced()


def test_unreadable_crown_fraction_retains_na(silica_free_redox_sim, monkeypatch):
    from simulator.account_ids import CROWN_ACCOUNT

    sim = silica_free_redox_sim()

    def unavailable(**kwargs):
        raise RuntimeError('no liquid-fraction authority is available')

    monkeypatch.setattr(sim, '_freeze_gate_liquid_fraction_factor', unavailable)
    ledger = sim.atom_ledger
    before = ledger.mol_by_account(_CLEANED_MELT_ACCOUNT)
    ledger.load_external_mol(CROWN_ACCOUNT, {'Na': 10.0}, material_origin='feedstock')
    sim._book_crown_exchange({'species': 'Na', 'mol': 1, 'capture_mol': -10}, 0.0)
    assert ledger.mol_by_account(_CLEANED_MELT_ACCOUNT) == before
    notice = sim._redox_source_notices_this_hr[-1]
    assert notice['kind'] == 'crown_return_unreacted'
    assert 'no liquid-fraction authority' in notice['reason']
    assert ledger.mol_by_account('process.reagent_inventory')['Na'] == pytest.approx(9.0)
    assert ledger.assert_balanced()


def test_reducing_bound_without_liquid_authority(silica_free_redox_sim):
    from simulator.oxygen_buffers import feo_iw_log10_fO2_bar

    sim = silica_free_redox_sim()
    state = sim._compute_native_fe_saturation_extent()['native_fe_state']
    floor = feo_iw_log10_fO2_bar(1673.15, a_feo=state['native_fe_activity'])
    capacity = sim._melt_redox_source_capacity_mol_per_ln_fO2(fO2_log=-8.0, T_K=1673.15)
    to_floor = capacity * (floor + 8.0) * math.log(10.0)
    assert to_floor < 0.0
    label = 'redox_source:test_reduction'
    result = sim._apply_oxygen_reservoir_redox_source_terms({label: 2.0 * to_floor})
    assert result.melt_intrinsic_fO2_log == pytest.approx(floor)
    assert result.redox_source_skipped_terms_mol_o2_equiv[label] == pytest.approx(to_floor)
    notice, = sim._redox_source_breakdown_diagnostic()['notices']
    assert notice['kind'] == 'no_admissible_liquidus_authority'
    assert notice['a_FeO_authority'] == 'extrapolated'
    sim = silica_free_redox_sim()
    label = 'redox_source:test_oxidation'
    result = sim._apply_oxygen_reservoir_redox_source_terms({label: capacity})
    assert result.melt_intrinsic_fO2_log == pytest.approx(-8.0 + 1.0 / math.log(10.0))
    assert label not in result.redox_source_skipped_terms_mol_o2_equiv


def test_native_fe_no_commit_split_suppresses_vapor_route(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False, liquid_fraction_provider='analytical',
    )
    sim.melt.temperature_C = 1600.0
    sim._melt_redox_temperature_shift_is_liquid = lambda *a, **k: True
    sim._re_reference_melt_fO2_to_temperature = lambda *a, **k: None
    sim._compute_native_fe_saturation_extent = lambda: {
        'native_fe_frac': 0.5,
        'native_fe_mol': 1.0,
    }
    sim._compute_fe_redox_split_diagnostic = lambda: {}
    sim._native_fe_partition_diagnostic = lambda mol: {
        'native_fe_vapor_mol': 0.25,
        'native_fe_vapor_capacity_mol_hr': 1.0,
    }
    sim._dispatch_only = lambda *a, **k: IntentResult(
        intent=ChemistryIntent.NATIVE_FE_SATURATION,
        status='refused',
        transition=None,
        diagnostic={'reason_refused': 'test_refusal'},
    )
    sim._project_cleaned_melt_from_atom_ledger = lambda: None
    sim._project_drain_tap_from_atom_ledger = lambda: None
    route_calls: list[float] = []
    sim._route_native_fe_vapor_to_condensation = (
        lambda mol, **k: route_calls.append(mol) or {}
    )

    diagnostic = sim._apply_native_fe_saturation_split(sample_time_h=1.0)

    assert route_calls == []
    assert diagnostic['native_fe_event_status'] == 'refused'
    partition = diagnostic['native_fe_partition']
    assert partition['native_fe_split_commit_status'] == 'refused'
    assert partition['native_fe_vapor_route_status'] == (
        'suppressed_no_committed_split'
    )
    assert partition['native_fe_vapor_route_suppressed_mol'] == pytest.approx(0.25)
    assert partition['native_fe_vapor_mol'] == pytest.approx(0.0)


def test_native_fe_vapor_only_route_survives_no_tap_proposal(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False, liquid_fraction_provider='analytical',
    )
    sim.melt.temperature_C = 1600.0
    sim._melt_redox_temperature_shift_is_liquid = lambda *a, **k: True
    sim._re_reference_melt_fO2_to_temperature = lambda *a, **k: None
    sim._compute_native_fe_saturation_extent = lambda: {
        'native_fe_frac': 0.5,
        'native_fe_mol': 1.0,
    }
    sim._compute_fe_redox_split_diagnostic = lambda: {}
    sim._native_fe_partition_diagnostic = lambda mol: {
        'native_fe_vapor_mol': 0.25,
        'native_fe_vapor_capacity_mol_hr': 1.0,
    }
    sim._dispatch_only = lambda *a, **k: IntentResult(
        intent=ChemistryIntent.NATIVE_FE_SATURATION,
        status='ok',
        transition=None,
        diagnostic={'routed_fe_vapor_mol': 0.25},
    )
    sim._project_cleaned_melt_from_atom_ledger = lambda: None
    sim._project_drain_tap_from_atom_ledger = lambda: None
    route_calls: list[float] = []

    def route_vapor(mol, **kwargs):
        route_calls.append(mol)
        return {
            'native_fe_vapor_route_status': 'committed',
            'native_fe_vapor_mol': mol,
            'native_fe_condensed_kg': 0.0,
            'native_fe_uncondensed_mol': 0.0,
            'native_fe_overhead_o2_mol': 0.0,
        }

    sim._route_native_fe_vapor_to_condensation = route_vapor

    diagnostic = sim._apply_native_fe_saturation_split(sample_time_h=1.0)

    assert route_calls == [pytest.approx(0.25)]
    assert diagnostic['native_fe_event_status'] == 'ok'
    assert diagnostic['native_fe_event_reason'] == (
        'native_fe_vapor_route_applied_without_tap_split'
    )
    partition = diagnostic['native_fe_partition']
    assert partition['native_fe_split_commit_status'] == 'no_commit'
    assert partition['native_fe_vapor_route_status'] == 'committed'
    assert partition['native_fe_vapor_mol'] == pytest.approx(0.25)
    assert partition['native_fe_vapor_route_suppressed_mol'] == pytest.approx(0.0)


def test_native_fe_transitionless_route_requires_explicit_mol_native_attribution(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data, feedstocks_data, setpoints_data, enabled=False, liquid_fraction_provider='analytical',
    )
    sim.melt.temperature_C = 1600.0
    sim._melt_redox_temperature_shift_is_liquid = lambda *a, **k: True
    sim._re_reference_melt_fO2_to_temperature = lambda *a, **k: None
    sim._compute_native_fe_saturation_extent = lambda: {
        'native_fe_frac': 0.5, 'native_fe_mol': 1.0,
    }
    sim._compute_fe_redox_split_diagnostic = lambda: {}
    sim._native_fe_partition_diagnostic = lambda mol: {
        'native_fe_vapor_mol': 0.25,
        'native_fe_vapor_capacity_mol_hr': 1.0,
    }
    sim._dispatch_only = lambda *a, **k: IntentResult(
        intent=ChemistryIntent.NATIVE_FE_SATURATION,
        status='ok',
        transition=None,
        diagnostic={},
    )
    sim._project_cleaned_melt_from_atom_ledger = lambda: None
    sim._project_drain_tap_from_atom_ledger = lambda: None
    sim._route_native_fe_vapor_to_condensation = lambda *a, **k: pytest.fail(
        'unattributed transitionless vapor must not route'
    )

    diagnostic = sim._apply_native_fe_saturation_split(sample_time_h=1.0)

    partition = diagnostic['native_fe_partition']
    assert partition['native_fe_vapor_route_status'] == (
        'suppressed_no_committed_split'
    )
    assert partition['native_fe_vapor_route_suppressed_mol'] == pytest.approx(0.25)


def test_native_fe_error_without_transition_refuses_before_vapor_mutation(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False, liquid_fraction_provider='analytical',
    )
    sim.melt.temperature_C = 1600.0
    sim._melt_redox_temperature_shift_is_liquid = lambda *a, **k: True
    sim._re_reference_melt_fO2_to_temperature = lambda *a, **k: None
    sim._compute_native_fe_saturation_extent = lambda: {
        'native_fe_frac': 0.5,
        'native_fe_mol': 1.0,
    }
    sim._compute_fe_redox_split_diagnostic = lambda: {}
    sim._native_fe_partition_diagnostic = lambda mol: {
        'native_fe_vapor_mol': 0.25,
        'native_fe_vapor_capacity_mol_hr': 1.0,
    }
    # `not_converged`, not `error`: the scenario is "engine answered without a
    # usable result", and `error` is not in the kernel status vocabulary
    # (INTENT_RESULT_STATUSES) so IntentResult now rejects it at construction.
    # Behaviour under test is unchanged -- core.py maps split_commit_status
    # == 'refused' to the refusal event and EVERYTHING ELSE to 'no_commit', so
    # any legal non-refused token drives the same branch this test asserts.
    # Deliberately NOT 'refused' (the sibling test at :190 covers that path) and
    # deliberately NOT 'unavailable', which would mean the engine was absent
    # rather than dispatched-and-inconclusive.
    sim._dispatch_only = lambda *a, **k: IntentResult(
        intent=ChemistryIntent.NATIVE_FE_SATURATION,
        status='not_converged',
        transition=None,
        diagnostic={'reason': 'test_engine_error'},
    )
    sim._project_cleaned_melt_from_atom_ledger = lambda: None
    sim._project_drain_tap_from_atom_ledger = lambda: None
    route_calls: list[float] = []
    sim._route_native_fe_vapor_to_condensation = (
        lambda mol, **k: route_calls.append(mol) or {}
    )
    balances_before = sim.atom_ledger.mol_by_account()
    transitions_before = tuple(sim.atom_ledger.transitions)

    diagnostic = sim._apply_native_fe_saturation_split(sample_time_h=1.0)

    assert route_calls == []
    assert sim.atom_ledger.mol_by_account() == balances_before
    assert tuple(sim.atom_ledger.transitions) == transitions_before
    assert diagnostic['native_fe_event_status'] == 'no_commit'
    assert diagnostic['native_fe_event_reason'] == 'test_engine_error'
    partition = diagnostic['native_fe_partition']
    # Echoes whatever non-refusal token the engine returned; see the dispatch
    # stub above for why that is `not_converged` and not `error`. The BEHAVIOUR
    # this test guards is unchanged and is pinned by the two asserts above:
    # native_fe_event_status stays 'no_commit' and no ledger mutation occurs.
    assert partition['native_fe_split_commit_status'] == 'not_converged'
    assert partition['native_fe_vapor_route_status'] == (
        'suppressed_no_committed_split'
    )
    assert partition['native_fe_vapor_route_suppressed_mol'] == pytest.approx(0.25)
    assert partition['native_fe_vapor_mol'] == pytest.approx(0.0)


def _install_freeze_gate_curve(
    sim,
    *,
    path: tuple[tuple[float, float], ...] | None = None,
) -> None:
    curve = {
        'source': 'test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    if path is not None:
        curve['path'] = path
    curve = _freeze_gate_curve_fixture(sim, curve)
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        curve,
    )
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    # Measured zero: this fixture curve did not execute a flagged law.
    # Omitting the field makes the core reader recompute it.
    record['law_disclosures'] = []
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }


# 0.5.3 Phase A1 (2026-05-28): under finite-headspace default-on, the
# _calculate_evaporation call chain reads _commanded_pO2_bar →
# _overhead_gas_equilibrium_diagnostic → _dispatch_only(OVERHEAD_GAS_EQUILIBRIUM).
# The freeze-gate tests below monkeypatch _dispatch_only with mock
# evaporation/gate/liquidus stubs; they now also need to absorb the
# OVERHEAD_GAS_EQUILIBRIUM diagnostic dispatch (empty diagnostic is fine —
# _commanded_pO2_bar falls back to the vacuum floor in HARD_VACUUM, which
# matches the test sims' default atmosphere). The mass-balance / freeze-gate
# behavior under test is unchanged by the empty pO2 diagnostic; this is a
# pure test-plumbing patch, NOT a freeze-gate physics shift.
_OVERHEAD_GAS_EQUILIBRIUM_STUB = SimpleNamespace(
    status='ok',
    diagnostic={},
)


def test_freeze_gate_default_off_leaves_evaporation_flux_unchanged(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )
    sim.melt.temperature_C = 900.0
    calls = []

    def fake_dispatch(intent, *args, **kwargs):
        calls.append(intent)
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 7.5}},
            )
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            # 0.5.3 Phase A1: finite-headspace default-on routes pO2 through
            # the diagnostic. Empty diagnostic → vacuum-floor pO2; the
            # freeze-gate physics under test is unaffected.
            return _OVERHEAD_GAS_EQUILIBRIUM_STUB
        raise AssertionError(f'unexpected liquidus dispatch: {intent}')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    flux = sim._calculate_evaporation(_equilibrium())

    assert sim._freeze_gate_enabled() is False
    # 0.5.3 Phase A1: under finite-headspace default-on, the dispatch list
    # additionally includes OVERHEAD_GAS_EQUILIBRIUM (called from
    # _commanded_pO2_bar → _overhead_gas_equilibrium_diagnostic). The
    # EVAPORATION_FLUX call still happens once. Filter to the
    # gate-relevant intent to keep the freeze-gate-default-off
    # assertion: no liquidus/gate calls fire when the gate is OFF.
    assert ChemistryIntent.EVAPORATION_FLUX in calls
    assert ChemistryIntent.GATE_LIQUID_FRACTION not in calls
    assert ChemistryIntent.SILICATE_LIQUIDUS not in calls
    assert flux.species_kg_hr['Na'] == pytest.approx(7.5)


@pytest.mark.parametrize(
    ('diagnostic', 'expected_reason'),
    [
        pytest.param(
            {'missing_transport_parameters': {'SiO': {}}},
            'missing Chapman-Enskog transport parameters for sampled species: SiO',
            id='missing-transport-alone',
        ),
        pytest.param(
            {'missing_alpha': {'CrO2': {}, 'CrO': {}}},
            # Artificial unavailable provider output gets the generic refusal;
            # absent measured alpha alone now predicts proxy/upper-bound flux.
            'evaporation_flux_unavailable',
            id='missing-alpha-alone',
        ),
        pytest.param(
            {
                'reason': 'viscous_p_bulk_transport_out_of_domain',
                'missing_transport_parameters': {'SiO': {}},
            },
            'viscous_p_bulk_transport_out_of_domain',
            id='primary-reason-with-missing-transport',
        ),
    ],
)
def test_evaporation_missing_data_raises_typed_refusal(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    diagnostic,
    expected_reason,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data, feedstocks_data, setpoints_data, enabled=False,
    )
    sim.melt.temperature_C = 1600.0

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='unavailable',
                diagnostic={
                    'evaporation_flux_kg_hr': {},
                    **diagnostic,
                },
            )
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            return _OVERHEAD_GAS_EQUILIBRIUM_STUB
        raise AssertionError(f'unexpected dispatch: {intent}')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    with pytest.raises(EvaporationFluxRefusal) as exc:
        sim._calculate_evaporation(_equilibrium())

    assert exc.value.reason == expected_reason
    assert str(exc.value) == expected_reason
    for key, value in diagnostic.items():
        assert exc.value.diagnostic[key] == value
        assert sim._last_evaporation_flux_diagnostic[key] == value


def test_freeze_gate_enabled_uses_ec_table_zero_mush_full(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    gate_calls = 0

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 10.0}},
            )
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            gate_calls += 1
            return SimpleNamespace(
                status='ok',
                diagnostic={
                    'backend_status': 'ok',
                    'solidus_T_C': 1000.0,
                    'liquidus_T_C': 1300.0,
                    'liquid_fraction_path': (
                        {'temperature_C': 1000.0, 'liquid_fraction': 0.0},
                        {'temperature_C': 1150.0, 'liquid_fraction': 0.5},
                        {'temperature_C': 1300.0, 'liquid_fraction': 1.0},
                    ),
                },
            )
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            # 0.5.3 Phase A1: finite-headspace default-on routes pO2
            # through the diagnostic; empty stub → vacuum-floor pO2.
            return _OVERHEAD_GAS_EQUILIBRIUM_STUB
        raise AssertionError(f'unexpected dispatch: {intent}')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    rates = []
    factors = []
    interval_zeros = []
    for temperature_C in (950.0, 1150.0, 1400.0):
        sim.melt.temperature_C = temperature_C
        flux = sim._calculate_evaporation(_equilibrium())
        rates.append(flux.species_kg_hr.get('Na', 0.0))
        factors.append(sim._last_freeze_gate_diagnostic['liquid_fraction'])
        interval_zeros.append(
            getattr(flux, 'wall_supply_interval_physical_zero', None)
        )

    assert rates == pytest.approx([0.0, 5.0, 10.0])
    assert interval_zeros[0] == {
        'reason': 'frozen_before_evaporation',
        'evidence': 'authorized_zero',
    }
    assert interval_zeros[1] is None
    assert interval_zeros[2] is None
    assert factors == pytest.approx([0.0, 0.5, 1.0])
    assert rates == sorted(rates)
    assert gate_calls == 1
    assert sim._freeze_gate_cache_rebuild_count == 1
    assert sim._last_freeze_gate_diagnostic['source'] == (
        'gate_liquid_fraction'
    )


def test_freeze_gate_dispatches_intrinsic_fo2_to_declared_gate(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _configure_kernel_liquidus_authority(sim, monkeypatch)
    sim.melt.temperature_C = 1150.0
    sim.backend.find_liquidus_solidus = None
    expected_fO2 = sim._compute_intrinsic_melt_fO2()
    captured = []

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 10.0}},
            )
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            captured.append((intent, kwargs))
            return SimpleNamespace(
                status='ok',
                diagnostic={'solidus_T_C': 1000.0, 'liquidus_T_C': 1300.0},
            )
        if intent is ChemistryIntent.SILICATE_LIQUIDUS:
            captured.append((intent, kwargs))
            return SimpleNamespace(
                status='ok',
                diagnostic={
                    'backend_status': 'ok',
                    'solidus_T_C': 1000.0,
                    'liquidus_T_C': 1300.0,
                },
            )
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            # 0.5.3 Phase A1: finite-headspace default-on routes pO2
            # through the diagnostic; empty stub → vacuum-floor pO2.
            return _OVERHEAD_GAS_EQUILIBRIUM_STUB
        raise AssertionError(f'unexpected dispatch: {intent}')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    flux = sim._calculate_evaporation(_equilibrium())

    assert flux.species_kg_hr['Na'] == pytest.approx(5.0)
    assert [intent for intent, _ in captured] == [
        ChemistryIntent.GATE_LIQUID_FRACTION,
    ]
    for _, kwargs in captured:
        assert kwargs['fO2_log'] == expected_fO2
        assert kwargs['fe_redox_policy'] == 'intrinsic'


@pytest.mark.parametrize(
    'composition_wt_pct',
    [
        {'SiO2': 29.999, 'MgO': 50.001, 'FeO': 20.0},
        {'SiO2': 79.9, 'MgO': 19.6, 'MnO': 0.5},
    ],
)
def test_magemin_freeze_gate_curve_keeps_provider_warning_and_flags(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    composition_wt_pct,
):
    from simulator.reduced_real_determinism import (
        _curve_from_payload,
        _curve_payload,
    )

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    composition_mol = {
        species: amount / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        composition_mol,
        source='d-447 provider diagnostic pin',
        material_origin='feedstock',
    )
    sim.atom_ledger = ledger
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)

    record = sim._freeze_gate_curve_record()
    curve = record['curve']
    expected_band = {'sio2_wt_pct': [30.0, 80.0]}
    assert curve['authority'] == 'extrapolated'
    assert curve['certified_band'] == expected_band
    assert any(
        'authority=extrapolated' in warning
        for warning in curve['gate_provider_warnings']
    )
    if composition_wt_pct['SiO2'] == 79.9:
        assert any(
            'MnO' not in evaluated
            for evaluated in trace['evaluated_compositions']
        )
        assert any(
            evaluated.get('SiO2') == pytest.approx(79.9 / 99.5 * 100.0)
            for evaluated in trace['domain_gate_inputs']
        )
        assert trace['provider_diagnostics'][0]['authority'] == 'extrapolated'
        projected_diagnostic = trace['provider_diagnostics'][0][
            'backend_diagnostics'
        ][
            'projected_liquidus_diagnostics'
        ]
        assert projected_diagnostic['authority'] == 'extrapolated'
        assert projected_diagnostic['certified_band'] == expected_band

    payload = _curve_payload(curve)
    assert payload['authority'] == 'extrapolated'
    assert payload['certified_band'] == expected_band
    assert _curve_from_payload(payload)['certified_band'] == expected_band

    sim._melt_redox_liquidus_gate_record()
    redox_diagnostic = sim._last_melt_redox_liquidus_gate_diagnostic
    assert redox_diagnostic['authority'] == 'extrapolated'
    assert redox_diagnostic['certified_band'] == expected_band
    sim._freeze_gate_liquid_fraction_factor(gate_authority=curve)
    snapshot = sim._make_snapshot()
    assert snapshot.liquid_fraction_gate['evaporation']['authority'] == (
        'extrapolated'
    )
    assert snapshot.liquid_fraction_gate['evaporation']['certified_band'] == (
        expected_band
    )


def test_magemin_ferric_fold_flags_the_evaluated_freeze_gate_bulk(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    composition_wt_pct = {
        'SiO2': 79.9,
        'MgO': 10.1,
        'Fe2O3': 10.0,
    }
    composition_mol = {
        species: amount / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        composition_mol,
        source='d-447 ferric-fold evaluated-bulk regression',
        material_origin='feedstock',
    )
    sim.atom_ledger = ledger
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)

    curve = sim._freeze_gate_curve_record()['curve']

    expected_band = {'sio2_wt_pct': [30.0, 80.0]}
    assert any(
        evaluated.get('SiO2', 0.0) > 80.0
        for evaluated in trace['evaluated_compositions']
    )
    assert curve['authority'] == 'extrapolated'
    assert curve['certified_band'] == expected_band
    provider_diagnostic = trace['provider_diagnostics'][0]
    assert provider_diagnostic['authority'] == 'extrapolated'
    assert provider_diagnostic['certified_band'] == expected_band
    assert provider_diagnostic['backend_diagnostics']['authority'] == (
        'extrapolated'
    )
    assert provider_diagnostic['backend_diagnostics']['certified_band'] == (
        expected_band
    )


def test_same_hour_magemin_pin_redispatches_after_char_crosses_silica_band(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.account_ids import SOLID_CHAR_CARBON_ACCOUNT
    from simulator.core import CHAR_SPECIES, FEO_CHAR_REDUCTION_MIN_T_C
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
            'magemin', 'ig', 'magemin-ig-r1', 'subprocess'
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
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external(
        _CLEANED_MELT_ACCOUNT,
        {'SiO2': 79.9, 'FeO': 20.1},
        source='d-447 current-hour pin regression melt',
        material_origin='feedstock',
    )
    # From 100 kg, 79.9 kg SiO2 exceeds 80 wt% after the melt loses 0.125 kg.
    # FeO + C -> Fe + CO removes 28.010 g of CO per mol extent; 0.10 kg C
    # supplies 8.326 mol and removes 0.233 kg CO, enough to cross the band.
    ledger.load_external(
        SOLID_CHAR_CARBON_ACCOUNT,
        {CHAR_SPECIES: 0.10},
        source='d-447 current-hour pin regression char',
        material_origin='reagent',
    )
    sim.atom_ledger = ledger
    sim._chem_kernel = sim._build_chemistry_kernel()
    sim._project_cleaned_melt_from_atom_ledger()
    sim.melt.temperature_C = FEO_CHAR_REDUCTION_MIN_T_C + 100.0
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)

    first_record = sim._freeze_gate_curve_record()
    assert first_record['curve']['source'].startswith('gate_liquid_fraction')
    sim._establish_melt_redox_gate_authority_for_current_hour()
    dispatches_before_reduction = len(trace['provider_diagnostics'])
    assert dispatches_before_reduction == 1

    reduction = sim._apply_char_feo_reduction()
    assert reduction['extent_mol'] > 0.0
    assert sim.melt.composition_wt_pct()['SiO2'] > 80.0

    # The fixture is at 800 °C, below its mocked 1000 °C solidus; resolving
    # the crossed bulk must still redispatch while the liquid fraction is 0.
    assert sim._freeze_gate_liquid_fraction_factor() == pytest.approx(0.0)
    assert len(trace['provider_diagnostics']) > dispatches_before_reduction
    curve = sim._freeze_gate_liquid_fraction_cache['curve']
    assert curve['authority'] == 'extrapolated'
    assert curve['certified_band'] == {'sio2_wt_pct': [30.0, 80.0]}


@pytest.mark.parametrize(
    ('composition_wt_pct', 'expected_reasons'),
    (
        ({'MgO': 100.0}, {'silicate_window'}),
        ({'MnO': 100.0}, {'silicate_window'}),
        ({}, {'silicate_window', 'major_sum'}),
    ),
    ids=('zero-silica-mgo', 'no-positive-ig-mno', 'empty-cleaned-account'),
)
def test_same_hour_magemin_pin_never_resurrects_a_refused_bulk(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    composition_wt_pct,
    expected_reasons,
):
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
            'magemin', 'ig', 'magemin-ig-r1', 'subprocess'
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

    def load_bulk(composition, source):
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition.items()
        }
        if composition_mol:
            ledger.load_external_mol(
                _CLEANED_MELT_ACCOUNT,
                composition_mol,
                source=source,
                material_origin='feedstock',
            )
        sim.atom_ledger = ledger
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim._project_cleaned_melt_from_atom_ledger()

    load_bulk(
        {'SiO2': 60.0, 'MgO': 40.0},
        'same-hour pin valid baseline',
    )
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)
    successful = sim._freeze_gate_curve_record()['curve']
    current_verdict, submitted_bulk_passes = (
        sim._melt_redox_gate_current_pin_verdict()
    )
    assert submitted_bulk_passes
    assert current_verdict.silica_verdict == 'in_band'
    sim._establish_melt_redox_gate_authority_for_current_hour()
    assert sim._melt_redox_gate_verdict_matches_current()
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    unknown_identity = MAGEMinDomainIdentity(
        'unknown', 'unknown', None, None,
    )
    assert not sim._melt_redox_gate_pin_verdicts_match(
        unknown_identity,
        unknown_identity,
    )
    assert len(trace['provider_diagnostics']) == 1

    load_bulk(composition_wt_pct, 'same-hour pin refused current bulk')
    if composition_wt_pct:
        outcome = sim._establish_melt_redox_gate_authority_for_current_hour()
    else:
        with pytest.raises(EvaporationFluxRefusal) as refusal_error:
            sim._establish_melt_redox_gate_authority_for_current_hour()
        assert not isinstance(refusal_error.value.__cause__, MeltCompositionError)
        outcome = None

    if outcome is not None:
        assert len(trace['provider_diagnostics']) == 2
        assert outcome is not successful
        assert outcome != successful
        refusal = outcome.get('gate_provider_refusal')
        assert isinstance(refusal, dict)
        assert refusal['reason'] in expected_reasons

    sim._clear_melt_redox_gate_authority_for_completed_hour(
        int(sim.melt.hour)
    )
    if outcome is None:
        with pytest.raises(EvaporationFluxRefusal) as fresh_refusal:
            sim._freeze_gate_curve_record()
        assert not isinstance(fresh_refusal.value.__cause__, MeltCompositionError)
    else:
        # The remembered refusal answers the same bulk without a dispatch.
        # Without it a live dispatch must refuse again.
        for disposition, dispatches in (('memo-hit', 2), ('live', 3)):
            fresh_record = sim._freeze_gate_curve_record()
            assert fresh_record['disposition'] == disposition
            assert len(trace['provider_diagnostics']) == dispatches
            assert fresh_record['curve'] != successful
            assert fresh_record['curve']['gate_provider_refusal']['reason'] in (
                expected_reasons
            )
            sim._freeze_gate_liquid_fraction_cache = None


def test_same_hour_liquid_feo_refresh_propagates_and_retries_refusal(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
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
            'magemin', 'ig', 'magemin-ig-r1', 'subprocess'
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

    def load_bulk(composition, source):
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition.items()
        }
        if composition_mol:
            ledger.load_external_mol(
                _CLEANED_MELT_ACCOUNT,
                composition_mol,
                source=source,
                material_origin='feedstock',
            )
        sim.atom_ledger = ledger
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim._project_cleaned_melt_from_atom_ledger()

    load_bulk({'SiO2': 60.0, 'MgO': 40.0}, 'same-hour FeO pin baseline')
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)
    sim._establish_melt_redox_gate_authority_for_current_hour()
    sim.liquid_feo_domain_at(1400.0 + 273.15)
    pinned = sim._melt_redox_gate_authority_this_tick
    calls_before_refusal = len(trace['provider_diagnostics'])

    load_bulk({}, 'same-hour FeO pin refused replacement')
    for _ in range(2):
        with pytest.raises(EvaporationFluxRefusal):
            sim.liquid_feo_domain_at(1400.0 + 273.15)
        assert sim._melt_redox_gate_authority_this_tick is pinned
    assert len(trace['provider_diagnostics']) == calls_before_refusal + 2


def test_same_hour_floor_fallback_pin_rechecks_projection_threshold_verdict(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.engine_pool import EngineWorkerTimeout

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    _install_magemin_subprocess_gate(sim, monkeypatch)

    def load_bulk(composition, source):
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            composition_mol,
            source=source,
            material_origin='feedstock',
        )
        sim.atom_ledger = ledger
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim._project_cleaned_melt_from_atom_ledger()

    load_bulk(
        {'SiO2': 50.0, 'MgO': 49.001, 'P2O5': 0.999},
        'floor pin projection-threshold baseline',
    )
    successful = sim._freeze_gate_curve_record()
    assert successful['curve'].get('gate_provider_refusal') is None
    last_good_identity = sim._freeze_gate_last_good_curve[
        'magemin_domain_identity'
    ]
    assert last_good_identity is not None, (
        sim._freeze_gate_last_good_curve['curve'],
        sim._freeze_gate_current_magemin_domain_identity,
    )
    assert last_good_identity.projection_threshold_verdict == 'clear'

    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    backend = provider._backend
    timeout_calls = []

    def timeout_worker(**kwargs):
        timeout_calls.append(kwargs['bulk_projection'].composition_wt_pct)
        raise EngineWorkerTimeout('MAGEMin worker', 0.01, phase='job')

    monkeypatch.setattr(backend, '_call_magemin', timeout_worker)
    # Force a real provider call while preserving the successful last-good
    # record. The timeout fallback fills the real held slot for this request.
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()
    held_record = sim._freeze_gate_curve_record()
    assert len(timeout_calls) == 2
    assert held_record['curve']['gate_provider_refusal'][
        'qualification'
    ] == 'held_last_good_curve'
    held_identity = sim._freeze_gate_held_curve_record['domain_identity']
    assert held_identity.matches(last_good_identity)

    load_bulk(
        {'SiO2': 50.0, 'MgO': 48.999, 'P2O5': 1.001},
        'floor pin projection-threshold crossing',
    )
    crossing_record = sim._freeze_gate_curve_record()
    assert crossing_record['curve'] != held_record['curve']
    assert crossing_record['curve'].get('gate_provider_refusal', {}).get(
        'qualification'
    ) != 'held_last_good_curve'
    current_identity = sim._freeze_gate_current_magemin_domain_identity
    assert current_identity.projection_threshold_verdict == 'refused'
    assert not current_identity.matches(held_identity)


@pytest.mark.parametrize('pin_kind', ('mapping', 'floor'))
def test_same_hour_resolver_rejects_stale_mapping_and_floor_pins(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    pin_kind,
):
    from simulator.core import _MeltRedoxLiquidusFloorFallback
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
            'magemin', 'ig', 'magemin-ig-r1', 'subprocess'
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
    monkeypatch.setattr(sim, '_pt0_store', lambda: None, raising=False)

    def load_bulk(silica_wt_pct, source):
        composition = {
            'SiO2': silica_wt_pct,
            'MgO': 100.0 - silica_wt_pct,
        }
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            composition_mol,
            source=source,
            material_origin='feedstock',
        )
        sim.atom_ledger = ledger
        sim._chem_kernel = sim._build_chemistry_kernel()
        sim._project_cleaned_melt_from_atom_ledger()

    load_bulk(79.999, 'hourly pin in-band silica verdict')
    if pin_kind == 'floor':
        original_curve_record = sim._freeze_gate_curve_record

        def unavailable_curve_record(**_kwargs):
            raise ProviderUnavailableError('liquidus unavailable for pin fixture')

        sim._melt_redox_gate_current_pin_verdict()
        monkeypatch.setattr(
            sim,
            '_freeze_gate_curve_record',
            unavailable_curve_record,
        )
        stale_pin = sim._melt_redox_liquidus_gate_curve()
        monkeypatch.setattr(
            sim,
            '_freeze_gate_curve_record',
            original_curve_record,
        )
        assert isinstance(stale_pin, _MeltRedoxLiquidusFloorFallback)
    else:
        sim._freeze_gate_curve_record()
        sim._establish_melt_redox_gate_authority_for_current_hour()
        stale_pin = sim._melt_redox_gate_authority_this_tick
        assert isinstance(stale_pin, dict)
        assert sim._melt_redox_gate_record_is_admitted(stale_pin)
    stale_identity = sim._freeze_gate_current_magemin_domain_identity
    if pin_kind == 'mapping':
        stale_identity = sim._melt_redox_gate_authority_tick_verdict_identity
    assert stale_identity.projection_threshold_verdict == 'clear'
    assert sim._melt_redox_gate_pin_verdicts_match(
        stale_identity,
        stale_pin.verdict_identity if pin_kind == 'floor' else stale_identity,
    )
    sim._melt_redox_gate_authority_this_tick = stale_pin
    sim._melt_redox_gate_authority_tick_hour = int(sim.melt.hour)
    sim._melt_redox_gate_authority_tick_verdict_identity = stale_identity

    load_bulk(80.001, 'hourly pin extrapolated silica verdict')
    record_resolutions = []
    original_resolve_record = sim._melt_redox_liquidus_gate_record

    def track_record_resolution(**kwargs):
        record_resolutions.append(dict(kwargs))
        return original_resolve_record(**kwargs)

    monkeypatch.setattr(
        sim,
        '_melt_redox_liquidus_gate_record',
        track_record_resolution,
    )
    try:
        resolved = sim._resolved_melt_redox_gate_authority()
    except EvaporationFluxRefusal:
        resolved = None

    assert record_resolutions
    assert resolved is not stale_pin
    assert not sim._melt_redox_gate_pin_verdicts_match(
        sim._freeze_gate_current_magemin_domain_identity,
        stale_identity,
    )
    assert sim._freeze_gate_current_magemin_domain_identity.silica_verdict == (
        'extrapolated'
    )
    assert sim._melt_redox_gate_authority_tick_hour == int(sim.melt.hour)
    assert sim._melt_redox_gate_pin_verdicts_match(
        sim._freeze_gate_current_magemin_domain_identity,
        sim._melt_redox_gate_authority_tick_verdict_identity,
    )


def test_pin_verdict_uses_domain_identity_and_skips_non_magemin(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    current = MAGEMinDomainIdentity(
        'extrapolated', 'clear', (30.0, 80.0), 'first diagnostic detail',
    )
    different_reason = MAGEMinDomainIdentity(
        'extrapolated', 'clear', (30.0, 80.0), 'second diagnostic detail',
    )
    assert current.matches(MAGEMinDomainIdentity(
        'extrapolated', 'clear', (30.0, 80.0), 'first diagnostic detail',
    ))
    assert not sim._melt_redox_gate_pin_verdicts_match(
        current,
        different_reason,
    )
    refused = MAGEMinDomainIdentity(
        'extrapolated', 'refused', (30.0, 80.0), 'same refusal reason',
    )
    assert refused.matches(refused)
    assert sim._melt_redox_gate_pin_verdicts_match(refused, refused)
    assert not sim._melt_redox_gate_pin_verdicts_match(
        refused,
        MAGEMinDomainIdentity(
            'extrapolated', 'refused', (30.0, 80.0), 'different refusal reason',
        ),
    )
    assert not sim._melt_redox_gate_pin_verdicts_match(
        current,
        MAGEMinDomainIdentity(
            'extrapolated', 'refused', (30.0, 80.0), 'first diagnostic detail',
        ),
    )
    assert not sim._melt_redox_gate_pin_verdicts_match(
        current,
        MAGEMinDomainIdentity(
            'extrapolated', 'clear', (31.0, 80.0), 'first diagnostic detail',
        ),
    )

    sim._liquid_fraction_provider = 'alphamelts'
    assert sim._melt_redox_gate_pin_verdicts_match(
        None,
        None,
    )


def test_same_hour_live_pin_survives_memo_admission_rejection(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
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
            'magemin', 'ig', 'magemin-ig-r1', 'subprocess'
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
    from simulator.engine_binding_admission import (
        GateCurveEvidence,
        write_gate_curve_memo_record,
    )

    calls = []
    record = write_gate_curve_memo_record(
        sim,
        {
            'source': 'test_live_gate_curve',
            'solidus_T_C': 1000.0,
            'liquidus_T_C': 1700.0,
            'path': ((1000.0, 0.0), (1700.0, 1.0)),
        },
        evidence=GateCurveEvidence('a' * 64, False),
        provider_outcome='produced',
    )

    def live_record(**_kwargs):
        calls.append(None)
        return record

    monkeypatch.setattr(sim, '_melt_redox_liquidus_gate_record', live_record)
    monkeypatch.setattr(
        sim,
        '_melt_redox_gate_record_is_admitted',
        lambda *_args, **_kwargs: False,
    )

    curve = sim._establish_melt_redox_gate_authority_for_current_hour()
    authority = sim._melt_redox_gate_authority_this_tick
    assert isinstance(authority, dict)
    assert curve is authority['curve']
    assert calls == [None]

    assert sim._resolved_melt_redox_gate_authority() is curve
    assert calls == [None]


@pytest.mark.parametrize("failure_mode", ("success", "timeout", "failed"))
def test_retained_liquid_feo_curve_is_rejected_after_domain_identity_changes(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    failure_mode,
):
    from simulator.engine_pool import EngineWorkerTimeout
    from simulator.physical_constants import MBAR_PER_BAR

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)

    def set_bulk(silica_wt_pct):
        composition_wt_pct = {
            'SiO2': silica_wt_pct,
            'MgO': 90.0 - silica_wt_pct,
            'FeO': 10.0,
        }
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            composition_mol,
            source='r23 retained liquid-FeO identity regression',
            material_origin='feedstock',
        )
        sim.atom_ledger = ledger
        return composition_wt_pct

    set_bulk(79.999)
    record = sim._freeze_gate_curve_record()
    sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=sim._freeze_gate_redox_key_fO2_log(
            fO2_log=float(sim._current_melt_redox_fO2_log()),
        ),
    )
    retained_identity = sim._freeze_gate_current_magemin_domain_identity
    sim._liquid_feo_resolved_curve_hour = int(sim.melt.hour)
    sim._liquid_feo_resolved_curve = record['curve']
    sim._liquid_feo_resolved_curve_domain_identity = retained_identity

    current_bulk = set_bulk(80.001)
    changed_key, _reason = sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(sim.melt.p_total_mbar) / MBAR_PER_BAR,
        fO2_log=sim._freeze_gate_redox_key_fO2_log(
            fO2_log=float(sim._current_melt_redox_fO2_log()),
        ),
    )
    assert not changed_key.magemin_domain_identity.matches(retained_identity)
    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    timeout_calls = []

    def timeout_worker(**kwargs):
        timeout_calls.append(kwargs['bulk_projection'].composition_wt_pct)
        raise EngineWorkerTimeout('MAGEMin worker', 0.01, phase='job')

    if failure_mode == 'timeout':
        monkeypatch.setattr(provider._backend, '_call_magemin', timeout_worker)
    elif failure_mode == 'failed':
        trace['fail'] = True
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()

    def activity_read():
        return sim._native_fe_saturation_state(
            current_bulk,
            fe3_over_sigma_fe=0.1,
            T_K=1800.0 + 273.15,
            pressure_bar=float(sim.melt.p_total_mbar) / MBAR_PER_BAR,
            fO2_log=float(sim._current_melt_redox_fO2_log()),
        )

    for _read_number in (1, 2):
        activity = activity_read()
        notices = activity.get('notices', ())
        identity_notice = next(
            (
                notice
                for notice in notices
                if notice.get('kind') == 'magemin_domain_identity'
            ),
            None,
        )
        assert sim._freeze_gate_current_magemin_domain_identity.silica_verdict == (
            'extrapolated'
        )
        resolved_curve = sim._liquid_feo_resolved_curve
        if (
            isinstance(resolved_curve, dict)
            and isinstance(resolved_curve.get('curve'), dict)
        ):
            resolved_curve = resolved_curve['curve']
        resolved_source = (
            resolved_curve.get('source')
            if isinstance(resolved_curve, dict)
            else None
        )
        if resolved_source == (
            'gate_liquid_fraction:fallback:alphamelts-diagnostic'
        ):
            assert identity_notice is None
            assert float(resolved_curve['liquidus_T_C']) < 1800.0
            liquid_domain = sim.liquid_feo_domain_at(1800.0 + 273.15)
            assert (
                liquid_domain.domain_identity.projection_threshold_verdict
                == 'not_applicable'
            )
            assert liquid_domain.below_liquidus is False
            assert liquid_domain.liquidus_unknown is False
            assert notices == []
            continue
        assert identity_notice is not None, (resolved_source, resolved_curve)
        assert identity_notice['silica_verdict'] == 'extrapolated'
        assert identity_notice['authority'] == 'extrapolated'
        assert identity_notice['certified_band'] == {
            'sio2_wt_pct': [30.0, 80.0],
        }
        assert 'liquidus_status' not in identity_notice
        assert not any(
            notice.get('kind') == 'liquidus_unknown'
            for notice in notices
        )
    if failure_mode == 'timeout':
        assert len(timeout_calls) >= 2


def test_magemin_ferric_fold_clears_request_silica_flag_when_evaluated_in_band(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    composition_wt_pct = {
        'SiO2': 29.999,
        'MgO': 60.001,
        'Fe2O3': 10.0,
    }
    composition_mol = {
        species: amount / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        composition_mol,
        source='d-447 ferric-fold in-band regression',
        material_origin='feedstock',
    )
    sim.atom_ledger = ledger
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)

    curve = sim._freeze_gate_curve_record()['curve']

    assert any(
        30.0 <= evaluated.get('SiO2', 0.0) <= 80.0
        for evaluated in trace['evaluated_compositions']
    )
    assert 'authority' not in curve
    assert 'certified_band' not in curve
    provider_diagnostic = trace['provider_diagnostics'][0]
    assert 'authority' not in provider_diagnostic
    assert 'certified_band' not in provider_diagnostic


def test_ferric_fold_silica_boundary_splits_the_real_freeze_gate_memo_key(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.accounting.formulas import resolve_species_formula

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )

    def key_for(silica_wt_pct):
        composition_wt_pct = {
            'SiO2': silica_wt_pct,
            'MgO': 90.0 - silica_wt_pct,
            'Fe2O3': 10.0,
        }
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            composition_mol,
            source='d-447 ferric-fold memo boundary regression',
            material_origin='feedstock',
        )
        sim.atom_ledger = ledger
        key = sim._freeze_gate_cache_key_and_domain(
            pressure_bar=float(sim.melt.p_total_mbar) / 1000.0,
            fO2_log=sim._freeze_gate_redox_key_fO2_log(
                fO2_log=sim._compute_intrinsic_melt_fO2(),
            ),
        )[0]
        return key, sim._freeze_gate_current_magemin_domain_identity

    below, below_identity = key_for(79.19845)
    above, above_identity = key_for(79.19851)

    assert below != above
    assert below_identity.silica_verdict == 'in_band'
    assert below_identity.reusable
    from engines.magemin.domain import MAGEMinDomainGate

    canonical_diagnostic = MAGEMinDomainGate.silica_extrapolation_diagnostic(
        {'SiO2': 81.0}
    )
    assert canonical_diagnostic is not None
    assert above_identity.silica_verdict == canonical_diagnostic['authority']
    assert above_identity.certified_band == tuple(
        canonical_diagnostic['certified_band']['sio2_wt_pct']
    )


def test_freeze_gate_enabled_refuses_instead_of_using_backend_liquidus(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1150.0

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 10.0}},
            )
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            return SimpleNamespace(
                status='unavailable',
                diagnostic={'backend_status': 'unavailable'},
            )
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            # 0.5.3 Phase A1: finite-headspace default-on routes pO2
            # through the diagnostic; empty stub → vacuum-floor pO2.
            return _OVERHEAD_GAS_EQUILIBRIUM_STUB
        raise AssertionError(f'unexpected dispatch: {intent}')

    def fake_liquidus_finder(**_kwargs):
        pytest.fail('declared gate used the main backend liquidus')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    sim.backend.find_liquidus_solidus = fake_liquidus_finder

    with pytest.raises(EvaporationFluxRefusal) as error:
        sim._calculate_evaporation(_equilibrium())
    assert error.value.diagnostic['provider'] == 'magemin'
    assert sim._freeze_gate_liquid_fraction_cache is None


def test_freeze_gate_enabled_no_engine_freeze_stops(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1150.0
    sim.backend.find_liquidus_solidus = None

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 10.0}},
            )
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            # 0.5.3 Phase A1: finite-headspace default-on routes pO2
            # through the diagnostic. Stub it so the freeze-gate
            # ProviderUnavailableError path can be exercised cleanly —
            # the test is asserting the gate-engine-absent behavior,
            # not the overhead-gas-equilibrium-absent behavior.
            return _OVERHEAD_GAS_EQUILIBRIUM_STUB
        raise ProviderUnavailableError(f'{intent.value} provider absent')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    with pytest.raises(EvaporationFluxRefusal) as error:
        sim._calculate_evaporation(_equilibrium())
    assert error.value.reason == 'liquid_fraction_provider_failed'
    assert 'gate_liquid_fraction provider absent' in error.value.diagnostic['detail']


def test_freeze_gate_enabled_reaches_magemin_gate_fallback(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.engine_binding_admission import BindingIdentity
    from tests.binding_admission_fixtures import (
        install_synthetic_binding_receipt,
        register_synthetic_gate_curve_producer,
    )

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
        identity_override=BindingIdentity(
            "magemin", "ig", "magemin-ig-r1", "subprocess"
        ),
        provenance_override={
            "binding_provenance_verifiable": True,
            "runtime_version": {
                "tag": "value",
                "value": "MAGEMin fixture runtime",
                "reason": None,
            },
            "runtime_artifacts": {
                "magemin_selected_binary": {"sha256": "a" * 64},
            },
        },
    )
    authoritative = _UnavailableGateProvider()
    fallback = _FakeMAGEMinGateFallbackProvider()
    sim._chem_registry._authoritative[
        ChemistryIntent.GATE_LIQUID_FRACTION
    ] = authoritative
    sim._chem_registry._fallback[
        ChemistryIntent.GATE_LIQUID_FRACTION
    ] = fallback
    monkeypatch.setattr(
        sim,
        '_register_freeze_gate_liquid_fraction_providers',
        lambda: None,
    )
    register_synthetic_gate_curve_producer(sim)
    original_dispatch = sim._dispatch_only

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 10.0}},
            )
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    rates = []
    for temperature_C in (950.0, 1150.0, 1400.0):
        sim.melt.temperature_C = temperature_C
        flux = sim._calculate_evaporation(_equilibrium())
        rates.append(flux.species_kg_hr.get('Na', 0.0))

    assert rates == pytest.approx([0.0, 5.0, 10.0])
    assert len(authoritative.requests) == 1
    assert len(fallback.requests) == 1
    assert fallback.requests[0].intent is ChemistryIntent.GATE_LIQUID_FRACTION
    assert fallback.requests[0].account_view.accounts[_CLEANED_MELT_ACCOUNT]
    assert fallback.requests[0].pressure_bar == pytest.approx(
        float(sim.melt.p_total_mbar) / 1000.0,
    )
    assert sim._last_freeze_gate_diagnostic['source'] == (
        'gate_liquid_fraction:fallback:magemin-shadow'
    )


def test_kernel_liquidus_aggregate_budget_exhaustion_with_configured_authority(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """Budget exhaustion must not earn a curve, cache entry, or ledger path.
    """
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _configure_kernel_liquidus_authority(sim, monkeypatch)
    sim._freeze_gate_liquid_fraction_cache = None
    transitions_before = len(sim.atom_ledger.transitions)
    mol_before = sim.atom_ledger.mol_by_account()

    def fake_dispatch(intent, *args, **kwargs):
        assert intent is ChemistryIntent.SILICATE_LIQUIDUS
        return SimpleNamespace(
            status='not_converged',
            diagnostic={
                'backend_status': 'not_converged',
                'reason': 'aggregate_budget_exceeded',
                'elapsed_s': 0.12,
                'call_count': 3,
                'last_T_C': 900.0,
                'budget_s': 0.1,
            },
            warnings=(
                'liquidus finder exceeded aggregate budget 0.1s after 3 calls',
            ),
        )

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    reasons: list[str] = []

    curve = sim._freeze_gate_curve_from_kernel_liquidus(
        reasons,
        fO2_log=-9.0,
    )

    assert curve is None
    assert any(
        'kernel liquidus unavailable: status=not_converged' in r
        for r in reasons
    )
    # No freeze-gate curve authority and no cache population on this helper.
    assert sim._freeze_gate_liquid_fraction_cache is None
    # No ledger mutation from a non-ok diagnostic liquidus path.
    assert len(sim.atom_ledger.transitions) == transitions_before
    assert sim.atom_ledger.mol_by_account() == mol_before


def test_freeze_gate_cache_key_constant_across_isochemical_ramp(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = 1425.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    gate_calls = 0

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        gate_calls += 1
        return SimpleNamespace(
            status='ok',
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    cache_keys = []
    for temperature_C in (1425.0, 1500.0, 1600.0, 1750.0):
        sim.melt.temperature_C = temperature_C
        sim._re_reference_melt_fO2_to_temperature(temperature_C + 273.15)
        sim._freeze_gate_curve()
        cache_keys.append(sim._freeze_gate_liquid_fraction_cache['key'])

    assert len(set(cache_keys)) == 1
    assert sim._freeze_gate_cache_rebuild_count == 1
    assert gate_calls == 1


def test_freeze_gate_cache_rekeys_after_real_redox_source_term(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.p_total_mbar = 10.0
    temperature_K = 1500.0 + 273.15
    sim.melt.temperature_C = 1500.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = temperature_K
    sim._sync_oxygen_reservoir_mirror()
    gate_calls = 0

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        gate_calls += 1
        return SimpleNamespace(
            status='ok',
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    sim._freeze_gate_curve()
    baseline_key = sim._freeze_gate_liquid_fraction_cache['key']
    capacity = sim._melt_redox_capacity_mol_per_ln_fO2(
        fO2_log=sim._current_melt_redox_fO2_log(),
        T_K=temperature_K,
    )
    sim._apply_oxygen_reservoir_redox_source_terms(
        {'test_redox_step': capacity * math.log(10.0) * 1.25},
        temperature_K=temperature_K,
    )
    sim._freeze_gate_curve()

    assert sim._freeze_gate_liquid_fraction_cache['key'] != baseline_key
    assert sim._freeze_gate_cache_rebuild_count == 2
    assert gate_calls == 2


def test_redox_liquid_guard_uses_cached_bounds_without_dispatch(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _install_freeze_gate_curve(sim)

    def fail_dispatch(*_args, **_kwargs):
        raise AssertionError('redox liquid guard must not dispatch')

    monkeypatch.setattr(sim, '_dispatch_only', fail_dispatch)

    assert sim._melt_redox_temperature_shift_is_liquid(999.0 + 273.15) is False
    assert sim._melt_redox_temperature_shift_is_liquid(1299.0 + 273.15) is False
    assert sim._melt_redox_temperature_shift_is_liquid(1300.0 + 273.15) is True
    assert sim._last_melt_regime_diagnostic[
        'redox_temperature_shift_threshold_T_C'
    ] == 1300.0


def test_redox_liquid_gate_builds_outer_curve_when_cache_missing_default_off(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )
    gate_calls = 0

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        gate_calls += 1
        return SimpleNamespace(
            status='ok',
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    curve = sim._melt_redox_liquidus_gate_curve()

    assert curve['source'] == 'gate_liquid_fraction'
    assert gate_calls == 1
    assert sim._freeze_gate_cache_rebuild_count == 1
    assert sim._freeze_gate_enabled() is False
    assert sim._melt_redox_temperature_shift_is_liquid(1300.0 + 273.15) is True
    assert gate_calls == 1
    stale_curve = {
        'source': 'stale',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1100.0,
    }
    stale_record = gate_curve_memo_record(stale_curve, None, (), 'live')
    sim._freeze_gate_liquid_fraction_cache = {
        'key': ('stale-active-slot',),
        **stale_record,
    }
    memo_curve = sim._melt_redox_liquidus_gate_curve()

    assert memo_curve['source'] == 'gate_liquid_fraction'
    assert gate_calls == 1


def test_redox_liquid_gate_rebuilds_stale_cache_on_key_mismatch(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )
    gate_calls = 0

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        gate_calls += 1
        return SimpleNamespace(
            status='ok',
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    first_curve = sim._melt_redox_liquidus_gate_curve()
    baseline_key = sim._freeze_gate_liquid_fraction_cache['key']
    sim.atom_ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        {'Fe2O3': 1_000.0},
        source='test ferric oxide cache-key perturbation',
        material_origin="feedstock",
    )
    rebuilt_curve = sim._melt_redox_liquidus_gate_curve()

    assert first_curve['source'] == 'gate_liquid_fraction'
    assert rebuilt_curve['source'] == 'gate_liquid_fraction'
    assert sim._freeze_gate_liquid_fraction_cache['key'] != baseline_key
    assert sim._freeze_gate_cache_rebuild_count == 2
    assert gate_calls == 2


def test_redox_liquid_gate_in_progress_refuses_reentrant_curve_request(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    gate_calls = 0
    inner_curves = []
    inner_factors = []
    inner_diagnostics = []
    inner_liquid_fraction_diagnostics = []

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        gate_calls += 1
        assert sim._freeze_gate_liquid_fraction_cache['status'] == 'computing'
        inner_factors.append(
            sim._melt_redox_liquid_fraction_factor(1500.0 + 273.15)
        )
        inner_liquid_fraction_diagnostics.append(
            dict(sim._last_melt_redox_liquid_fraction_diagnostic)
        )
        inner_curves.append(sim._melt_redox_liquidus_gate_curve())
        inner_diagnostics.append(
            dict(sim._last_melt_redox_liquidus_gate_diagnostic)
        )
        return SimpleNamespace(
            status='ok',
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    curve = sim._freeze_gate_curve()

    assert curve['source'] == 'gate_liquid_fraction'
    assert gate_calls == 1
    assert sim._freeze_gate_cache_rebuild_count == 1
    assert sim._freeze_gate_curve_in_progress is False
    assert 'status' not in sim._freeze_gate_liquid_fraction_cache
    assert inner_factors == [0.0]
    assert inner_curves == [None]
    assert inner_diagnostics == [
        {
            'status': 'unavailable',
            'source': 'none:liquidus_gate_in_progress',
        }
    ]
    assert inner_liquid_fraction_diagnostics == [
        {
            'status': 'unavailable',
            'source': 'none:liquidus_gate_in_progress',
            'liquid_fraction': 0.0,
        }
    ]


def test_uncacheable_gate_failure_survives_in_progress_redox_bootstrap(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    shared_cache = {}
    sim._freeze_gate_shared_curve_cache = shared_cache
    store = PT0DeterminismStore('capture', db_path=tmp_path / 'nested.db')
    sim.configure_pt0_determinism_store(store)
    monkeypatch.setattr(
        store,
        'gate_curve_cache_eligible',
        lambda *_args, **_kwargs: True,
    )
    bootstrap_curves = []

    def unavailable_dispatch(intent, *args, **kwargs):
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        assert sim._freeze_gate_curve_in_progress
        bootstrap_curves.append(sim._melt_redox_liquidus_gate_curve())
        raise ProviderUnavailableError('outer gate provider unavailable')

    monkeypatch.setattr(sim, '_dispatch_only', unavailable_dispatch)
    with pytest.raises(EvaporationFluxRefusal):
        sim._freeze_gate_curve()
    assert bootstrap_curves == [None]
    assert uncacheable_replay_disposition(sim)
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert shared_cache == {}
    assert store._entries == {}
    assert store.capture_sequence == []


def test_bootstrap_none_refreshes_stale_liquid_fraction_diagnostic(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """R3-C: a leftover ok diagnostic must not survive the bootstrap None path."""
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _install_freeze_gate_curve(
        sim,
        path=(
            (1000.0, 0.0),
            (1300.0, 1.0),
        ),
    )
    assert sim._melt_redox_liquid_fraction_factor(1300.0 + 273.15) == 1.0
    stale = dict(sim._last_melt_redox_liquid_fraction_diagnostic)
    assert stale['status'] == 'ok'
    assert stale['liquid_fraction'] == pytest.approx(1.0)

    factor = sim._melt_redox_liquid_fraction_factor(
        1300.0 + 273.15,
        gate_authority=None,
    )
    assert factor == 0.0
    diagnostic = sim._last_melt_redox_liquid_fraction_diagnostic
    assert diagnostic != stale
    assert diagnostic['status'] == 'unavailable'
    assert diagnostic['source'] == 'none:liquidus_gate_in_progress'
    assert diagnostic['liquid_fraction'] == 0.0


@pytest.mark.parametrize(
    'provider_status',
    ('unavailable', 'not_converged'),
    ids=(
        'provider-unavailable',
        'provider-not-converged',
    ),
)
def test_redox_gate_distinguishes_numerical_failure_from_missing_provider_default_off(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    provider_status,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )
    sim.melt.temperature_C = 1500.0
    sim.backend.find_liquidus_solidus = None

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            if provider_status == 'unavailable':
                raise ProviderUnavailableError('gate provider unavailable in test')
            return SimpleNamespace(
                status=provider_status,
                diagnostic={'backend_status': provider_status},
            )
        if intent is ChemistryIntent.SILICATE_LIQUIDUS:
            raise ProviderUnavailableError('kernel liquidus unavailable in test')
        raise AssertionError(f'unexpected dispatch: {intent}')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    T_K = sim.melt.temperature_C + 273.15
    before = sim.atom_ledger.mol_by_account()
    if provider_status == 'unavailable':
        with pytest.raises(EvaporationFluxRefusal) as error:
            sim._melt_redox_temperature_shift_is_liquid(T_K)
        assert error.value.diagnostic['outcome'] == 'failed'
        with pytest.raises(EvaporationFluxRefusal):
            sim._melt_redox_source_capacity_mol_per_ln_fO2(fO2_log=-9.0, T_K=T_K)
        assert sim._melt_redox_liquidus_gate_fallback_summary() == {}
    else:
        assert sim._melt_redox_temperature_shift_is_liquid(T_K)
        assert sim._melt_redox_source_capacity_mol_per_ln_fO2(fO2_log=-9.0, T_K=T_K) > 0.0
        curve = sim._melt_redox_liquidus_gate_curve()
        assert curve['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
        assert curve['gate_provider_refusal']['outcome'] == 'numerical_failure'
        assert curve['gate_provider_refusal']['authority'] == 'extrapolated (lower-rung)'
    assert sim.atom_ledger.mol_by_account() == before


def test_held_path_runner_payload_outcome_is_a_json_string(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """A held gate curve must survive golden_sections.nodes().

    ``GateCurveProviderOutcome`` subclasses ``str``, but ``type(member) is str``
    is false, and ``nodes`` rejects that. The runner walks the in-process
    payload, so the refusal stores ``.value``.
    """
    from simulator.engine_pool import EngineWorkerTimeout
    from tests.golden_sections import nodes

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(sim.melt.p_total_mbar) / 1000.0,
        fO2_log=sim._freeze_gate_redox_key_fO2_log(
            fO2_log=float(sim._current_melt_redox_fO2_log()),
        ),
    )
    sim._remember_freeze_gate_provider_curve({
        'source': 'gate_liquid_fraction',
        'solidus_T_C': 1100.0,
        'liquidus_T_C': 1400.0,
        'path': ((1100.0, 0.0), (1400.0, 1.0)),
    })
    original = sim._dispatch_only

    def timeout_gate(intent, *args, **kwargs):
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            raise EngineWorkerTimeout('magemin', 15.0, phase='call')
        return original(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', timeout_gate)
    curve = sim._melt_redox_liquidus_gate_curve()
    refusal = curve['gate_provider_refusal']
    assert refusal['qualification'] == 'held_last_good_curve'
    assert type(refusal['outcome']) is str
    assert refusal['outcome'] == GateCurveProviderOutcome.FAILED.value
    assert sim._freeze_gate_provider_outcome is GateCurveProviderOutcome.FAILED
    payload = {
        'per_hour_summary': [{
            'oxygen_reservoir': {
                'liquid_fraction_gate': {'redox': curve},
            },
        }],
    }
    restored = json.loads(json.dumps(payload))
    indexed = nodes(restored)
    outcome_nodes = [
        token for path, token in indexed.items() if path.endswith('/outcome')
    ]
    assert outcome_nodes
    assert {token['kind'] for token in outcome_nodes} == {'string'}


def test_redox_gate_propagates_keyerror_from_curve_notice_recording(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )

    def fake_dispatch(intent, *args, **kwargs):
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        return SimpleNamespace(
            status='ok',
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1500.0,
            },
        )

    def fail_notice_recording(_curve):
        raise KeyError('floor_T_C')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    monkeypatch.setattr(
        sim,
        '_record_composition_projected_liquidus_notice_from_curve',
        fail_notice_recording,
    )
    fallback_count = sim._melt_redox_liquidus_gate_fallback_count

    with pytest.raises(KeyError, match='floor_T_C'):
        sim._melt_redox_liquidus_gate_curve()

    assert sim._melt_redox_liquidus_gate_fallback_count == fallback_count == 0


@pytest.mark.parametrize('held', [False, True])
def test_over_limit_projection_steps_down_to_hold_or_floor(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data, held,
):
    from simulator.melt_backend.magemin import MAGEMinBackend, _magemin_bulk_projection_details

    sim = _build_freeze_gate_sim(
        vapor_pressure_data, feedstocks_data, setpoints_data, enabled=True,
    )
    if held:
        sim._remember_freeze_gate_provider_curve({
            'source': 'gate_liquid_fraction',
            'solidus_T_C': 1200.0, 'liquidus_T_C': 1500.0,
            'path': ((1200.0, 0.0), (1500.0, 1.0)),
        })
    projection = MAGEMinBackend()._build_db_bulk_projection(
        {'SiO2': 85.0, 'Al2O3': 10.0, 'CaO': 3.0, 'MnO': 2.0},
    )
    monkeypatch.setattr(sim, '_dispatch_only', lambda *args, **kwargs: SimpleNamespace(
        status='out_of_domain', warnings=(), diagnostic={
            'backend_status_reason': 'composition_projected',
            'input_composition_projection': _magemin_bulk_projection_details(projection),
            'solidus_T_C': 900.0, 'liquidus_T_C': 1100.0,
        },
    ))
    curve = sim._melt_redox_liquidus_gate_curve()
    notice = curve['composition_projected_notice']
    assert 'composition_projected_over_threshold' in notice['reason']
    assert 'MnO' in notice['reason'] and 'total=2 wt%' in notice['reason']
    if held:
        assert curve['path'] == ((1200.0, 0.0), (1500.0, 1.0))
        assert curve['gate_provider_refusal']['qualification'] == 'held_last_good_curve'
    else:
        assert curve['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
        assert notice['floor_T_C'] == KRESS91_LIQUID_CALIBRATION_MIN_T_C


def _lunar_composition_projected_diagnostic(sim):
    """Ig-order drop notice for the lunar cleaned melt, without a binary."""
    from simulator.melt_backend.magemin import (
        MAGEMinBackend,
        _magemin_bulk_projection_details,
        composition_projected_liquidus_notice,
    )

    kg = sim.atom_ledger.kg_by_account('process.cleaned_melt')
    inert = set(getattr(sim.inventory, 'inert_melt_components_kg', {}) or {})
    basis = set(MAGEMinBackend._MAGEMIN_INPUT_BASIS)
    oxide_kg = {
        str(name): float(mass)
        for name, mass in kg.items()
        if str(name) not in inert
        and str(name) in basis
        and float(mass) > 0.0
    }
    total = sum(oxide_kg.values())
    wt_pct = {
        name: mass / total * 100.0
        for name, mass in oxide_kg.items()
    }
    projection = MAGEMinBackend()._build_db_bulk_projection(wt_pct)
    details = _magemin_bulk_projection_details(projection)
    diagnostic = {
        'backend_status': 'out_of_domain',
        'backend_status_reason': 'composition_projected',
        'backend_diagnostics': {
            'backend_status': 'out_of_domain',
            'backend_status_reason': 'composition_projected',
            'input_composition_projection': details,
        },
    }
    notice = composition_projected_liquidus_notice(diagnostic)
    assert notice is not None
    return diagnostic, notice


def test_lunar_composition_projected_does_not_arm_floor_fallback(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """A MAGEMin composition_projected refusal is not "no liquidus".

    Lunar mare drops MnO and P2O5 on the ig bulk order. The redox gate must
    use the projected liquidus, name those components and their mass
    fractions, and leave the Kress floor fallback disarmed. Mass balance
    on the lunar batch stays closed.
    """
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )
    diagnostic, notice = _lunar_composition_projected_diagnostic(sim)
    dropped = {
        row['component']: row['mass_fraction']
        for row in notice['dropped_components']
    }
    assert {'MnO', 'P2O5'} <= set(dropped)
    assert all(fraction > 0.0 for fraction in dropped.values())

    original_dispatch = sim._dispatch_only

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            return SimpleNamespace(
                status='out_of_domain',
                diagnostic={
                    **diagnostic,
                    'solidus_T_C': 1100.0,
                    'liquidus_T_C': 1600.0,
                },
                warnings=('MAGEMin refused projected composition',),
            )
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 0.0}},
            )
        if intent is ChemistryIntent.SILICATE_LIQUIDUS:
            raise ProviderUnavailableError('kernel liquidus unavailable in test')
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    monkeypatch.setattr(sim, '_get_equilibrium', lambda: _equilibrium())
    sim.melt.temperature_C = 1400.0

    # 1400 C is above the Kress floor, so the old fallback would return 1.
    # The projected curve (1100-1600) returns 0.6.
    factor = sim._melt_redox_liquid_fraction_factor(1400.0 + 273.15)
    assert factor == pytest.approx(0.6)
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}
    fraction_notice = sim._last_melt_redox_liquid_fraction_diagnostic[
        'composition_projected_notice'
    ]
    flagged = {
        row['component']: row['mass_fraction']
        for row in fraction_notice['dropped_components']
    }
    assert flagged.keys() == dropped.keys()
    for name, fraction in dropped.items():
        assert flagged[name] == pytest.approx(fraction)
    assert 'composition_projected' in (
        sim._last_melt_redox_liquid_fraction_diagnostic['source']
    )

    sim.start_campaign(CampaignPhase.C0)
    snapshot = sim.step()
    assert snapshot.mass_balance_error_pct is not None
    assert abs(snapshot.mass_balance_error_pct) <= 5.0e-12
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}
    run_notice = sim.composition_projected_liquidus_run_notice()
    assert run_notice['reason'] == 'composition_projected'
    assert run_notice['authority'] == 'extrapolated'
    run_names = {
        row['component']
        for item in run_notice['notices']
        for row in item['dropped_components']
    }
    assert {'MnO', 'P2O5'} <= run_names


def _dispatch_projected_without_bounds(diagnostic):
    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            return SimpleNamespace(
                status='out_of_domain',
                diagnostic=diagnostic,
            )
        if intent is ChemistryIntent.SILICATE_LIQUIDUS:
            raise ProviderUnavailableError('kernel liquidus unavailable in test')
        raise AssertionError(f'unexpected dispatch: {intent}')

    return fake_dispatch


def test_invalid_projected_bounds_use_kress_floor_and_name_drops(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """Invalid projected bounds predict on the Kress floor and name the drops.

    The projection is not the curve source and does not arm the generic
    liquidus-unavailable floor. FALSIFIABILITY: label that curve
    ``composition_projected`` or route it through
    ``_melt_redox_liquidus_floor_fallback`` and the source / empty-summary
    assertions go red. Restore the RuntimeError in ``_freeze_gate_curve``
    and the factor calls go red.
    """
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    diagnostic, notice = _lunar_composition_projected_diagnostic(sim)
    dropped = {
        row['component']: row['mass_fraction']
        for row in notice['dropped_components']
    }

    monkeypatch.setattr(
        sim,
        '_dispatch_only',
        _dispatch_projected_without_bounds(diagnostic),
    )
    sim.backend.find_liquidus_solidus = None
    sim.melt.temperature_C = 1500.0

    factor = sim._melt_redox_liquid_fraction_factor(1500.0 + 273.15)
    assert factor == 1.0
    assert sim._melt_redox_liquid_fraction_factor(1200.0 + 273.15) == 0.0
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}
    fraction = sim._last_melt_redox_liquid_fraction_diagnostic
    assert fraction['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    assert 'composition_projected' not in fraction['source']
    flagged = {
        row['component']: row['mass_fraction']
        for row in fraction['composition_projected_notice']['dropped_components']
    }
    assert flagged.keys() == dropped.keys()
    assert fraction['composition_projected_notice']['bounds_source'] == (
        _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    )
    assert fraction['composition_projected_notice']['projected_bounds'] == (
        'invalid'
    )
    floor_notice = fraction['composition_projected_notice']
    assert floor_notice['certified_band'] == {
        'min_T_C': KRESS91_LIQUID_CALIBRATION_MIN_T_C,
        'max_T_C': KRESS91_LIQUID_CALIBRATION_MAX_T_C,
        'source': 'REF-001 Kress91 1200-1630 C calibration band',
    }
    assert floor_notice['projection_certified_band'] == notice['certified_band']
    assert floor_notice['floor_T_C'] == KRESS91_LIQUID_CALIBRATION_MIN_T_C
    assert floor_notice['temperature_band_case'] == 'below_1200C_extrapolation'
    assert floor_notice['temperature_band_status'] == (
        'extrapolation_below_calibration_floor'
    )
    assert floor_notice['temperature_band_source'] == (
        'REF-001 Kress91 liquid relation; below 1200 C calibration floor'
    )
    assert 'engine' not in floor_notice['certified_band']
    assert fraction['status'] == 'extrapolation_below_calibration_floor'
    assert fraction['floor_T_C'] == KRESS91_LIQUID_CALIBRATION_MIN_T_C
    assert fraction['temperature_band_case'] == 'below_1200C_extrapolation'
    gate = sim._last_melt_redox_liquidus_gate_diagnostic
    assert gate['status'] == 'extrapolation_below_calibration_floor'
    assert gate['floor_T_C'] == KRESS91_LIQUID_CALIBRATION_MIN_T_C
    assert gate['temperature_band_case'] == 'below_1200C_extrapolation'
    assert gate['composition_projected_notice']['certified_band'] == (
        floor_notice['certified_band']
    )

    gate_factor = sim._freeze_gate_liquid_fraction_factor()
    assert gate_factor == 1.0
    assert sim._last_freeze_gate_diagnostic['source'] == (
        _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    )
    run_notice = sim.composition_projected_liquidus_run_notice()
    assert run_notice['notices'][0]['bounds_source'] == (
        _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    )
    assert run_notice['notices'][0]['certified_band'] == (
        floor_notice['certified_band']
    )
    assert run_notice['notices'][0]['floor_T_C'] == (
        KRESS91_LIQUID_CALIBRATION_MIN_T_C
    )
    assert run_notice['notices'][0]['temperature_band_case'] == (
        'below_1200C_extrapolation'
    )
    assert run_notice['notices'][0]['temperature_band_status'] == (
        'extrapolation_below_calibration_floor'
    )
    assert run_notice['notices'][0]['projection_certified_band'] == (
        notice['certified_band']
    )
    run_names = {
        row['component']
        for item in run_notice['notices']
        for row in item['dropped_components']
    }
    assert {'MnO', 'P2O5'} <= run_names
    metadata = {}
    _attach_composition_projected_liquidus_notice(metadata, sim)
    rendered = metadata['composition_projected_liquidus_notice']['notices'][0]
    assert rendered['certified_band'] == floor_notice['certified_band']
    assert rendered['floor_T_C'] == KRESS91_LIQUID_CALIBRATION_MIN_T_C
    assert rendered['temperature_band_case'] == 'below_1200C_extrapolation'
    assert rendered['temperature_band_status'] == (
        'extrapolation_below_calibration_floor'
    )
    assert rendered['projection_certified_band']['engine'] == 'magemin'
    freeze_notice = sim._last_freeze_gate_diagnostic[
        'composition_projected_notice'
    ]
    assert freeze_notice['certified_band'] == floor_notice['certified_band']
    assert freeze_notice['floor_T_C'] == KRESS91_LIQUID_CALIBRATION_MIN_T_C
    assert freeze_notice['temperature_band_case'] == (
        'below_1200C_extrapolation'
    )


def test_same_drop_set_replaces_projected_notice_with_kress_authority(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """The run notice follows the latest authority for one dropped bulk."""
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _diagnostic, projected_notice = _lunar_composition_projected_diagnostic(sim)
    floor_notice = sim._invalid_projection_bounds_notice(
        projected_notice,
        bounds_source=_KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE,
    )

    sim._record_composition_projected_liquidus_notice(projected_notice)
    sim._record_composition_projected_liquidus_notice(floor_notice)

    notices = sim.composition_projected_liquidus_run_notice()['notices']
    assert len(notices) == 1
    assert notices[0]['bounds_source'] == (
        _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    )
    assert notices[0]['floor_T_C'] == KRESS91_LIQUID_CALIBRATION_MIN_T_C
    assert notices[0]['temperature_band_case'] == (
        'below_1200C_extrapolation'
    )
    assert notices[0]['temperature_band_status'] == (
        'extrapolation_below_calibration_floor'
    )
    assert notices[0]['projection_certified_band'] == (
        projected_notice['certified_band']
    )


def test_invalid_projected_bounds_keep_declared_provider_prediction(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """A declared MAGEMin domain extension never uses another backend."""
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    diagnostic, notice = _lunar_composition_projected_diagnostic(sim)
    dropped = {
        row['component'] for row in notice['dropped_components']
    }

    monkeypatch.setattr(
        sim,
        '_dispatch_only',
        _dispatch_projected_without_bounds(diagnostic),
    )

    def fake_liquidus_finder(**_kwargs):
        pytest.fail('projected gate switched to main backend')

    sim.backend.find_liquidus_solidus = fake_liquidus_finder
    sim.melt.temperature_C = 1200.0

    factor = sim._freeze_gate_liquid_fraction_factor()
    assert factor == 0.0
    assert sim._last_freeze_gate_diagnostic['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    attached = sim._last_freeze_gate_diagnostic['composition_projected_notice']
    assert attached['bounds_source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    assert attached['projected_bounds'] == 'invalid'
    assert attached['projection_certified_band']['engine'] == 'magemin'
    assert attached['floor_T_C'] == KRESS91_LIQUID_CALIBRATION_MIN_T_C
    assert dropped <= {row['component'] for row in attached['dropped_components']}


def test_invalid_projected_bounds_without_any_authority_is_typed_refusal(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """No cleaned melt and no ladder bound: refuse, do not abort or arm the floor."""
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    diagnostic, _notice = _lunar_composition_projected_diagnostic(sim)
    monkeypatch.setattr(
        sim,
        '_dispatch_only',
        _dispatch_projected_without_bounds(diagnostic),
    )
    sim.backend.find_liquidus_solidus = None
    monkeypatch.setattr(
        sim.atom_ledger,
        'mol_by_account',
        lambda *_args, **_kwargs: {},
    )
    sim.melt.temperature_C = 1500.0

    with pytest.raises(EvaporationFluxRefusal, match='composition_projected') as exc:
        sim._melt_redox_liquid_fraction_factor(1500.0 + 273.15)

    assert exc.value.diagnostic['reason_refused'] == (
        'freeze_gate_no_liquidus_authority'
    )
    assert exc.value.diagnostic['bounds_source'] == 'refused'
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}
    run_notice = sim.composition_projected_liquidus_run_notice()
    assert run_notice['notices'][0]['bounds_source'] == 'refused'
    assert run_notice['notices'][0]['projected_bounds'] == 'invalid'


def test_cold_live_fill_invalid_projection_propagates_typed_refusal(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """A cold live-fill cannot turn invalid projection bounds into no gate."""
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    from tests.binding_admission_fixtures import install_synthetic_binding_receipt

    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
        identity_override=admission_module.BindingIdentity(
            'magemin', 'ig', 'magemin-ig-r1', 'subprocess'
        ),
        provenance_override={
            'binding_provenance_verifiable': True,
            'runtime_artifacts': {
                'magemin_selected_binary': {'sha256': 'a' * 64},
            },
            'runtime_artifact': 'test-only',
        },
    )
    store = PT0DeterminismStore('replay')
    store.cached_real_miss_policy = 'live-fill'
    sim.configure_pt0_determinism_store(store)
    diagnostic, _notice = _lunar_composition_projected_diagnostic(sim)
    projected_dispatch = _dispatch_projected_without_bounds(diagnostic)

    def live_fill_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            return _OVERHEAD_GAS_EQUILIBRIUM_STUB
        return projected_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', live_fill_dispatch)
    sim.backend.find_liquidus_solidus = None
    monkeypatch.setattr(
        sim.atom_ledger,
        'mol_by_account',
        lambda *_args, **_kwargs: {},
    )
    sim.melt.temperature_C = 1500.0

    with pytest.raises(
        EvaporationFluxRefusal,
        match='composition_projected',
    ) as exc:
        sim.liquid_feo_domain_at(1500.0 + 273.15)

    assert exc.value.diagnostic['reason_refused'] == (
        'freeze_gate_no_liquidus_authority'
    )
    assert exc.value.diagnostic['bounds_source'] == 'refused'


@pytest.mark.parametrize('silica_wt_pct', [50.0, 20.0])
def test_projected_drop_rows_missing_predicts_and_flags_floor(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    silica_wt_pct,
):
    """Both fraction reads must succeed even without a parseable drop notice."""
    from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET
    from tests.chemistry.test_liquid_feo_current_domain import _liquid_feo_bulk

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    _liquid_feo_bulk(sim, silica_wt_pct)
    diagnostic = {
        'backend_status': 'out_of_domain',
        'backend_status_reason': 'composition_projected',
    }
    monkeypatch.setattr(
        sim,
        '_dispatch_only',
        _dispatch_projected_without_bounds(diagnostic),
    )
    sim.backend.find_liquidus_solidus = None
    sim.melt.temperature_C = 1500.0

    temperature_K = sim.melt.temperature_C + CELSIUS_TO_KELVIN_OFFSET
    floor = sim._establish_melt_redox_gate_authority_for_current_hour()
    assert sim._melt_redox_liquid_fraction_factor(
        temperature_K, gate_authority=floor,
    ) == 1.0
    fraction = sim._last_melt_redox_liquid_fraction_diagnostic
    flag = fraction['composition_projected_notice']
    assert flag['reason'] == 'composition_projected_drop_rows_unrecorded'
    assert flag['bounds_source'] == 'fallback_floor'
    assert flag['authority'] == 'extrapolated'
    assert flag['dropped_components_unknown'] is True
    assert sim._freeze_gate_liquid_fraction_factor(gate_authority=floor) == 1.0
    assert sim._last_freeze_gate_diagnostic['composition_projected_notice'] == flag
    assert sim.composition_projected_liquidus_run_notice()['notices'] == [flag]
    summary = sim._melt_redox_liquidus_gate_fallback_summary()
    assert summary['recent'][-1]['composition_projected_notice'] == flag
    if silica_wt_pct == 20.0:
        assert fraction['upper_bound'] is True
        diagnostic = sim._apply_fe_redox_respeciation(gate_authority=floor)
        assert diagnostic['reason'] == 'no_admissible_liquidus_authority'
    else:
        assert 'upper_bound' not in fraction


@pytest.mark.parametrize('mass_fraction', [None, float('nan'), float('inf')])
def test_composition_projected_invalid_fraction_is_typed_refusal(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    mass_fraction,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )
    diagnostic = {
        'backend_status': 'out_of_domain',
        'backend_status_reason': 'composition_projected',
        'solidus_T_C': 1100.0,
        'liquidus_T_C': 1600.0,
        'composition_projected_notice': {
            'kind': 'composition_projected',
            'reason': 'composition_projected',
            'authority': 'extrapolated',
            'certified_band': {
                'engine': 'magemin',
                'database': 'ig',
                'bulk_components': ['SiO2', 'MgO'],
            },
            'dropped_components': [{
                'component': 'P2O5',
                'mass_fraction': mass_fraction,
            }],
        },
    }

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            return SimpleNamespace(status='out_of_domain', diagnostic=diagnostic)
        if intent is ChemistryIntent.SILICATE_LIQUIDUS:
            raise ProviderUnavailableError('kernel liquidus unavailable in test')
        raise AssertionError(f'unexpected dispatch: {intent}')

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    sim.backend.find_liquidus_solidus = None
    sim.melt.temperature_C = 1400.0

    with pytest.raises(MeltCompositionError, match='composition_projected'):
        sim._melt_redox_liquid_fraction_factor(1400.0 + 273.15)
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}


@pytest.mark.parametrize('mass_fraction', [None, float('nan'), -0.01])
def test_composition_projected_invalid_fraction_refuses_through_provider_kernel(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    mass_fraction,
):
    """The registered MAGEMin fallback must preserve typed refusal."""
    from engines.magemin.provider import MAGEMinShadowProvider
    from simulator.melt_backend.magemin import MAGEMinBackend

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )
    _diagnostic, notice = _lunar_composition_projected_diagnostic(sim)
    malformed_notice = deepcopy(notice)
    malformed_notice['dropped_components'][0]['mass_fraction'] = mass_fraction

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = 'synthetic-equilibrate'
    calls = []

    def equilibrate(*_args, **_kwargs):
        calls.append(True)
        return EquilibriumResult(
            status='out_of_domain',
            diagnostics={
                'composition_projected_notice': deepcopy(malformed_notice),
            },
        )

    backend.equilibrate = equilibrate
    monkeypatch.setattr(
        MAGEMinShadowProvider,
        '_ensure_backend',
        lambda _provider: backend,
    )
    sim.melt.temperature_C = 1400.0
    before = sim._melt_redox_liquidus_gate_fallback_count

    with pytest.raises(
        MeltCompositionError,
        match='composition_projected_invalid_mass_fraction',
    ):
        sim._melt_redox_liquid_fraction_factor(1400.0 + 273.15)

    assert calls
    assert sim._melt_redox_liquidus_gate_fallback_count == before
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}


def test_projected_notice_survives_shared_cache_reuse_in_run_metadata(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    shared_cache = {}
    notice = {
        'kind': 'composition_projected',
        'reason': 'composition_projected',
        'authority': 'extrapolated',
        'certified_band': {
            'engine': 'magemin',
            'database': 'ig',
            'bulk_components': ['SiO2', 'MgO'],
        },
        'dropped_components': [{
            'component': 'P2O5',
            'mass_fraction': 0.01,
        }],
    }
    curve = {
        'source': 'gate_liquid_fraction:composition_projected',
        'solidus_T_C': 1100.0,
        'liquidus_T_C': 1600.0,
        'composition_projected_notice': notice,
    }
    sims = [
        _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        for _ in range(2)
    ]
    calls = []
    for index, sim in enumerate(sims):
        sim._freeze_gate_shared_curve_cache = shared_cache
        sim._freeze_gate_curve_from_gate_dispatch = (
            lambda reasons, *, fO2_log, repair_notices=None, redox_state=None, index=index, sim=sim: (
                calls.append(index)
                or _freeze_gate_curve_with_outcome(sim, curve)
            )
        )

    first_curve = sims[0]._freeze_gate_curve()
    second_curve = sims[1]._freeze_gate_curve()
    first_metadata = {}
    second_metadata = {}
    _attach_composition_projected_liquidus_notice(first_metadata, sims[0])
    _attach_composition_projected_liquidus_notice(second_metadata, sims[1])

    assert calls == [0]
    assert second_curve == first_curve
    assert first_metadata['composition_projected_liquidus_notice'] == (
        second_metadata['composition_projected_liquidus_notice']
    )


@pytest.mark.parametrize(
    'curve, malformed_fields',
    [
        (
            {
                'source': 'test',
                'liquidus_T_C': 1300.0,
                'path': ((1000.0, 0.0), (1300.0, 1.0)),
            },
            ['solidus_T_C'],
        ),
        (
            {
                'source': 'test',
                'solidus_T_C': 'not-a-temperature',
                'liquidus_T_C': 1300.0,
            },
            ['solidus_T_C'],
        ),
        (
            {
                'source': 'test',
                'solidus_T_C': math.inf,
                'liquidus_T_C': 1300.0,
            },
            ['solidus_T_C'],
        ),
        (
            {
                'source': 'test',
                'solidus_T_C': 1800.0,
                'liquidus_T_C': 1700.0,
            },
            ['solidus_T_C', 'liquidus_T_C'],
        ),
    ],
    ids=(
        'missing-solidus',
        'nonnumeric-solidus',
        'nonfinite-solidus',
        'inverted-bounds',
    ),
)
def test_malformed_provider_liquidus_curve_refuses_for_current_hour(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    curve,
    malformed_fields,
):
    """Invalid provider bounds are refused instead of inventing liquid."""
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    record = gate_curve_memo_record(
        curve,
        None,
        (),
        'live',
        provider_outcome=GateCurveProviderOutcome.PRODUCED,
    )
    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        lambda **_kwargs: record,
    )

    with pytest.raises(EvaporationFluxRefusal) as error:
        sim._melt_redox_liquid_fraction_factor(1500.0 + 273.15)

    assert error.value.reason == 'liquid_fraction_provider_invalid_curve'
    diagnostic = error.value.diagnostic
    assert diagnostic['provider'] == sim._liquid_fraction_provider
    assert diagnostic['malformed_fields'] == malformed_fields
    assert diagnostic['hour'] == sim.melt.hour
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}


@pytest.mark.parametrize(
    'error',
    [KeyError('path'), ValueError('invalid path value')],
    ids=('missing-path-field', 'nonnumeric-path-value'),
)
def test_unreadable_mapping_curve_refuses_without_granting_floor(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    error,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _install_freeze_gate_curve(
        sim,
        path=((1000.0, 0.0), (1300.0, 1.0)),
    )

    def unreadable_curve(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(sim, '_interpolate_freeze_gate_curve', unreadable_curve)
    monkeypatch.setattr(
        sim, '_melt_redox_capacity_mol_per_ln_fO2', lambda **_kwargs: 12.0
    )

    T_K = 1500.0 + 273.15
    with pytest.raises(EvaporationFluxRefusal) as error_info:
        sim._melt_redox_liquid_fraction_factor(T_K)

    assert error_info.value.reason == 'liquid_fraction_provider_invalid_curve'
    assert error_info.value.diagnostic['provider'] == (
        sim._liquid_fraction_provider
    )
    assert error_info.value.diagnostic['malformed_fields'] == ['path']
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}
    with pytest.raises(EvaporationFluxRefusal):
        sim._melt_redox_source_capacity_mol_per_ln_fO2(
            fO2_log=-9.0,
            T_K=T_K,
        )


def test_nonfinite_interpolated_liquid_fraction_refuses_without_floor_grant(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _install_freeze_gate_curve(
        sim,
        path=((1000.0, 0.0), (1300.0, 1.0)),
    )
    monkeypatch.setattr(
        sim,
        '_interpolate_freeze_gate_curve',
        lambda *_args, **_kwargs: float('nan'),
    )

    with pytest.raises(EvaporationFluxRefusal) as error:
        sim._melt_redox_liquid_fraction_factor(1500.0 + 273.15)

    assert error.value.reason == 'liquid_fraction_provider_invalid_curve'
    assert error.value.diagnostic['provider'] == sim._liquid_fraction_provider
    assert error.value.diagnostic['malformed_fields'] == ['liquid_fraction']
    assert sim._melt_redox_liquidus_gate_fallback_summary() == {}


def test_typeerror_from_liquid_fraction_interpolation_propagates(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _install_freeze_gate_curve(
        sim,
        path=((1000.0, 0.0), (1300.0, 1.0)),
    )

    def programming_error(*_args, **_kwargs):
        raise TypeError('interpolation programming error')

    monkeypatch.setattr(sim, '_interpolate_freeze_gate_curve', programming_error)

    with pytest.raises(TypeError, match='interpolation programming error'):
        sim._melt_redox_liquid_fraction_factor(1500.0 + 273.15)


@pytest.mark.parametrize(
    'error, expected_type',
    [
        (ValueError('invalid path value'), EvaporationFluxRefusal),
        (TypeError('interpolation programming error'), TypeError),
        (_EngineSlotUnavailable('all slots stalled'), _EngineSlotUnavailable),
    ],
    ids=(
        'typed-refusal-is-visible',
        'programming-error-propagates',
        'stalled-engine-slot-ends-the-run',
    ),
)
def test_phase_context_diagnostic_does_not_swallow_liquid_fraction_failures(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    error,
    expected_type,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
        'path': ((1000.0, 0.0), (1300.0, 1.0)),
    }
    sim._melt_redox_gate_authority_tick_hour = sim.melt.hour
    sim._melt_redox_gate_authority_this_tick = curve

    def fail_interpolation(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(sim, '_interpolate_freeze_gate_curve', fail_interpolation)

    with pytest.raises(expected_type):
        sim._record_phase_context_diagnostic('test')


def test_typed_thermoengine_out_of_domain_is_not_labelled_unavailable(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """R3-D: ThermoEngineRefusalCause maps to out_of_domain, not absence.

    The exception text has no ``status=`` token, so the old
    ``'status=not_converged' in str(exc)`` classifier labelled this
    unavailable. Capacity stays the floor fallback; only the label
    changes.
    """
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )
    from simulator.core import _MeltRedoxLiquidusFloorFallback

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )

    def raise_out_of_domain():
        raise ThermoEngineOutOfDomainError(
            ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET
        )

    monkeypatch.setattr(sim, '_freeze_gate_curve_record', raise_out_of_domain)
    curve = sim._melt_redox_liquidus_gate_curve()
    assert isinstance(curve, _MeltRedoxLiquidusFloorFallback)
    assert curve.liquidus_status == 'out_of_domain'
    assert curve.liquidus_status != 'unavailable'
    assert curve.liquidus_status != 'not_converged'
    assert curve.source == 'none:liquidus_out_of_domain'
    assert 'status=not_converged' not in curve.reason
    assert 'status=out_of_domain' not in curve.reason


def test_typed_thermoengine_nonfinite_is_not_converged_without_substring(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """R3-D: typed non-convergence wins even when the prose says unavailable."""
    from engines.alphamelts.thermoengine import ThermoEngineNonFiniteField
    from simulator.core import _MeltRedoxLiquidusFloorFallback

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )

    def raise_nonfinite():
        raise ThermoEngineNonFiniteField(
            'ThermoEngine Liquid GibbsFreeEnergy is unavailable: nan'
        )

    monkeypatch.setattr(sim, '_freeze_gate_curve_record', raise_nonfinite)
    curve = sim._melt_redox_liquidus_gate_curve()
    assert isinstance(curve, _MeltRedoxLiquidusFloorFallback)
    assert curve.liquidus_status == 'not_converged'
    assert curve.liquidus_status != 'unavailable'
    assert curve.source == 'none:liquidus_not_converged'
    assert 'status=not_converged' not in curve.reason
    assert 'unavailable' in curve.reason


def test_not_converged_token_is_not_rewritten_to_out_of_domain(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """parser.py:226 — a lateral not_converged → out_of_domain drop is forbidden."""
    from simulator.core import _MeltRedoxLiquidusFloorFallback

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=False,
    )

    def raise_both_tokens():
        raise ProviderUnavailableError(
            'gate liquid fraction unavailable: status=not_converged; '
            'kernel liquidus unavailable: status=out_of_domain'
        )

    monkeypatch.setattr(sim, '_freeze_gate_curve_record', raise_both_tokens)
    curve = sim._melt_redox_liquidus_gate_curve()
    assert isinstance(curve, _MeltRedoxLiquidusFloorFallback)
    assert curve.liquidus_status == 'not_converged'
    assert curve.liquidus_status != 'out_of_domain'
    assert curve.source == 'none:liquidus_not_converged'


def test_redox_source_capacity_scales_with_continuous_liquid_fraction(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _install_freeze_gate_curve(
        sim,
        path=(
            (1000.0, 0.0),
            (1300.0, 1.0),
        ),
    )

    def full_capacity(**_kwargs):
        return 12.0

    def fail_dispatch(*_args, **_kwargs):
        raise AssertionError('cached redox capacity scaling must not dispatch')

    monkeypatch.setattr(sim, '_melt_redox_capacity_mol_per_ln_fO2', full_capacity)
    monkeypatch.setattr(sim, '_dispatch_only', fail_dispatch)

    assert sim._melt_redox_source_capacity_mol_per_ln_fO2(
        fO2_log=-9.0,
        T_K=999.0 + 273.15,
    ) == 0.0
    assert sim._melt_redox_source_capacity_mol_per_ln_fO2(
        fO2_log=-9.0,
        T_K=1150.0 + 273.15,
    ) == pytest.approx(6.0)
    assert sim._last_melt_redox_liquid_fraction_diagnostic[
        'liquid_fraction'
    ] == pytest.approx(0.5)
    assert sim._melt_redox_source_capacity_mol_per_ln_fO2(
        fO2_log=-9.0,
        T_K=1300.0 + 273.15,
    ) == pytest.approx(12.0)


def test_passive_exchange_refuses_zero_liquid_capacity(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 900.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1500.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    _install_freeze_gate_curve(
        sim,
        path=((1000.0, 0.0), (1300.0, 1.0)),
    )
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 10_000.0},
        source='test frozen passive exchange oxygen',
        material_origin="feedstock",
    )
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before_reference_T_K = sim.melt.oxygen_reservoir.reference_T_K
    before_overhead_o2 = sim.atom_ledger.mol_by_account('process.overhead_gas')[
        'O2'
    ]
    before_transition_count = len(sim.atom_ledger.transitions)

    reservoir = sim._apply_oxygen_reservoir_exchange()

    assert reservoir.exchange_direction == 'none:no_melt_redox_capacity'
    assert reservoir.melt_redox_capacity_mol_per_ln_fO2 == pytest.approx(0.0)
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(before_fO2)
    assert reservoir.reference_T_K == pytest.approx(before_reference_T_K)
    assert sim.atom_ledger.mol_by_account('process.overhead_gas')['O2'] == (
        pytest.approx(before_overhead_o2)
    )
    assert len(sim.atom_ledger.transitions) == before_transition_count


def test_redox_reference_seed_builds_liquidus_curve_before_first_seed(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1450.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = None
    sim._sync_oxygen_reservoir_mirror()
    gate_calls = 0

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        gate_calls += 1
        return SimpleNamespace(
            status='ok',
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    sim._re_reference_melt_fO2_to_temperature(1450.0 + 273.15)

    assert gate_calls == 1
    assert sim.melt.oxygen_reservoir.reference_T_K == pytest.approx(1450.0 + 273.15)
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(-9.0)
    assert sim._last_melt_redox_liquidus_gate_diagnostic['status'] == 'ok'


def test_valid_redox_liquidus_curve_diagnostic_keeps_validated_bounds(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'test:valid-redox-bounds',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
        'path': ((1000.0, 0.0), (1300.0, 1.0)),
    }
    record = gate_curve_memo_record(
        curve,
        None,
        (),
        'live',
        provider_outcome=GateCurveProviderOutcome.PRODUCED,
    )
    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        lambda **_kwargs: record,
    )

    resolved_curve = sim._melt_redox_liquidus_gate_curve()

    assert resolved_curve['solidus_T_C'] == pytest.approx(1000.0)
    assert resolved_curve['liquidus_T_C'] == pytest.approx(1300.0)
    diagnostic = sim._last_melt_redox_liquidus_gate_diagnostic
    assert diagnostic['status'] == 'ok'
    assert diagnostic['solidus_T_C'] == pytest.approx(1000.0)
    assert diagnostic['liquidus_T_C'] == pytest.approx(1300.0)


def test_freeze_gate_pre_curve_window_builds_curve_on_first_staged_tick(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.start_campaign(CampaignPhase.C2A)
    sim.melt.temperature_C = sim.campaign_mgr.furnace_max_T_C
    original_dispatch = sim._dispatch_only
    gate_calls = 0

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                # 2026-07-02 ch2c: a nonzero stubbed flux now drives REAL committed
                # evaporation transitions -> evaporative redox source terms -> fO2
                # movement -> honest cache re-keys. These tests probe cache/gate
                # behavior on a QUIESCENT plateau, so the stub flux must be zero.
                diagnostic={'evaporation_flux_kg_hr': {'Na': 0.0}},
            )
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            gate_calls += 1
            return SimpleNamespace(
                status='ok',
                diagnostic={
                    'backend_status': 'ok',
                    'solidus_T_C': 1000.0,
                    'liquidus_T_C': 1300.0,
                },
            )
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    monkeypatch.setattr(sim, '_get_equilibrium', lambda: _equilibrium())

    ticks_to_curve = 0
    while getattr(sim, '_freeze_gate_liquid_fraction_cache', None) is None:
        assert ticks_to_curve < 3
        sim.step()
        ticks_to_curve += 1

    assert ticks_to_curve == 1
    assert gate_calls == sim._freeze_gate_cache_rebuild_count
    assert 1 <= gate_calls <= 5


def test_freeze_gate_pre_curve_tick_builds_curve_before_native_split(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.start_campaign(CampaignPhase.C2A)
    sim.melt.temperature_C = sim.campaign_mgr.furnace_max_T_C
    sim.melt.target_temperature_C = sim.campaign_mgr.furnace_max_T_C
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim.melt.oxygen_reservoir.reference_T_K = None
    sim._sync_oxygen_reservoir_mirror()
    original_dispatch = sim._dispatch_only

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 0.0}},
            )
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            return SimpleNamespace(
                status='ok',
                diagnostic={
                    'backend_status': 'ok',
                    'solidus_T_C': 1000.0,
                    'liquidus_T_C': 1300.0,
                },
            )
        return original_dispatch(intent, *args, **kwargs)

    respeciation_results: list[dict] = []
    native_results: list[dict] = []
    original_respeciation = sim._apply_fe_redox_respeciation
    original_native_split = sim._apply_native_fe_saturation_split

    def record_respeciation(**kwargs):
        result = original_respeciation(**kwargs)
        respeciation_results.append(dict(result))
        return result

    def record_native_split(*, sample_time_h=None):
        result = original_native_split(sample_time_h=sample_time_h)
        native_results.append(dict(result))
        return result

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    monkeypatch.setattr(sim, '_get_equilibrium', lambda: _equilibrium())
    monkeypatch.setattr(sim, '_apply_fe_redox_respeciation', record_respeciation)
    monkeypatch.setattr(sim, '_apply_native_fe_saturation_split', record_native_split)

    snapshot = sim.step()

    assert respeciation_results
    assert all(
        result.get('respeciation_status') != 'skipped_solid'
        for result in respeciation_results
    )
    assert native_results[0]['native_fe_event'] == 'native_fe_partitioned_saturation'
    assert native_results[0]['native_fe_partition']['native_fe_pool_mol'] > 0.0
    event = snapshot.fe_redox_split['native_fe_saturation_event']
    assert event['native_fe_event'] == 'native_fe_partitioned_saturation'
    assert snapshot.fe_redox_split['native_fe_partition'][
        'native_fe_pool_mol'
    ] > 0.0


def test_temperature_rereference_noop_skips_liquid_guard(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    temperature_K = 1500.0 + 273.15
    sim.melt.temperature_C = 1500.0
    sim.melt.oxygen_reservoir.reference_T_K = temperature_K

    def fail_guard(_temperature_K):
        raise AssertionError('constant-T re-reference should be a no-op')

    monkeypatch.setattr(sim, '_melt_redox_temperature_shift_is_liquid', fail_guard)

    sim._re_reference_melt_fO2_to_temperature(temperature_K)


def test_freeze_gate_enabled_quench_hysteresis_uses_last_liquid_reference(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.p_total_mbar = 10.0

    def fail_dispatch(*_args, **_kwargs):
        raise AssertionError('quenched redox guard must not dispatch')

    original_T_K = 1500.0 + 273.15
    remelt_T_K = 1650.0 + 273.15
    original_fO2 = -9.0
    sim.melt.temperature_C = 1500.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = original_fO2
    sim.melt.oxygen_reservoir.reference_T_K = original_T_K
    sim._sync_oxygen_reservoir_mirror()
    _install_freeze_gate_curve(sim)
    monkeypatch.setattr(sim, '_dispatch_only', fail_dispatch)

    sim.melt.temperature_C = 900.0
    sim._re_reference_melt_fO2_to_temperature(900.0 + 273.15)
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        original_fO2,
    )
    assert sim.melt.oxygen_reservoir.reference_T_K == pytest.approx(original_T_K)

    sim.melt.temperature_C = 1650.0
    sim._re_reference_melt_fO2_to_temperature(remelt_T_K)
    expected_hot = (
        original_fO2
        + kress91_ln_fO2_temperature_delta(
            original_T_K,
            remelt_T_K,
            reference_pressure_bar=sim.melt.p_total_mbar / 1000.0,
            target_pressure_bar=sim.melt.p_total_mbar / 1000.0,
        )
        / math.log(10.0)
    )
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        expected_hot,
        abs=1.0e-9,
    )
    assert sim.melt.oxygen_reservoir.reference_T_K == pytest.approx(remelt_T_K)

    sim.melt.temperature_C = 1500.0
    sim._re_reference_melt_fO2_to_temperature(original_T_K)
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        original_fO2,
        abs=1.0e-9,
    )
    assert sim.melt.oxygen_reservoir.reference_T_K == pytest.approx(original_T_K)


def test_freeze_gate_cache_quantization_holds_super_liquidus_ticks(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.start_campaign(CampaignPhase.C2A)
    # Start AT the continuous target so the melt holds a stable super-liquidus
    # plateau across the 10 steps — that is what makes the freeze-gate liquid-
    # fraction cache quantize (hold) instead of rebuilding every tick. The C2A
    # continuous target is now furnace_max_T_C (S2a1b); pin the start there
    # (was hardcoded 1600, which only plateaued under the old 1600 cap).
    sim.melt.temperature_C = sim.campaign_mgr.furnace_max_T_C
    original_dispatch = sim._dispatch_only
    gate_calls = 0

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                # 2026-07-02 ch2c: a nonzero stubbed flux now drives REAL committed
                # evaporation transitions -> evaporative redox source terms -> fO2
                # movement -> honest cache re-keys. These tests probe cache/gate
                # behavior on a QUIESCENT plateau, so the stub flux must be zero.
                diagnostic={'evaporation_flux_kg_hr': {'Na': 0.0}},
            )
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            gate_calls += 1
            return SimpleNamespace(
                status='ok',
                diagnostic={
                    'backend_status': 'ok',
                    'solidus_T_C': 1000.0,
                    'liquidus_T_C': 1300.0,
                    'liquid_fraction_path': (
                        {'temperature_C': 1000.0, 'liquid_fraction': 0.0},
                        {'temperature_C': 1150.0, 'liquid_fraction': 0.5},
                        {'temperature_C': 1300.0, 'liquid_fraction': 1.0},
                    ),
                },
            )
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    monkeypatch.setattr(sim, '_get_equilibrium', lambda: _equilibrium())

    factors = []
    balance_errors = []
    cache_ids = []
    for _ in range(10):
        snapshot = sim.step()
        factors.append(sim._last_freeze_gate_diagnostic['liquid_fraction'])
        balance_errors.append(abs(snapshot.mass_balance_error_pct))
        cache_ids.append(id(sim._freeze_gate_liquid_fraction_cache))

    cache_rebuild_count = sim._freeze_gate_cache_rebuild_count
    # The first hot tick can materialize several distinct redox/cache bins; the
    # quiescent plateau must then hold the cache rather than churn every tick.
    assert 1 <= cache_rebuild_count <= 5
    assert gate_calls == cache_rebuild_count
    assert len(set(cache_ids)) <= cache_rebuild_count
    assert factors == [factors[0]] * len(factors)
    assert factors == [1.0] * 10
    assert max(balance_errors) <= 5e-12


def test_freeze_gate_cache_key_includes_pressure_and_fo2(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )

    baseline = sim._freeze_gate_cache_key(pressure_bar=1.00, fO2_log=-9.0)
    same = sim._freeze_gate_cache_key(pressure_bar=1.004, fO2_log=-9.04)
    different_pressure = sim._freeze_gate_cache_key(
        pressure_bar=1.02,
        fO2_log=-9.0,
    )
    different_fO2 = sim._freeze_gate_cache_key(
        pressure_bar=1.00,
        fO2_log=-7.9,
    )

    assert same == baseline
    assert different_pressure != baseline
    assert different_fO2 != baseline


@pytest.mark.parametrize('distinct_buffers', [False, True])
def test_freeze_gate_local_key_distinguishes_nonabsolute_redox_states(
    distinct_buffers,
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    states = _freeze_gate_redox_state_pair(
        distinct_buffers=distinct_buffers,
        monkeypatch=monkeypatch,
    )
    fO2_values = [
        state.log_fO2_at(REDOX_STATE_REFERENCE_T_K)
        for state in states
    ]

    keys = [
        sim._freeze_gate_cache_key(
            pressure_bar=1.0,
            fO2_log=fO2_log,
            redox_state=state,
        )
        for state, fO2_log in zip(states, fO2_values)
    ]

    assert keys[0] != keys[1]


@pytest.mark.parametrize('memo_site', ['local', 'keyed', 'shared'])
@pytest.mark.parametrize(
    'distinct_buffers',
    [False, True],
    ids=['same-buffer-different-offsets', 'different-buffers-same-fO2'],
)
def test_freeze_gate_memos_do_not_alias_nonabsolute_redox_states(
    memo_site,
    distinct_buffers,
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    states = _freeze_gate_redox_state_pair(
        distinct_buffers=distinct_buffers,
        monkeypatch=monkeypatch,
    )
    if memo_site == 'shared':
        sims = [
            _build_freeze_gate_sim(
                vapor_pressure_data,
                feedstocks_data,
                setpoints_data,
                enabled=True,
            )
            for _ in states
        ]
        for sim in sims:
            sim.backend = sims[0].backend
        shared_cache = {}
        for sim in sims:
            sim._freeze_gate_shared_curve_cache = shared_cache
    else:
        sims = [
            _build_freeze_gate_sim(
                vapor_pressure_data,
                feedstocks_data,
                setpoints_data,
                enabled=True,
            )
        ]

    calls = []
    curves = []
    expected_shared_keys = []
    for index, state in enumerate(states):
        sim = sims[index] if memo_site == 'shared' else sims[0]
        _set_freeze_gate_redox_state(sim, state)
        _install_redox_sensitive_gate_curve(sim, calls)
        if memo_site == 'shared':
            expected_key = _freeze_gate_key_for_current_state(
                sim,
                redox_state=state,
            )
            identity = state.cache_identity()
            assert identity is not None
            assert expected_key[-1] == tuple(sorted(identity.items()))
            expected_shared_keys.append(expected_key)
        if memo_site == 'keyed':
            record = sim._melt_redox_liquidus_gate_record(
                redox_state=state,
            )
            curves.append(record['curve'])
        else:
            curves.append(sim._freeze_gate_curve(redox_state=state))

    assert len(calls) == 2
    assert curves[0] != curves[1]
    if memo_site == 'shared':
        assert set(shared_cache) == set(expected_shared_keys)


def test_keyed_freeze_gate_memo_hits_without_local_slot_and_keeps_redox_key(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    state_a, state_b = _freeze_gate_redox_state_pair(
        distinct_buffers=False,
        monkeypatch=monkeypatch,
    )
    calls = []
    _set_freeze_gate_redox_state(sim, state_a)
    _install_redox_sensitive_gate_curve(sim, calls)

    first = sim._melt_redox_liquidus_gate_record(redox_state=state_a)
    key_a = _freeze_gate_key_for_current_state(sim, redox_state=state_a)
    identity_a = state_a.cache_identity()
    assert identity_a is not None
    assert key_a[-1] == tuple(sorted(identity_a.items()))
    assert key_a in sim._freeze_gate_liquid_fraction_curve_memo

    sim._freeze_gate_liquid_fraction_cache = None
    same_state_hit = sim._melt_redox_liquidus_gate_record(
        redox_state=state_a,
    )
    assert same_state_hit['disposition'] == 'memo-hit'
    assert same_state_hit['curve'] == first['curve']
    assert len(calls) == 1

    sim._freeze_gate_liquid_fraction_cache = None
    _set_freeze_gate_redox_state(sim, state_b)
    second = sim._melt_redox_liquidus_gate_record(redox_state=state_b)
    key_b = _freeze_gate_key_for_current_state(sim, redox_state=state_b)
    identity_b = state_b.cache_identity()
    assert identity_b is not None
    assert key_b[-1] == tuple(sorted(identity_b.items()))
    assert key_b in sim._freeze_gate_liquid_fraction_curve_memo
    assert key_a != key_b
    assert second['curve'] != first['curve']
    assert len(calls) == 2


@pytest.mark.parametrize(("composition_wt_pct", "expected_reason"), [
    ({"Al2O3": 100.0}, "silicate_window"),
    (
        {"SiO2": 20.0, "MgO": 20.0, "NaCl": 60.0},
        "forbidden_species",
    ),
])
def test_magemin_out_of_domain_bulk_bypasses_freeze_gate_caches(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    composition_wt_pct,
    expected_reason,
):
    from simulator.melt_backend.magemin import MAGEMinBackend
    from simulator.reduced_real_determinism import PT0CacheMiss

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    ledger_composition_wt_pct = dict(composition_wt_pct)
    if 'FeOt' in ledger_composition_wt_pct:
        ledger_composition_wt_pct['FeO'] = (
            ledger_composition_wt_pct.get('FeO', 0.0)
            + ledger_composition_wt_pct.pop('FeOt')
        )
    composition_mol = {
        species: amount / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in ledger_composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        composition_mol,
        source='b-1225 cache refusal pin',
        material_origin='feedstock',
    )
    sim.atom_ledger = ledger
    key, domain_reason = sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(sim.melt.p_total_mbar) / 1000.0,
        fO2_log=sim._freeze_gate_redox_key_fO2_log(
            fO2_log=float(sim._current_melt_redox_fO2_log()),
        ),
    )
    assert domain_reason == expected_reason
    live = MAGEMinBackend().equilibrate(
        1200.0,
        composition_kg=composition_wt_pct,
        species_formula_registry=sim.species_formula_registry,
    )
    assert live.status == 'out_of_domain'
    assert live.diagnostics['backend_status_reason'] == domain_reason
    cached_record = gate_curve_memo_record(
        {
            'source': 'gate_liquid_fraction:test-cache',
            'status': 'ok',
            'solidus_T_C': 900.0,
            'liquidus_T_C': 1300.0,
            'path': ((900.0, 0.0), (1300.0, 1.0)),
        },
        None,
        (),
        'live',
    )
    sim._freeze_gate_liquid_fraction_cache = {
        'key': key,
        **cached_record,
    }
    sim._freeze_gate_shared_curve_cache = {key: cached_record}
    sim._freeze_gate_liquid_fraction_curve_memo = {key: cached_record}
    sim._freeze_gate_held_curve_record = {
        'hour': int(sim.melt.hour),
        'provider': 'magemin',
        'record': cached_record,
    }

    class ReplaySpy:
        replay_enabled = True

        def __init__(self):
            self.calls = 0

        def replay_gate_curve(self, *_args, **_kwargs):
            self.calls += 1
            return cached_record['curve']

    store = ReplaySpy()
    monkeypatch.setattr(sim, '_pt0_store', lambda: store, raising=False)
    live_dispatch_calls = []

    def fail_live_dispatch(*_args, **_kwargs):
        live_dispatch_calls.append(True)
        raise RuntimeError('live gate dispatch reached')

    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_from_gate_dispatch',
        fail_live_dispatch,
    )
    # Strict replay refuses an out-of-domain identity before dispatch. A live
    # call here would violate the fail-loud replay policy.
    with pytest.raises(PT0CacheMiss, match='gate identity cannot be replayed'):
        sim._freeze_gate_curve_record()
    assert store.calls == 0
    assert live_dispatch_calls == []

    def fail_live_record(**_kwargs):
        raise RuntimeError('live gate record reached')

    monkeypatch.setattr(sim, '_freeze_gate_curve_record', fail_live_record)
    with pytest.raises(RuntimeError, match='live gate record reached'):
        sim._melt_redox_liquidus_gate_record()


def test_same_hour_held_magemin_curve_is_bound_to_its_domain_verdict(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)

    def set_bulk(silica_wt_pct):
        composition_wt_pct = {
            'SiO2': silica_wt_pct,
            'MgO': 50.0,
            'FeO': 100.0 - silica_wt_pct - 50.0,
        }
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            composition_mol,
            source='same-hour held MAGEMin domain test',
            material_origin='feedstock',
        )
        sim.atom_ledger = ledger

    set_bulk(30.001)
    successful_record = sim._freeze_gate_curve_record()
    assert successful_record['curve'].get('authority') is None
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()

    trace['fail'] = True
    failed_record = sim._freeze_gate_curve_record()
    assert failed_record['curve']['gate_provider_refusal'][
        'qualification'
    ] == 'held_last_good_curve'
    assert sim._freeze_gate_held_curve_record['domain_identity'].matches(
        sim._freeze_gate_current_magemin_domain_identity
    )

    set_bulk(29.999)
    recomputed = sim._freeze_gate_curve_record()

    assert trace['provider_diagnostics'][-1]['authority'] == 'extrapolated'
    assert recomputed['curve'].get('gate_provider_refusal', {}).get(
        'qualification'
    ) != 'held_last_good_curve'


def test_same_hour_held_magemin_curve_is_bound_to_redox_control(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    trace = _install_magemin_subprocess_gate(sim, monkeypatch)
    state_a, state_b = _freeze_gate_redox_state_pair(
        distinct_buffers=True,
        monkeypatch=monkeypatch,
    )
    assert state_a.log_fO2_at(REDOX_STATE_REFERENCE_T_K) == (
        state_b.log_fO2_at(REDOX_STATE_REFERENCE_T_K)
    )

    _set_freeze_gate_redox_state(sim, state_a)
    successful_record = sim._freeze_gate_curve_record(redox_state=state_a)
    assert successful_record['curve'].get('authority') is None
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()

    trace['fail'] = True
    held_record = sim._freeze_gate_curve_record(redox_state=state_a)
    assert held_record['curve']['gate_provider_refusal'][
        'qualification'
    ] == 'held_last_good_curve'
    assert sim._freeze_gate_held_curve_record['redox_state_identity'] == state_a

    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()
    previous_dispatches = len(trace['provider_diagnostics'])
    other_control_record = sim._freeze_gate_curve_record(redox_state=state_b)

    assert len(trace['provider_diagnostics']) == previous_dispatches + 1
    assert other_control_record['curve'].get('gate_provider_refusal', {}).get(
        'qualification'
    ) != 'held_last_good_curve'


def test_same_hour_floor_pin_is_bound_to_redox_control(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    state_a, state_b = _freeze_gate_redox_state_pair(
        distinct_buffers=True,
        monkeypatch=monkeypatch,
    )
    assert state_a.log_fO2_at(REDOX_STATE_REFERENCE_T_K) == (
        state_b.log_fO2_at(REDOX_STATE_REFERENCE_T_K)
    )
    domain_identity = MAGEMinDomainIdentity(
        'in_band',
        'clear',
        None,
        None,
    )
    monkeypatch.setattr(
        sim,
        '_melt_redox_gate_current_pin_verdict',
        lambda: (domain_identity, True),
    )
    fallback = sim._melt_redox_liquidus_floor_fallback(
        source='none:liquidus_unavailable',
        reason='test timeout',
        liquidus_status='unavailable',
        redox_state=state_a,
    )
    sim._melt_redox_gate_authority_this_tick = fallback
    sim._melt_redox_gate_authority_tick_hour = int(sim.melt.hour)
    sim._melt_redox_gate_authority_tick_verdict_identity = domain_identity

    same_control = sim._melt_redox_gate_current_hour_pin(
        redox_state=state_a,
    )
    assert same_control == (True, fallback, False)

    sim._melt_redox_gate_authority_this_tick = fallback
    sim._melt_redox_gate_authority_tick_hour = int(sim.melt.hour)
    sim._melt_redox_gate_authority_tick_verdict_identity = domain_identity
    other_control = sim._melt_redox_gate_current_hour_pin(
        redox_state=state_b,
    )
    assert other_control == (False, None, True)
    assert sim._melt_redox_gate_authority_this_tick is fallback


def test_same_hour_floor_fallback_pin_retries_after_refused_replacement(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    pinned_verdict = MAGEMinDomainIdentity(
        'in_band', 'clear', None, None,
    )
    current_verdict = MAGEMinDomainIdentity(
        'extrapolated', 'clear', (30.0, 80.0), 'new bulk',
    )
    sim._freeze_gate_current_magemin_domain_identity = pinned_verdict
    pinned = sim._melt_redox_liquidus_floor_fallback(
        source='none:liquidus_unavailable',
        reason='initial timeout',
        liquidus_status='unavailable',
    )
    replacement = replace(
        pinned,
        reason='replacement floor',
        verdict_identity=current_verdict,
    )
    sim._melt_redox_gate_authority_this_tick = pinned
    sim._melt_redox_gate_authority_tick_hour = int(sim.melt.hour)
    sim._melt_redox_gate_authority_tick_verdict_identity = pinned_verdict
    monkeypatch.setattr(
        sim,
        '_melt_redox_gate_current_pin_verdict',
        lambda: (current_verdict, True),
    )

    refresh_calls = []

    def refresh(**_kwargs):
        refresh_calls.append(None)
        if len(refresh_calls) == 1:
            raise EvaporationFluxRefusal(
                'replacement unavailable', {'reason': 'temporary refusal'}
            )
        return replacement

    monkeypatch.setattr(sim, '_melt_redox_liquidus_gate_record', refresh)

    with pytest.raises(EvaporationFluxRefusal, match='replacement unavailable'):
        sim.liquid_feo_domain_at(1400.0 + 273.15)
    assert sim._melt_redox_gate_authority_this_tick is pinned

    domain = sim.liquid_feo_domain_at(1400.0 + 273.15)
    assert len(refresh_calls) == 2
    assert domain.source == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    assert sim._melt_redox_gate_authority_this_tick is replacement


def test_worker_timeout_last_good_matches_current_evaluated_silica_verdict(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.engine_pool import EngineWorkerTimeout

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    _install_magemin_subprocess_gate(sim, monkeypatch)

    def set_bulk(silica_wt_pct):
        composition_wt_pct = {
            'SiO2': silica_wt_pct,
            'MgO': 50.0,
            'FeO': 100.0 - silica_wt_pct - 50.0,
        }
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            composition_mol,
            source='MAGEMin timeout last-good domain test',
            material_origin='feedstock',
        )
        sim.atom_ledger = ledger

    set_bulk(30.001)
    successful_record = sim._freeze_gate_curve_record()
    assert successful_record['curve'].get('authority') is None
    last_good_identity = sim._freeze_gate_last_good_curve[
        'magemin_domain_identity'
    ]
    assert last_good_identity.silica_verdict == 'in_band'

    set_bulk(29.999)
    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    backend = provider._backend
    timeout_calls = []

    def timeout_worker(**kwargs):
        timeout_calls.append(kwargs['bulk_projection'].composition_wt_pct)
        raise EngineWorkerTimeout(
            'MAGEMin worker', 0.01, phase='job',
        )

    monkeypatch.setattr(backend, '_call_magemin', timeout_worker)
    failed_record = sim._freeze_gate_curve_record()

    assert len(timeout_calls) == 2
    assert failed_record['curve']['gate_provider_refusal'][
        'qualification'
    ] == 'first_call_kress91_floor_prediction'
    assert failed_record['curve']['gate_provider_refusal']['authority'] == (
        'extrapolated (lower-rung)'
    )
    assert failed_record['curve']['gate_provider_refusal']['certified_band'] == {
        'sio2_wt_pct': [30.0, 80.0],
    }
    assert failed_record['curve'] != successful_record['curve']
    held_identity = sim._freeze_gate_held_curve_record['domain_identity']
    assert held_identity.silica_verdict == 'extrapolated'
    assert not held_identity.matches(last_good_identity)

    # A floor is a tick-local answer to the identity that produced it. A new
    # in-band request must run through the provider again instead of reading
    # the out-of-band held floor.
    sim._freeze_gate_last_good_curve = None
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()
    set_bulk(30.001)
    timeout_count = len(timeout_calls)
    other_identity_record = sim._freeze_gate_curve_record()
    assert len(timeout_calls) == timeout_count + 2
    assert other_identity_record['curve']['gate_provider_refusal'][
        'qualification'
    ] == 'first_call_kress91_floor_prediction'
    assert 'certified_band' not in other_identity_record['curve'][
        'gate_provider_refusal'
    ]
    assert sim._freeze_gate_held_curve_record['domain_identity'].silica_verdict == (
        'in_band'
    )


@pytest.mark.parametrize('slot_failure', [False, True])
def test_double_timeout_held_curve_keeps_magemin_flag_for_feo_activity(
    slot_failure,
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.engine_pool import EngineWorkerTimeout, _EngineSlotUnavailable
    from simulator.fe_redox import (
        MAGEMIN_DOMAIN_IDENTITY_KIND,
        calphad_ferrous_feo_activity_diagnostic,
    )

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    _install_magemin_subprocess_gate(sim, monkeypatch)

    def set_bulk(silica_wt_pct):
        composition_wt_pct = {
            'SiO2': silica_wt_pct,
            'MgO': 10.0,
            'FeO': 90.0 - silica_wt_pct,
        }
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger = AtomLedger(registry=sim.atom_ledger.registry)
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            composition_mol,
            source='same-domain MAGEMin timeout provenance test',
            material_origin='feedstock',
        )
        sim.atom_ledger = ledger

    set_bulk(80.001)
    successful_curve = (
        sim._establish_melt_redox_gate_authority_for_current_hour()
    )
    assert successful_curve['authority'] == 'extrapolated'
    assert successful_curve['certified_band'] == {
        'sio2_wt_pct': [30.0, 80.0],
    }
    last_good_identity = sim._freeze_gate_last_good_curve[
        'magemin_domain_identity'
    ]

    completed_hour = int(sim.melt.hour)
    sim._clear_melt_redox_gate_authority_for_completed_hour(completed_hour)
    sim.melt.hour += 1
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()
    sim._freeze_gate_shared_curve_cache = {}
    backend = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )._backend
    timeout_calls = []

    def timeout_worker(**kwargs):
        timeout_calls.append(kwargs['bulk_projection'].composition_wt_pct)
        if slot_failure:
            raise _EngineSlotUnavailable('stalled MAGEMin slot')
        raise EngineWorkerTimeout('MAGEMin worker', 0.01, phase='job')

    monkeypatch.setattr(backend, '_call_magemin', timeout_worker)
    if slot_failure:
        with pytest.raises(_EngineSlotUnavailable):
            sim._establish_melt_redox_gate_authority_for_current_hour()
        assert len(timeout_calls) == 1
        assert sim._freeze_gate_held_curve_record is None
        assert sim._freeze_gate_shared_curve_cache == {}
        return
    held_curve = sim._establish_melt_redox_gate_authority_for_current_hour()

    assert len(timeout_calls) == 2
    assert held_curve['authority'] == 'extrapolated'
    assert held_curve['certified_band'] == {
        'sio2_wt_pct': [30.0, 80.0],
    }
    assert held_curve['gate_provider_refusal']['qualification'] == (
        'held_last_good_curve'
    )
    assert sim._freeze_gate_held_curve_record[
        'domain_identity'
    ].matches(last_good_identity)
    assert held_curve['gate_provider_step_down']['magemin_sourced'] is True
    assert sim._freeze_gate_last_good_curve[
        'magemin_domain_identity'
    ].matches(sim._freeze_gate_current_magemin_domain_identity)

    temperature_K = 1800.0 + 273.15
    activity = calphad_ferrous_feo_activity_diagnostic(
        comp_wt=sim.melt.composition_wt_pct(),
        fO2_log=float(sim._compute_intrinsic_melt_fO2()),
        T_K=temperature_K,
        pressure_bar=float(sim.melt.p_total_mbar) / 1000.0,
        liquid_domain=sim.liquid_feo_domain_at(temperature_K),
    )
    identity_notice = next(
        notice
        for notice in activity['notices']
        if notice['kind'] == MAGEMIN_DOMAIN_IDENTITY_KIND
    )
    assert identity_notice['authority'] == 'extrapolated'
    assert identity_notice['certified_band'] == {
        'sio2_wt_pct': [30.0, 80.0],
    }


@pytest.mark.parametrize(
    ('composition_wt_pct', 'expected_reason'),
    [
        pytest.param({'MnO': 100.0}, 'silicate_window', id='no-positive-ig'),
        pytest.param({}, 'major_sum', id='empty-cleaned-melt'),
    ],
)
def test_freeze_gate_magemin_precheck_skips_silica_verdict(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    composition_wt_pct,
    expected_reason,
):
    import simulator.melt_backend.magemin as magemin_module

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    if composition_wt_pct:
        composition_mol = {
            species: amount / resolve_species_formula(
                species,
                sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, amount in composition_wt_pct.items()
        }
        ledger.load_external_mol(
            _CLEANED_MELT_ACCOUNT,
            composition_mol,
            source='MAGEMin precheck silica verdict regression',
            material_origin='feedstock',
        )
    sim.atom_ledger = ledger

    def unexpected_verdict(*_args, **_kwargs):
        pytest.fail('precheck refusal must precede the silica verdict helper')

    monkeypatch.setattr(
        magemin_module,
        'evaluated_silica_verdict',
        unexpected_verdict,
    )
    key, reason = sim._freeze_gate_cache_key_and_domain(
        pressure_bar=float(sim.melt.p_total_mbar) / 1000.0,
        fO2_log=sim._freeze_gate_redox_key_fO2_log(
            fO2_log=float(sim._current_melt_redox_fO2_log()),
        ),
    )

    assert key is not None
    assert reason == expected_reason


@pytest.mark.parametrize(
    ("composition_wt_pct", "projected_retry", "expected_gate_input"),
    [
        (
            {"SiO2": 50.0, "MgO": 50.0},
            False,
            # 50+50=100 wt%; the submitted values are unchanged.
            {"SiO2": 50.0, "MgO": 50.0},
        ),
        (
            {"SiO2": 20.0, "MgO": 80.0},
            False,
            # 20+80=100 wt%; the submitted values are unchanged.
            {"SiO2": 20.0, "MgO": 80.0},
        ),
        (
            {
                "SiO2": 50.0,
                "MgO": 29.0,
                "FeO": 10.0,
                "P2O5": 10.0,
                "MnO": 1.0,
            },
            True,
            # Retained mass is 50+29+10=89; 100*(50,29,10)/89 gives
            # (56.17977528089888, 32.58426966292135, 11.235955056179776).
            {
                "SiO2": 56.17977528089888,
                "MgO": 32.58426966292135,
                "FeO": 11.235955056179776,
            },
        ),
        (
            {"SiO2": 79.0, "MgO": 16.0, "P2O5": 5.0},
            True,
            # P2O5 is dropped; 100*(79,16)/95 gives (83.15789473684211,
            # 16.842105263157894).
            {"SiO2": 83.15789473684211, "MgO": 16.842105263157894},
        ),
        (
            {"SiO2": 29.0, "MgO": 66.0, "P2O5": 5.0},
            True,
            # P2O5 is dropped; 100*(29,66)/95 gives (30.526315789473685,
            # 69.47368421052632).
            {"SiO2": 30.526315789473685, "MgO": 69.47368421052632},
        ),
        (
            {
                "SiO2": 50.0,
                "MgO": 35.0,
                "FeO": 5.0,
                "O": 5.0,
                "P2O5": 5.0,
            },
            True,
            # FeO 5 + O 5 contributes 10 g FeO-equivalent; after dropping
            # P2O5, 50+35+10=95 and 100*(50,35,10)/95 gives these values.
            {
                "SiO2": 52.63157894736842,
                "MgO": 36.8421052631579,
                "FeO": 10.526315789473685,
            },
        ),
        (
            {"SiO2": 20.0, "MgO": 20.0, "NaCl": 60.0},
            False,
            # NaCl is dropped; 20+20=40 and 100*(20,20)/40=(50,50).
            {"SiO2": 50.0, "MgO": 50.0},
        ),
        (
            {
                "SiO2": 49.0,
                "MgO": 20.0,
                "Al2O3": 20.0,
                "CaO": 8.5,
                "H2O": 2.5,
            },
            False,
            # 49+20+20+8.5+2.5=100 wt%; these values stay unchanged.
            {
                "SiO2": 49.0,
                "MgO": 20.0,
                "Al2O3": 20.0,
                "CaO": 8.5,
                "H2O": 2.5,
            },
        ),
    ],
)
def test_magemin_cache_classifier_matches_live_gate_decision(
    monkeypatch,
    composition_wt_pct,
    projected_retry,
    expected_gate_input,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.melt_backend.base import project_melt_to_oxide_projection
    from simulator.melt_backend.magemin import MAGEMinBackend
    import simulator.melt_backend.magemin as magemin_module

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    composition_mol = {
        species: amount / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        composition_mol,
        source='b-1225 cache/live gate parity pin',
        material_origin='feedstock',
    )
    sim.atom_ledger = ledger

    owner_calls = []
    gate_inputs = []
    original_owner = MAGEMinBackend._submitted_bulk_and_domain_verdict
    original_validate = (
        magemin_module._validate_magemin_projection_with_reason
    )

    def capture_gate_input(composition, **kwargs):
        gate_inputs.append(dict(composition))
        return original_validate(composition, **kwargs)

    def capture_owner(self, *args, **kwargs):
        gate_start = len(gate_inputs)
        bulk, verdict, domain_projection, threshold_reason = original_owner(
            self,
            *args,
            **kwargs,
        )
        owner_calls.append((bulk, verdict, gate_inputs[gate_start:]))
        return bulk, verdict, domain_projection, threshold_reason

    monkeypatch.setattr(
        magemin_module,
        '_validate_magemin_projection_with_reason',
        capture_gate_input,
    )
    monkeypatch.setattr(
        MAGEMinBackend,
        '_submitted_bulk_and_domain_verdict',
        capture_owner,
    )
    _key, cache_reason = sim._freeze_gate_cache_key_and_domain(
        pressure_bar=1.0,
        fO2_log=-9.0,
    )

    backend = MAGEMinBackend()
    equilibrium_kwargs = {
        'composition_kg': composition_wt_pct,
        'species_formula_registry': sim.species_formula_registry,
    }
    if projected_retry:
        source_projection = project_melt_to_oxide_projection(
            composition_kg=composition_wt_pct,
            composition_mol=None,
            oxide_basis=backend._MAGEMIN_INPUT_BASIS,
            species_formula_registry=sim.species_formula_registry,
        )
        submitted_projection = backend._build_db_bulk_projection(
            source_projection.oxide_wt_pct
        )
        equilibrium_kwargs['projected_oxide_wt_pct'] = (
            submitted_projection.composition_wt_pct
        )
    live_result = backend.equilibrate(1200.0, **equilibrium_kwargs)
    live_domain_reason = (
        (live_result.diagnostics or {}).get('backend_status_reason')
        if live_result.status == 'out_of_domain'
        else None
    )

    projection_refusal = (
        projected_retry
        and cache_reason is not None
        and getattr(_key, 'magemin_domain_identity', None) is not None
        and _key.magemin_domain_identity.projection_threshold_verdict
        == 'refused'
    )
    if projection_refusal:
        # The cache classifies the original source bulk. The live call below
        # receives the already-projected retry, which no longer contains the
        # refused component and therefore cannot report that source refusal.
        assert cache_reason.startswith('composition_projected_over_threshold:')
        assert live_result.status == 'unavailable'
    else:
        assert cache_reason == live_domain_reason
    if cache_reason is None:
        assert live_result.status == 'unavailable'
    elif not projection_refusal:
        assert live_result.status == 'out_of_domain'

    assert len(owner_calls) == 2
    assert (owner_calls[0][1][0], owner_calls[0][1][2]) == (
        owner_calls[1][1][0],
        owner_calls[1][1][2],
    )
    assert len(owner_calls[0][2]) == 1
    assert len(owner_calls[1][2]) == 1
    for _bulk, _verdict, gate_input in owner_calls:
        assert set(gate_input[0]) == set(expected_gate_input)
        for species, amount in expected_gate_input.items():
            assert gate_input[0][species] == pytest.approx(
                amount, rel=0.0, abs=1e-9
            )
    if owner_calls[0][0] is not None and owner_calls[1][0] is not None:
        cache_bulk = owner_calls[0][0].composition_wt_pct
        live_bulk = owner_calls[1][0].composition_wt_pct
        assert set(cache_bulk) == set(live_bulk)
        for species, amount in cache_bulk.items():
            assert amount == pytest.approx(
                live_bulk[species], rel=0.0, abs=1e-9
            )


def test_absolute_redox_states_keep_freeze_gate_cache_reuse(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    states = (RedoxState.absolute(-9.0), RedoxState.absolute(-9.0))
    calls = []
    _install_redox_sensitive_gate_curve(sim, calls)

    curves = []
    for state in states:
        _set_freeze_gate_redox_state(sim, state)
        curves.append(sim._freeze_gate_curve(redox_state=state))

    assert len(calls) == 1
    assert curves[0] == curves[1]


def test_gate_curve_origin_compares_query_redox_state(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    state_a = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.1)
    state_b = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2)
    curve = {
        'source': 'gate_liquid_fraction:analytical-test',
        'status': 'ok',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1300.0,
    }
    record = admission_module.write_gate_curve_memo_record(
        sim,
        curve,
        redox_state=state_a,
    )

    assert admission_module.gate_curve_memo_origin_matches(
        sim,
        curve,
        record['origin'],
        fresh_evidence=False,
        redox_state=state_a,
    )
    assert not admission_module.gate_curve_memo_origin_matches(
        sim,
        curve,
        record['origin'],
        fresh_evidence=False,
        redox_state=state_b,
    )


def test_shared_freeze_gate_curve_cache_reuses_same_analytical_producer(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    shared_cache = {}
    sims = [
        _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        for _ in range(4)
    ]
    calls = []
    curve = {
        'source': 'gate_liquid_fraction:analytical-test',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1300.0,
    }
    expected_curve = _freeze_gate_curve_fixture(sims[0], curve)
    analytical_backend = sims[0].backend
    for index, sim in enumerate(sims):
        sim.backend = analytical_backend
        sim._freeze_gate_shared_curve_cache = shared_cache
        sim._freeze_gate_curve_from_gate_dispatch = (
            lambda reasons, *, fO2_log, repair_notices=None, redox_state=None, index=index, sim=sim: (
                calls.append(index)
                or _freeze_gate_curve_with_outcome(sim, curve)
            )
        )

    first = sims[0]._freeze_gate_curve()
    second = sims[1]._freeze_gate_curve()

    assert calls == [0]
    assert second == first == expected_curve
    assert len(shared_cache) == 1


def test_shared_freeze_gate_curve_cache_uses_registered_authoritative_supplier(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from engines.alphamelts import AlphaMELTSProvider
    from simulator.melt_backend.base import RealBackendAuthority, RealBackendFamily
    from simulator.melt_backend.liquidus import LiquidusSolidusResult
    from tests.test_alphamelts_provider import (
        _FakeAlphaMELTSBackend,
        _build_equilibrium_for_basalt,
    )

    class RegisteredAlphaBackend(_FakeAlphaMELTSBackend, RealBackendAuthority):
        real_backend_family = RealBackendFamily.ALPHAMELTS

        def get_engine_version(self):
            return f'fake-alphamelts {self._finder_result.liquidus_T_C}'

    sims = []
    backends = []
    for liquidus in (1300.0, 1500.0):
        sim = _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        sim.melt.temperature_C = 1600.0
        sim.melt.p_total_mbar = 10.0
        # EC sampling reads equilibrate().liquid_fraction, not the finder
        # result's liquid_fraction field. The helper's 0.8 sits below the
        # liquid band at the declared liquidus, so the freeze gate refuses
        # the curve. This supplier declares a liquidus, so the sample there
        # is fully liquid.
        equilibrium = _build_equilibrium_for_basalt()
        equilibrium.liquid_fraction = 1.0
        backend = RegisteredAlphaBackend(
            mode='python_api',
            equilibrium=equilibrium,
            finder_result=LiquidusSolidusResult(
                liquidus_T_C=liquidus,
                solidus_T_C=1000.0,
                liquid_fraction=1.0,
                status='ok',
            ),
        )
        sim._chem_registry.register(
            AlphaMELTSProvider(backend),
            [ChemistryIntent.GATE_LIQUID_FRACTION],
        )
        assert isinstance(sim.backend, InternalAnalyticalBackend)
        sims.append(sim)
        backends.append(backend)

    first = sims[0]._freeze_gate_curve_record()
    expected = sims[1]._freeze_gate_curve_record()
    assert backends[0].finder_calls
    assert backends[1].finder_calls
    assert first['curve']['liquidus_T_C'] == 1300.0
    assert expected['curve']['liquidus_T_C'] == 1500.0
    assert (
        first['origin']['producer_configuration']
        == expected['origin']['producer_configuration']
    )

    receiver = sims[1]
    receiver._freeze_gate_liquid_fraction_cache = None
    backends[1].finder_calls.clear()
    backends[1].calls.clear()
    key = _freeze_gate_key_for_current_state(receiver)
    receiver._freeze_gate_shared_curve_cache = {key: first}

    actual = receiver._freeze_gate_curve_record()

    assert actual['curve'] == expected['curve']
    assert actual['curve']['liquidus_T_C'] == 1500.0
    assert backends[1].finder_calls


def test_registered_opaque_gate_supplier_is_unproven(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim, supplier = _build_opaque_gate_supplier_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        1300.0,
    )

    record = sim._freeze_gate_curve_record()

    assert supplier.requests
    assert record['origin']['producer_evidence'] == 'unproven'


def test_registered_opaque_gate_suppliers_cannot_share_foreign_curve(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.engine_binding_admission import binding_admission_run_notice

    first, _ = _build_opaque_gate_supplier_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        1300.0,
    )
    receiver, supplier = _build_opaque_gate_supplier_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        1500.0,
    )
    first_record = first._freeze_gate_curve_record()
    expected = receiver._freeze_gate_curve_record()
    assert first_record['curve']['liquidus_T_C'] == 1300.0
    assert expected['curve']['liquidus_T_C'] == 1500.0
    assert (
        first_record['origin']['producer_configuration']
        == expected['origin']['producer_configuration']
    )

    receiver._freeze_gate_liquid_fraction_cache = None
    supplier.requests.clear()
    key = _freeze_gate_key_for_current_state(receiver)
    receiver._freeze_gate_shared_curve_cache = {key: first_record}

    actual = receiver._freeze_gate_curve_record()
    notice = binding_admission_run_notice(receiver)

    assert actual['curve']['liquidus_T_C'] == 1500.0
    assert actual['origin']['producer_evidence'] == 'unproven'
    assert supplier.requests
    assert notice is not None
    assert notice['notices'][0]['identity'] == {
        'engine_id': 'unproven-gate-producer',
        'model_id': 'unknown',
        'binding_revision': 'unproven-r1',
        'transport': 'unknown',
    }
    assert notice['notices'][0]['governs'] == (
        'cross-process cache replay and capture, plus '
        'in-process gate-curve memo reuse'
    )
    message = notice['notices'][0]['message'].lower()
    assert 'in-process gate-curve memo reuse' in message
    assert 'gate curve is recomputed' in message
    assert 'live computation and its value are unaffected' in message


@pytest.mark.parametrize('memo_scope', ['local', 'shared'])
def test_gate_curve_memo_reuses_without_receipt_and_emits_notice_once(
    memo_scope,
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.engine_binding_admission import binding_admission_run_notice
    from tests.binding_admission_fixtures import (
        register_synthetic_gate_curve_producer,
    )

    missing_receipt = tmp_path / 'missing-binding-admission.json'
    identity = admission_module.BindingIdentity(
        engine_id='magemin',
        model_id='ig',
        binding_revision='magemin-ig-r1',
        transport='subprocess',
    )
    provenance = {
        'binding_provenance_verifiable': True,
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': 'a' * 64},
        },
        'runtime_artifact': 'test-only',
    }
    monkeypatch.setattr(
        admission_module,
        'binding_receipt_path',
        lambda *_args, **_kwargs: missing_receipt,
    )
    monkeypatch.setattr(
        admission_module,
        'binding_identity_for_backend',
        lambda _backend: identity,
    )
    monkeypatch.setattr(
        admission_module,
        'current_backend_provenance',
        lambda _identity, _backend: provenance,
    )
    shared_cache = {}
    sims = [
        _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        for _ in range(2)
    ]
    curve = {
        'source': 'gate_liquid_fraction:fallback:magemin-shadow',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    calls = []
    for index, sim in enumerate(sims):
        register_synthetic_gate_curve_producer(sim)
        sim._freeze_gate_shared_curve_cache = shared_cache
        sim._freeze_gate_curve_from_gate_dispatch = (
            lambda reasons, *, fO2_log, repair_notices=None, redox_state=None, index=index, sim=sim: (
                calls.append(index)
                or _freeze_gate_curve_with_outcome(sim, curve)
            )
        )

    assert not missing_receipt.exists()
    if memo_scope == 'local':
        first = sims[0]._freeze_gate_curve()
        second = sims[0]._freeze_gate_curve()
        participants = sims[:1]
    else:
        first = sims[0]._freeze_gate_curve()
        second = sims[1]._freeze_gate_curve()
        participants = sims

    assert calls == [0]
    assert second == first
    for sim in participants:
        notice = binding_admission_run_notice(sim)
        assert notice is not None
        assert len(notice['notices']) == 1
        assert notice['notices'][0]['reason'] == 'receipt missing'


@pytest.mark.parametrize('receipt_present', [False, True])
@pytest.mark.parametrize('memo_scope', ['local', 'shared'])
def test_uncacheable_gate_curve_never_enters_local_or_shared_memo(
    receipt_present,
    memo_scope,
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    if receipt_present:
        from tests.binding_admission_fixtures import (
            install_synthetic_binding_receipt,
        )

        install_synthetic_binding_receipt(
            tmp_path,
            monkeypatch,
            bind_direct_backend=True,
        )
    else:
        missing_receipt = tmp_path / 'missing-binding-admission.json'
        monkeypatch.setattr(
            admission_module,
            'binding_receipt_path',
            lambda *_args, **_kwargs: missing_receipt,
        )

    shared_cache = {}
    sims = [
        _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        for _ in range(2)
    ]
    curve = {
        'source': 'gate_liquid_fraction:authoritative:synthetic-fake',
        'status': 'unavailable',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    calls = []
    for index, sim in enumerate(sims):
        sim._freeze_gate_shared_curve_cache = shared_cache
        sim._freeze_gate_curve_from_gate_dispatch = (
            lambda reasons, *, fO2_log, repair_notices=None, redox_state=None, index=index, sim=sim: (
                calls.append(index)
                or _freeze_gate_curve_with_outcome(
                    sim,
                    curve,
                    GateCurveProviderOutcome.FAILED,
                )
            )
        )

    if memo_scope == 'local':
        sims[0]._freeze_gate_curve()
        sims[0]._freeze_gate_curve()
    else:
        sims[0]._freeze_gate_curve()
        sims[1]._freeze_gate_curve()

    assert len(calls) == 2
    assert shared_cache == {}
    assert all(sim._freeze_gate_liquid_fraction_cache is None for sim in sims)


def test_shared_freeze_gate_curve_cache_splits_validation_map_dose_states(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    shared_cache = {}
    feo_fractions = (0.14776, 0.14671, 0.14566)
    sims = [
        _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        for _ in feo_fractions
    ]
    calls = []
    curves = []
    for index, (sim, feo_fraction) in enumerate(
        zip(sims, feo_fractions, strict=True)
    ):
        liquidus_T_C = 1300.0 + 50.0 * index
        curve = {
            'source': f'dose-{index}',
            'solidus_T_C': 900.0,
            'liquidus_T_C': liquidus_T_C,
            'path': ((900.0, 0.0), (liquidus_T_C, 1.0)),
        }
        curves.append(curve)
        composition = {
            'FeO': feo_fraction,
            'SiO2': 1.0 - feo_fraction,
        }
        monkeypatch.setattr(
            sim.atom_ledger,
            'project_account_mol',
            lambda account, composition=composition: dict(composition),
        )
        sim._freeze_gate_shared_curve_cache = shared_cache
        sim._freeze_gate_curve_from_gate_dispatch = (
            lambda reasons, *, fO2_log, repair_notices=None, redox_state=None, index=index, sim=sim: (
                calls.append(index)
                or _freeze_gate_curve_with_outcome(sim, curves[index])
            )
        )

    keys = [_freeze_gate_key_for_current_state(sim) for sim in sims]
    produced_curves = [sim._freeze_gate_curve() for sim in sims]
    liquid_fractions = [
        sim._interpolate_freeze_gate_curve(curve, 1150.0)
        for sim, curve in zip(sims, produced_curves, strict=True)
    ]

    assert len(set(keys)) == 3
    assert calls == [0, 1, 2]
    assert len(shared_cache) == 3
    assert len(set(liquid_fractions)) == 3


def test_freeze_gate_redox_key_ignores_degenerate_reference_temperature(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )

    assert sim._freeze_gate_redox_key_fO2_log(
        fO2_log=-9.0,
        reference_T_K=0.2021010676400634,
    ) == pytest.approx(-9.0)
    assert sim._freeze_gate_redox_key_fO2_log(
        fO2_log=-9.0,
        reference_T_K=273.15,
    ) == pytest.approx(-9.0)
    assert sim._freeze_gate_redox_key_fO2_log(
        fO2_log=127898.56895386701,
        reference_T_K=None,
    ) == pytest.approx(30.0)
    assert sim._freeze_gate_liquidus_fO2_log(-127898.56895386701) == pytest.approx(
        -30.0,
    )


def test_freeze_gate_cache_rebuilds_after_integrated_fe2o3_respeciation(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1600.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 10_000.0},
        source='test explicit oxygen for integrated Fe redox respeciation',
        material_origin="feedstock",
    )
    gate_calls = 0
    original_dispatch = sim._dispatch_only

    def fake_dispatch(intent, *args, **kwargs):
        nonlocal gate_calls
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            gate_calls += 1
            return SimpleNamespace(
                status='ok',
                diagnostic={
                    'backend_status': 'ok',
                    'solidus_T_C': 1000.0,
                    'liquidus_T_C': 1300.0,
                },
            )
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)

    first_curve = sim._melt_redox_liquidus_gate_curve()
    baseline_key = sim._freeze_gate_liquid_fraction_cache['key']
    before_fe2o3_mol = sim.atom_ledger.mol_by_account(
        _CLEANED_MELT_ACCOUNT
    ).get('Fe2O3', 0.0)

    respeciation = sim._apply_fe_redox_respeciation()
    after_fe2o3_mol = sim.atom_ledger.mol_by_account(
        _CLEANED_MELT_ACCOUNT
    ).get('Fe2O3', 0.0)
    rebuilt_curve = sim._melt_redox_liquidus_gate_curve()
    ferric_key = sim._freeze_gate_liquid_fraction_cache['key']

    assert first_curve['source'] == 'gate_liquid_fraction'
    assert rebuilt_curve['source'] == 'gate_liquid_fraction'
    assert respeciation['status'] == 'ok'
    assert respeciation['respeciation_status'] == 'ok'
    assert after_fe2o3_mol > before_fe2o3_mol
    assert ferric_key != baseline_key
    composition_key = dict(ferric_key[3])
    assert 'Fe2O3' in composition_key
    assert gate_calls == 2
    assert sim._freeze_gate_cache_rebuild_count == 2
    transition = sim.atom_ledger.transitions[-1]
    assert transition.name == 'fe_redox_respeciation'
    assert all(
        lot.meta['melt_redox_gate_authority']['kind'] == 'real'
        for lot in (*transition.debits, *transition.credits)
    )
    assert all(
        lot.meta['melt_redox_gate_authority']['fallback_status']
        == 'not_engaged'
        for lot in (*transition.debits, *transition.credits)
    )


def test_redox_operation_holds_failed_authority_until_recovery_next_operation(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1500.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 10_000.0},
        source='test redox authority snapshot recovery oxygen',
        material_origin="feedstock",
    )
    curve_calls = 0

    def fail_then_recover_curve():
        nonlocal curve_calls
        curve_calls += 1
        if curve_calls == 1:
            raise ProviderUnavailableError('transient liquidus lookup failure')
        curve = {
            'source': 'test_recovered_real_curve',
            'solidus_T_C': 1000.0,
            'liquidus_T_C': 1700.0,
        }
        curve = _freeze_gate_curve_fixture(sim, curve)
        return engine_binding_admission.write_gate_curve_memo_record(
            sim,
            curve,
            provider_outcome=GateCurveProviderOutcome.PRODUCED,
        )

    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        fail_then_recover_curve,
    )

    fallback_operation = sim._apply_fe_redox_respeciation()
    fallback_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    fallback_authority = dict(
        sim._last_melt_redox_liquidus_gate_diagnostic
    )
    expected_fO2 = -3.0 + (
        kress91_ln_fO2_temperature_delta(
            1500.0 + 273.15,
            1600.0 + 273.15,
        )
        / math.log(10.0)
    )

    assert sim._melt_redox_gate_authority_tick_hour is None
    assert curve_calls == 1
    assert fallback_fO2 == pytest.approx(expected_fO2)
    assert fallback_operation['respeciation_status'] == 'ok'
    assert fallback_operation['transition_name'] == 'fe_redox_respeciation'
    assert fallback_authority['status'] == 'liquidus_unavailable_floor_fallback'

    recovered_operation = sim._apply_fe_redox_respeciation()

    assert curve_calls == 2
    assert recovered_operation['respeciation_status'] == 'skipped_solid'
    assert sim._last_melt_redox_liquidus_gate_diagnostic == {
        'status': 'ok',
        'source': 'test_recovered_real_curve',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1700.0,
    }
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        fallback_fO2
    )


def _unexpected_passive_exchange():
    pytest.fail('outflow hours must defer oxygen exchange until settlement')


def test_full_tick_pins_failed_authority_and_poisoned_retry(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    recovered_curve = {
        'source': 'test_recovered_real_curve',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1700.0,
        'path': ((1000.0, 0.0), (1700.0, 1.0)),
    }

    per_operation_sim = _configure_tick_authority_retry_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    per_operation_calls = 0

    def per_operation_fail_then_recover():
        nonlocal per_operation_calls
        per_operation_calls += 1
        if per_operation_calls == 1:
            raise ProviderUnavailableError('transient tick liquidus failure')
        return gate_curve_memo_record(
            dict(recovered_curve), None, (), 'live'
        )

    monkeypatch.setattr(
        per_operation_sim,
        '_freeze_gate_curve_record',
        per_operation_fail_then_recover,
    )
    per_operation_sim._apply_fe_redox_respeciation()
    mixed_transition = per_operation_sim.atom_ledger.transitions[-1]
    assert per_operation_calls == 1
    assert per_operation_sim._melt_redox_gate_authority_tick_hour is None
    mixed_liquid_fraction = (
        per_operation_sim._freeze_gate_liquid_fraction_factor()
    )

    assert per_operation_calls == 2
    assert mixed_transition.name == 'fe_redox_respeciation'
    # 2026-08-05 MC-1 trace wiring d1b4f5d moves the lunar cleaned-melt basis;
    # the Kress91 authority, stoichiometry, and liquid-fraction gate stay pinned.
    assert per_operation_sim._transition_species_mol(
        mixed_transition,
        side='debits',
        account=_CLEANED_MELT_ACCOUNT,
        species='FeO',
    ) == pytest.approx(692.7019354810523, rel=2.0e-3)
    assert per_operation_sim._transition_species_mol(
        mixed_transition,
        side='credits',
        account=_CLEANED_MELT_ACCOUNT,
        species='Fe2O3',
    ) == pytest.approx(346.35096774052613, rel=2.0e-3)
    assert per_operation_sim._transition_species_mol(
        mixed_transition,
        side='debits',
        account='process.overhead_gas',
        species='O2',
    ) == pytest.approx(173.17548387026307, rel=2.0e-3)
    assert (
        per_operation_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log + 3.0
    ) == pytest.approx(0.733213, rel=2.0e-3)
    assert mixed_liquid_fraction == pytest.approx(6.0 / 7.0)

    tick_sim = _configure_tick_authority_retry_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    tick_curve_calls = 0
    original_dispatch = tick_sim._dispatch_only
    original_resolve = tick_sim._resolved_melt_redox_gate_authority
    resolved_authorities = []

    def tick_fail_then_recover():
        nonlocal tick_curve_calls
        tick_curve_calls += 1
        if tick_curve_calls == 1:
            raise ProviderUnavailableError('transient tick liquidus failure')
        return engine_binding_admission.write_gate_curve_memo_record(
            tick_sim,
            dict(recovered_curve),
        )

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 0.0}},
            )
        return original_dispatch(intent, *args, **kwargs)

    def record_resolved_authority(*args, **kwargs):
        authority = original_resolve(*args, **kwargs)
        resolved_authorities.append(authority)
        return authority

    monkeypatch.setattr(
        tick_sim,
        '_freeze_gate_curve_record',
        tick_fail_then_recover,
    )
    monkeypatch.setattr(tick_sim, '_dispatch_only', fake_dispatch)
    monkeypatch.setattr(
        tick_sim,
        '_resolved_melt_redox_gate_authority',
        record_resolved_authority,
    )
    monkeypatch.setattr(tick_sim, '_get_equilibrium', lambda: _equilibrium())
    monkeypatch.setattr(tick_sim, '_update_temperature', lambda: None)
    monkeypatch.setattr(
        tick_sim, '_apply_oxygen_reservoir_exchange', _unexpected_passive_exchange,
    )

    transition_count_before_attempt = len(tick_sim.atom_ledger.transitions)
    with pytest.raises(
        RuntimeError,
        match='transient tick liquidus failure',
    ) as first_error:
        tick_sim.step()

    assert type(first_error.value) is RuntimeError
    failed_hour_authority = tick_sim._melt_redox_gate_authority_this_tick
    assert tick_curve_calls == 1
    # Opening temperature verdict, native Fe resolution and its liquid
    # verdict, then evaporation's failed fraction read. The abort precedes
    # the single post-batch settlement in an outflow hour.
    assert len(resolved_authorities) == 4
    assert all(
        authority is tick_sim._melt_redox_gate_authority_this_tick
        for authority in resolved_authorities
    )
    # The oxidizing hour no longer commits Fe before evaporation. Retry
    # below Fe saturation so native Fe partitions before the same failure.
    # The partition also reads capacity for its booked oxygen source.
    assert len(tick_sim.atom_ledger.transitions) == transition_count_before_attempt
    assert tick_sim._poisoned_hour is None
    tick_sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -14.0
    tick_sim._sync_oxygen_reservoir_mirror()
    with pytest.raises(RuntimeError, match='transient tick liquidus failure'):
        tick_sim.step()
    assert tick_curve_calls == 1
    assert all(authority is failed_hour_authority for authority in resolved_authorities)
    first_tick_redox = [
        transition
        for transition in tick_sim.atom_ledger.transitions
        if transition.name in {
            'fe_redox_respeciation',
            'native_fe_saturation_split',
        }
    ]
    assert first_tick_redox
    assert all(
        lot.meta['melt_redox_gate_authority']['kind'] == 'fallback'
        for transition in first_tick_redox
        for lot in (*transition.debits, *transition.credits)
    )
    balances_after_abort = tick_sim.atom_ledger.mol_by_account()
    transitions_after_abort = tick_sim.atom_ledger.transitions

    with pytest.raises(PoisonedHourError) as retry_error:
        tick_sim.step()

    assert type(retry_error.value) is PoisonedHourError
    assert tick_curve_calls == 1
    assert tick_sim._melt_redox_gate_authority_this_tick is failed_hour_authority
    assert retry_error.value.state.hour == 0
    assert retry_error.value.state.committed_transition_count == (
        len(transitions_after_abort) - transition_count_before_attempt
    )
    assert tick_sim.atom_ledger.mol_by_account() == balances_after_abort
    assert tick_sim.atom_ledger.transitions == transitions_after_abort


def test_abort_before_any_commit_allows_same_hour_retry_with_pinned_authority(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _configure_tick_authority_retry_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    pinned_curve = {
        'source': 'test_recovered_real_curve',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1700.0,
        'path': ((1000.0, 0.0), (1700.0, 1.0)),
    }
    curve_calls = 0
    uses_surface_outflow = sim._uses_surface_outflow
    original_dispatch = sim._dispatch_only
    original_resolve = sim._resolved_melt_redox_gate_authority
    resolved_authorities = []

    def resolve_curve():
        nonlocal curve_calls
        curve_calls += 1
        return engine_binding_admission.write_gate_curve_memo_record(
            sim,
            pinned_curve,
        )

    def abort_once_before_commit():
        # The outflow decision immediately follows the pin. Restore the
        # real decision for the retry and all downstream readers.
        monkeypatch.setattr(sim, '_uses_surface_outflow', uses_surface_outflow)
        raise RuntimeError('pre-commit retry probe')

    def fake_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return SimpleNamespace(
                status='ok',
                diagnostic={'evaporation_flux_kg_hr': {'Na': 0.0}},
            )
        return original_dispatch(intent, *args, **kwargs)

    def record_resolved_authority(*args, **kwargs):
        authority = original_resolve(*args, **kwargs)
        resolved_authorities.append(authority)
        return authority

    monkeypatch.setattr(sim, '_freeze_gate_curve_record', resolve_curve)
    monkeypatch.setattr(sim, '_dispatch_only', fake_dispatch)
    monkeypatch.setattr(
        sim,
        '_resolved_melt_redox_gate_authority',
        record_resolved_authority,
    )
    monkeypatch.setattr(sim, '_get_equilibrium', lambda: _equilibrium())
    monkeypatch.setattr(sim, '_update_temperature', lambda: None)
    monkeypatch.setattr(
        sim, '_apply_oxygen_reservoir_exchange', _unexpected_passive_exchange,
    )
    monkeypatch.setattr(
        sim,
        '_uses_surface_outflow',
        abort_once_before_commit,
    )

    transition_count_before_attempt = len(sim.atom_ledger.transitions)
    with pytest.raises(RuntimeError, match='pre-commit retry probe') as first_error:
        sim.step()

    assert type(first_error.value) is RuntimeError
    failed_authority = sim._melt_redox_gate_authority_this_tick
    assert failed_authority['curve'] == pinned_curve
    assert failed_authority['disposition'] == 'live'
    assert curve_calls == 1
    assert sim._poisoned_hour is None
    assert len(sim.atom_ledger.transitions) == transition_count_before_attempt

    snapshot = sim.step()

    assert snapshot.hour == 1
    assert curve_calls == 1
    assert resolved_authorities
    assert all(
        authority is failed_authority['curve']
        for authority in resolved_authorities
    )
    assert sim._melt_redox_gate_authority_tick_hour is None
    assert sim._poisoned_hour is None


def test_c5_partial_commit_poison_refuses_same_hour_replay(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _configure_tick_authority_retry_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.c5_enabled = True
    sim.melt.mre_target_species = 'CaO'
    sim.melt.mre_max_voltage_V = 2.5
    sim.campaign_mgr.c5_enabled = True
    sim.start_campaign(CampaignPhase.C5)
    sim.melt.temperature_C = 1600.0
    sim.melt.target_temperature_C = 1600.0
    retry_oxygen_load = sim.atom_ledger.external_loads[-1]
    sim.inventory.stage0_external_inputs_kg['test_hour_authority_retry_oxygen'] = (
        retry_oxygen_load.total_mass_kg(sim.atom_ledger.registry)
    )
    curve_calls = 0

    def fail_to_floor_then_recover():
        nonlocal curve_calls
        curve_calls += 1
        if curve_calls == 1:
            raise ProviderUnavailableError('C5 partial-commit authority probe')
        curve = {
            'source': 'test_recovered_real_curve',
            'solidus_T_C': 1000.0,
            'liquidus_T_C': 1700.0,
            'path': ((1000.0, 0.0), (1700.0, 1.0)),
        }
        return gate_curve_memo_record(curve, None, (), 'live')

    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        fail_to_floor_then_recover,
    )
    monkeypatch.setattr(sim, '_update_temperature', lambda: None)
    monkeypatch.setattr(sim, '_apply_oxygen_reservoir_exchange', lambda: None)
    monkeypatch.setattr(
        sim,
        '_get_equilibrium',
        lambda: (_ for _ in ()).throw(RuntimeError('post-MRE probe abort')),
    )
    sim._establish_melt_redox_gate_authority_for_current_hour()
    sim._apply_fe_redox_respeciation()

    balances_before = sim.atom_ledger.mol_by_account()
    transitions_before = Counter(
        transition.name for transition in sim.atom_ledger.transitions
    )
    with pytest.raises(RuntimeError, match='post-MRE probe abort') as first_error:
        sim.step()

    assert type(first_error.value) is RuntimeError
    balances_after_abort = sim.atom_ledger.mol_by_account()
    transitions_after_abort = sim.atom_ledger.transitions
    new_transitions = (
        Counter(transition.name for transition in transitions_after_abort)
        - transitions_before
    )
    stored_o2_after_abort = sim.atom_ledger.mol_by_account(
        'terminal.oxygen_mre_anode_stored'
    ).get('O2', 0.0)

    assert balances_after_abort != balances_before
    assert new_transitions['mre_electrolysis_reduction'] == 1
    assert new_transitions['fe_redox_respeciation'] == 1
    assert stored_o2_after_abort > 0.0
    assert sim.melt.hour == 0
    assert sim.energy_electrical_plus_evaporation_cumulative_kWh == 0.0
    assert sim._poisoned_hour is not None
    assert sim._poisoned_hour.hour == 0
    assert sim._poisoned_hour.committed_transition_count == sum(
        new_transitions.values()
    )
    assert sim._poisoned_hour.aborting_exception_summary == (
        'RuntimeError: post-MRE probe abort'
    )
    assert abs(sim._make_snapshot().mass_balance_error_pct) < 5.0e-12

    with pytest.raises(PoisonedHourError) as retry_error:
        sim.step()

    assert type(retry_error.value) is PoisonedHourError
    assert retry_error.value.state is sim._poisoned_hour
    assert 'fresh simulator or reload the batch' in str(retry_error.value)
    assert curve_calls == 1
    assert sim.atom_ledger.mol_by_account() == balances_after_abort
    assert sim.atom_ledger.transitions == transitions_after_abort
    assert sim.atom_ledger.mol_by_account(
        'terminal.oxygen_mre_anode_stored'
    ).get('O2', 0.0) == stored_o2_after_abort


def test_mre_zero_transition_refusal_does_not_advance_rung_state(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        'lunar_mare_low_ti',
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.start_campaign(CampaignPhase.C5)
    sim.melt.c5_enabled = True
    sim.melt.mre_target_species = 'SiO2'
    sim.melt.mre_max_voltage_V = 1.5
    sim.melt.temperature_C = 1600.0
    sim._mre_hold_hours = 2
    sim._mre_voltage_step_idx = 0
    sim._mre_rung_ever_effective = True
    sim._mre_effective_current_A = 0.0
    sim.melt.mre_declared_rung_V = 0.75
    sim._mre_uncertified_yield = {'previous': {'kg': 1.0}}
    sim._mre_ellingham_ladder_diagnostic = {'schema': 'previous'}

    def refused_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.ELECTROLYSIS_STEP:
            return IntentResult(
                intent=intent,
                status='refused',
                transition=None,
                diagnostic={'reason_refused': 'test_zero_transition_refusal'},
            )
        return IntentResult(intent=intent, status='ok', transition=None)

    monkeypatch.setattr(sim, '_dispatch_only', refused_dispatch)

    with pytest.raises(RuntimeError, match='test_zero_transition_refusal'):
        sim._step_mre()

    assert sim._mre_hold_hours == 2
    assert sim._mre_voltage_step_idx == 0
    assert sim._mre_rung_ever_effective is True
    assert sim.melt.mre_declared_rung_V == pytest.approx(0.75)
    assert sim._mre_uncertified_yield == {'previous': {'kg': 1.0}}
    assert sim._mre_ellingham_ladder_diagnostic == {'schema': 'previous'}
    assert sim._poisoned_hour is None


def test_shuttle_bakeout_cycle_counter_waits_for_successful_hour(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    setpoints = deepcopy(setpoints_data)
    setpoints['chemistry_kernel']['liquid_fraction_provider'] = 'analytical'
    sim = _build_sim(
        'lunar_mare_low_ti',
        vapor_pressure_data,
        feedstocks_data,
        setpoints,
        additives_kg={'K': 1.0},
    )
    sim.start_campaign(CampaignPhase.C3_K)
    sim.melt.campaign_hour = 3
    sim.shuttle_cycle_K = 0
    monkeypatch.setattr(sim, '_update_temperature', lambda: None)
    monkeypatch.setattr(
        sim,
        '_apply_oxygen_reservoir_exchange',
        lambda: sim.melt.oxygen_reservoir,
    )
    monkeypatch.setattr(sim, '_apply_fe_redox_respeciation', lambda *a, **k: None)
    monkeypatch.setattr(sim, '_apply_native_fe_saturation_split', lambda *a, **k: None)
    monkeypatch.setattr(
        sim,
        '_get_equilibrium',
        lambda: (_ for _ in ()).throw(RuntimeError('post-bakeout abort')),
    )

    with pytest.raises(RuntimeError, match='post-bakeout abort'):
        sim.step()

    assert sim.shuttle_cycle_K == 0
    assert sim._pending_shuttle_bakeout_cycle_increment == ''
    assert sim._make_snapshot().shuttle_cycle == 0
    assert sim._poisoned_hour is None


def test_partial_commit_poison_survives_hostile_exception_formatting(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    class HostileAbort(BaseException):
        def __str__(self):
            raise RuntimeError('hostile exception __str__')

        def __repr__(self):
            raise RuntimeError('hostile exception __repr__')

        def __getattribute__(self, name):
            if name in {'__traceback__', '__context__', '__cause__'}:
                return super().__getattribute__(name)
            raise RuntimeError('hostile exception attribute access')

    sim = _configure_tick_authority_retry_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    hostile_abort = HostileAbort()

    def commit_then_abort():
        sim.atom_ledger.record(
            'hostile_exception_poison_probe',
            debits=(),
            credits=(),
        )
        raise hostile_abort

    monkeypatch.setattr(sim, '_step_one_hour', commit_then_abort)
    transition_count_before = len(sim.atom_ledger.transitions)

    first_error = None
    try:
        sim.step()
    except BaseException as exc:
        first_error = exc

    assert type(first_error) is HostileAbort
    assert first_error is hostile_abort
    assert len(sim.atom_ledger.transitions) == transition_count_before + 1
    assert sim._poisoned_hour is not None
    assert sim._poisoned_hour.hour == sim.melt.hour
    assert sim._poisoned_hour.committed_transition_count == 1
    transitions_after_abort = sim.atom_ledger.transitions

    with pytest.raises(PoisonedHourError):
        sim.step()

    assert sim.atom_ledger.transitions == transitions_after_abort


def test_aborted_respeciation_preserves_fo2_reference_state(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1500.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 10_000.0},
        source='test aborted respeciation oxygen',
        material_origin="feedstock",
    )
    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        lambda: gate_curve_memo_record(
            _freeze_gate_curve_fixture(sim, {
                'source': 'test_real_curve',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
            }),
            None,
            (),
            'live',
        ),
    )
    original_dispatch = sim._dispatch_only

    def abort_respeciation(intent, *args, **kwargs):
        if intent is ChemistryIntent.FE_REDOX_RESPECIATION:
            raise ProviderUnavailableError('test respeciation dispatch abort')
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, '_dispatch_only', abort_respeciation)
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before_reference_T_K = sim.melt.oxygen_reservoir.reference_T_K
    before_transition_count = len(sim.atom_ledger.transitions)

    with pytest.raises(
        ProviderUnavailableError,
        match='test respeciation dispatch abort',
    ):
        sim._apply_fe_redox_respeciation()

    assert len(sim.atom_ledger.transitions) == before_transition_count
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == before_fO2
    assert sim.melt.oxygen_reservoir.reference_T_K == before_reference_T_K


def test_source_terms_and_bubbler_share_failed_tick_authority(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1600.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    curve_calls = 0

    def fail_then_recover_curve():
        nonlocal curve_calls
        curve_calls += 1
        if curve_calls == 1:
            raise ProviderUnavailableError('source/bubbler transient failure')
        curve = {
            'source': 'test_recovered_real_curve',
            'solidus_T_C': 1000.0,
            'liquidus_T_C': 1700.0,
            'path': ((1000.0, 0.0), (1700.0, 1.0)),
        }
        return gate_curve_memo_record(curve, None, (), 'live')

    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        fail_then_recover_curve,
    )
    monkeypatch.setattr(
        sim.campaign_mgr,
        'o2_bubbler_controls',
        lambda _campaign: {
            'o2_bubbler_kg_per_hr': 1.0,
            'o2_bubbler_eta_absorb_default': 0.75,
            'o2_bubbler_target_fO2_log': -2.0,
        },
    )
    authority = sim._establish_melt_redox_gate_authority_for_current_hour()

    source_reservoir = sim._apply_oxygen_reservoir_redox_source_terms(
        {'redox_source:test_tick_pin': 1.0},
    )
    bubbler = sim._apply_o2_bubbler()

    assert curve_calls == 1
    assert source_reservoir.melt_redox_capacity_mol_per_ln_fO2 > 0.0
    assert bubbler['reason'] == 'applied'
    assert sim._last_melt_redox_liquid_fraction_diagnostic['status'] == (
        'liquidus_unavailable_floor_fallback'
    )
    passthrough_transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == 'oxygen_bubbler_passthrough'
    )
    passthrough_transition.validate_conservation(sim.atom_ledger.registry)
    assert all(
        lot.source == 'melt_redox_gate_authority:fallback'
        for lot in (
            *passthrough_transition.debits,
            *passthrough_transition.credits,
        )
    )
    assert all(
        lot.meta['melt_redox_gate_authority']['kind'] == 'fallback'
        for lot in (
            *passthrough_transition.debits,
            *passthrough_transition.credits,
        )
    )

    sim._clear_melt_redox_gate_authority_for_completed_hour(sim.melt.hour)
    recovered = sim._resolved_melt_redox_gate_authority()

    assert curve_calls == 2
    assert recovered['source'] == 'test_recovered_real_curve'


def test_invalid_redox_gate_curve_does_not_poison_valid_retry(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve_calls = 0

    def invalid_then_valid_curve():
        nonlocal curve_calls
        curve_calls += 1
        if curve_calls == 1:
            curve = _freeze_gate_curve_fixture(sim, {
                'source': 'test_invalid_curve',
                'solidus_T_C': 1800.0,
                'liquidus_T_C': 1700.0,
            })
        else:
            curve = _freeze_gate_curve_fixture(sim, {
                'source': 'test_recovered_curve',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1700.0,
            })
        if curve_calls > 1:
            return engine_binding_admission.write_gate_curve_memo_record(
                sim,
                curve,
                evidence=engine_binding_admission.GateCurveEvidence(
                    'a' * 64,
                    False,
                ),
                provider_outcome=GateCurveProviderOutcome.PRODUCED,
            )
        return gate_curve_memo_record(
            curve,
            None,
            (),
            'live',
            provider_outcome=(
                GateCurveProviderOutcome.FAILED
                if curve_calls == 1
                else GateCurveProviderOutcome.PRODUCED
            ),
        )

    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        invalid_then_valid_curve,
    )
    key = _freeze_gate_key_for_current_state(sim)

    assert sim._freeze_gate_liquid_fraction_curve_memo == {}

    with pytest.raises(EvaporationFluxRefusal) as refusal:
        sim._melt_redox_liquidus_gate_curve()

    assert refusal.value.reason == 'liquid_fraction_provider_invalid_curve'
    assert refusal.value.diagnostic['provider'] == (
        sim._liquid_fraction_provider
    )
    assert refusal.value.diagnostic['malformed_fields'] == [
        'solidus_T_C',
        'liquidus_T_C',
    ]
    assert sim._freeze_gate_liquid_fraction_cache is None

    valid = sim._melt_redox_liquidus_gate_curve()

    assert curve_calls == 2
    assert valid == _freeze_gate_curve_fixture(sim, {
        'source': 'test_recovered_curve',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1700.0,
    })
    assert sim._freeze_gate_liquid_fraction_cache['key'] == key
    assert sim._freeze_gate_liquid_fraction_cache['curve'] == valid


def test_gate_curve_memo_ignores_sulfur_input_drift_same_key(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    provider_calls = []
    sulfur_input_ppm = [100.0]
    monkeypatch.setattr(
        sim,
        '_stage0_sulfur_input_ppm',
        lambda: sulfur_input_ppm[0],
    )
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            provider_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )
    key = _freeze_gate_key_for_current_state(sim)

    first = sim._freeze_gate_curve()
    sulfur_input_ppm[0] = 200.0
    assert _freeze_gate_key_for_current_state(sim) == key
    second = sim._freeze_gate_curve()

    # GREEN's local slot checks this physical key and reuses the curve:
    # simulator/evaporation.py:2036-2044.
    assert first == second
    assert len(provider_calls) == 1


def test_gate_curve_memo_producer_configuration_projects_sulfur_state(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sims = [
        _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        for _ in range(2)
    ]
    _, state_changed = sims
    curve = {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    monkeypatch.setattr(
        state_changed,
        '_stage0_sulfur_input_ppm',
        lambda: 200.0,
    )
    state_changed.inventory.salt_phase_kg['SO3'] = 1.0
    state_changed.inventory.sulfide_matte_kg['FeS'] = 1.0

    first = gate_curve_memo_producer_configuration(sims[0], curve)
    second = gate_curve_memo_producer_configuration(state_changed, curve)

    assert first == second

    class _OtherSulfSatGate:
        def is_available(self):
            return False

    state_changed._sulfsat_gate = _OtherSulfSatGate()
    assert gate_curve_memo_producer_configuration(state_changed, curve) != first


def test_gate_curve_memo_admission_registers_uninitialized_fallback_supplier(
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from engines.magemin import MAGEMinShadowProvider
    from simulator.melt_backend.magemin import MAGEMinBackend

    producer = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    receiver = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    producer._register_freeze_gate_liquid_fraction_providers()
    fake_binary = tmp_path / 'MAGEMin'
    fake_binary.write_text('#!/bin/sh\nexit 0\n')
    fake_binary.chmod(0o755)
    initialized_backend = MAGEMinBackend()
    assert initialized_backend.initialize(
        {
            'binary_path': str(fake_binary),
            'python_bridge': 'subprocess',
            'warm_worker': False,
        }
    )
    curve = {
        'source': 'gate_liquid_fraction:fallback:magemin-shadow',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1300.0,
    }
    producer_configuration = gate_curve_memo_producer_configuration(
        producer,
        curve,
    )
    assert producer_configuration['model']['magemin_database'] == (
        initialized_backend._database
    )
    assert receiver._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    ) is None
    origin = {
        'producer_pid': os.getpid(),
        'producer_configuration': producer_configuration,
        'producer_evidence': 'a' * 64,
    }

    admitted = engine_binding_admission.gate_curve_memo_origin_matches(
        receiver,
        curve,
        origin,
        fresh_evidence=False,
    )

    assert admitted is True
    assert isinstance(
        receiver._chem_registry.fallback_for(
            ChemistryIntent.GATE_LIQUID_FRACTION
        ),
        MAGEMinShadowProvider,
    )


@pytest.mark.parametrize(
    ('stored_database', 'expected_match'),
    [(None, True), ('igad', False)],
)
def test_gate_curve_memo_origin_normalizes_historical_magemin_default(
    stored_database,
    expected_match,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.melt_backend.magemin import MAGEMinBackend

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim._register_freeze_gate_liquid_fraction_providers()
    curve = {
        'source': 'gate_liquid_fraction:fallback:magemin-shadow',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1300.0,
    }
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        curve,
        evidence=admission_module.GateCurveEvidence('a' * 64, False),
    )
    origin = deepcopy(record['origin'])
    configuration = origin['producer_configuration']
    assert configuration['model']['magemin_database'] == (
        MAGEMinBackend._DEFAULT_DATABASE
    )
    configuration['model']['magemin_database'] = stored_database

    assert engine_binding_admission.gate_curve_memo_origin_matches(
        sim,
        curve,
        origin,
        fresh_evidence=False,
    ) is expected_match


def test_gate_curve_memo_evidence_is_stable_across_lazy_magemin_init(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from contextlib import contextmanager
    import subprocess

    from engines.magemin import MAGEMinShadowProvider
    from simulator.engine_binding_admission import gate_curve_memo_evidence
    import simulator.melt_backend.magemin as magemin_module
    from simulator.melt_backend.magemin import MAGEMinBackend

    producer = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    receiver = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    producer._register_freeze_gate_liquid_fraction_providers()
    receiver._register_freeze_gate_liquid_fraction_providers()
    producer_provider = producer._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    assert isinstance(producer_provider, MAGEMinShadowProvider)
    producer_backend = MAGEMinBackend()
    from simulator import engine_local_config

    producer_provider._backend = producer_backend
    monkeypatch.setattr(
        engine_local_config,
        'cache_version_for',
        lambda _engine: None,
    )
    if not producer_backend.initialize(
        {'python_bridge': 'subprocess', 'warm_worker': False}
    ):
        pytest.skip('requires an installed MAGEMin executable')
    curve = {
        'source': 'gate_liquid_fraction:fallback:magemin-shadow',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1300.0,
    }

    resolved_version = producer_backend.get_engine_version()
    assert resolved_version != 'unavailable'
    producer_evidence = gate_curve_memo_evidence(
        producer,
        curve,
        include_selected_bindings=False,
    )

    def unavailable_slot(_timeout_s):
        raise magemin_module._EngineSlotUnavailable('blocked slot')

    monkeypatch.setattr(
        magemin_module, '_magemin_subprocess_slot', unavailable_slot
    )
    slot_failure_evidence = gate_curve_memo_evidence(
        producer,
        curve,
        include_selected_bindings=False,
    )

    @contextmanager
    def available_slot(_timeout_s):
        yield

    def timed_out_probe(args, **_kwargs):
        raise subprocess.TimeoutExpired(args, timeout=5)

    monkeypatch.setattr(
        magemin_module, '_magemin_subprocess_slot', available_slot
    )
    monkeypatch.setattr(magemin_module.subprocess, 'run', timed_out_probe)
    probe_timeout_evidence = gate_curve_memo_evidence(
        producer,
        curve,
        include_selected_bindings=False,
    )
    receiver_evidence = gate_curve_memo_evidence(
        receiver,
        curve,
        include_selected_bindings=False,
    )

    for failure_evidence in (slot_failure_evidence, probe_timeout_evidence):
        assert failure_evidence.identity == producer_evidence.identity
        assert failure_evidence.provenance['runtime_version'] == (
            producer_evidence.provenance['runtime_version']
        )
        assert failure_evidence.producer_evidence == (
            producer_evidence.producer_evidence
        )
    assert producer_evidence.identity == receiver_evidence.identity
    assert producer_evidence.provenance['runtime_version'] == (
        receiver_evidence.provenance['runtime_version']
    )
    assert producer_evidence.producer_evidence == (
        receiver_evidence.producer_evidence
    )


def test_cold_pinned_magemin_evidence_matches_normal_probe(
    monkeypatch, tmp_path, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from contextlib import nullcontext
    import subprocess

    from simulator import engine_local_config
    from simulator.engine_binding_admission import gate_curve_memo_evidence
    import simulator.melt_backend.magemin as magemin

    sim = _build_freeze_gate_sim(
        vapor_pressure_data, feedstocks_data, setpoints_data, enabled=True,
    )
    sim._register_freeze_gate_liquid_fraction_providers()
    provider = sim._chem_registry.fallback_for(ChemistryIntent.GATE_LIQUID_FRACTION)
    backend = magemin.MAGEMinBackend()
    binary = tmp_path / 'MAGEMin'
    binary.write_bytes(b'fixture MAGEMin executable')
    backend._binary_path = binary
    provider._backend = backend
    monkeypatch.setattr(
        engine_local_config, 'cache_version_for',
        lambda engine, *, required=False: None,
    )

    def cold_evidence():
        monkeypatch.setattr(magemin, '_MAGEMIN_ENGINE_VERSION_CACHE', {})
        return gate_curve_memo_evidence(
            sim, {'source': 'gate_liquid_fraction:fallback:magemin-shadow'},
            include_selected_bindings=False,
        )

    pin = engine_local_config.load_engine_lock().engines['magemin']
    banner = pin.reference_version_banner
    assert banner
    monkeypatch.setattr(magemin, '_magemin_subprocess_slot', lambda timeout_s: nullcontext())
    monkeypatch.setattr(
        magemin.subprocess, 'run',
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, banner + '\n'),
    )
    normal = cold_evidence()
    assert normal.producer_evidence != 'evidence-unavailable'
    assert normal.provenance['runtime_version']['value'] == banner

    monkeypatch.setattr(
        engine_local_config, 'sha256_file', lambda path: f'sha256:{pin.reference_sha256}',
    )

    def timed_out(args, **kwargs):
        raise subprocess.TimeoutExpired(args, timeout=5)

    def no_slot(timeout_s):
        raise magemin._EngineSlotUnavailable('blocked slot')

    monkeypatch.setattr(magemin.subprocess, 'run', timed_out)
    timeout = cold_evidence()
    monkeypatch.setattr(magemin, '_magemin_subprocess_slot', no_slot)
    for evidence in (timeout, cold_evidence()):
        assert evidence.identity == normal.identity
        assert evidence.provenance['runtime_version'] == normal.provenance['runtime_version']
        assert evidence.producer_evidence == normal.producer_evidence


def test_cold_magemin_version_failures_do_not_store_or_reuse_gate_memos(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from contextlib import contextmanager
    import subprocess

    from engines.magemin import MAGEMinShadowProvider
    from simulator import engine_binding_admission as admission
    from simulator import engine_local_config
    import simulator.melt_backend.magemin as magemin_module
    from simulator.melt_backend.magemin import MAGEMinBackend

    monkeypatch.setattr(magemin_module, '_MAGEMIN_ENGINE_VERSION_CACHE', {})
    monkeypatch.setattr(
        engine_local_config,
        'cache_version_for',
        lambda _engine, *, required=False: None,
    )
    monkeypatch.setattr(
        engine_local_config, 'warn_legacy_once', lambda *_args: None
    )
    monkeypatch.setattr(
        admission, 'authorize_binding', lambda *_args, **_kwargs: {}
    )
    monkeypatch.setattr(
        admission, 'selected_binding_identities', lambda *_args, **_kwargs: ()
    )

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim._register_freeze_gate_liquid_fraction_providers()
    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    assert isinstance(provider, MAGEMinShadowProvider)
    backend = MAGEMinBackend()
    binary = tmp_path / 'MAGEMin'
    binary.write_bytes(b'fixture MAGEMin binary identity')
    backend._binary_path = binary
    backend.is_available = lambda: True
    provider._backend = backend
    provider._backend_initialised = True
    shared_cache = {}
    sim._freeze_gate_shared_curve_cache = shared_cache

    curve = {
        'source': 'gate_liquid_fraction:fallback:magemin-shadow',
        'status': 'ok',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1300.0,
    }
    dispatch_calls = []

    def dispatch_curve(_reasons, **_kwargs):
        dispatch_calls.append(True)
        return _freeze_gate_curve_with_outcome(sim, curve)

    monkeypatch.setattr(sim, '_freeze_gate_curve_from_gate_dispatch', dispatch_curve)

    def unavailable_slot(_timeout_s):
        raise magemin_module._EngineSlotUnavailable('blocked slot')

    monkeypatch.setattr(magemin_module, '_magemin_subprocess_slot', unavailable_slot)
    monkeypatch.setattr(
        magemin_module.subprocess,
        'run',
        lambda *_args, **_kwargs: pytest.fail('slot failure must skip probe'),
    )
    with pytest.raises(magemin_module.EngineWorkerUnavailable, match='blocked slot'):
        sim._freeze_gate_curve_record()
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert shared_cache == {}

    @contextmanager
    def acquired_slot(_timeout_s):
        yield

    def timed_out_probe(args, **_kwargs):
        raise subprocess.TimeoutExpired(args, timeout=5)

    monkeypatch.setattr(magemin_module, '_magemin_subprocess_slot', acquired_slot)
    monkeypatch.setattr(magemin_module.subprocess, 'run', timed_out_probe)
    second = sim._freeze_gate_curve_record()
    second_evidence = admission.gate_curve_memo_evidence(
        sim,
        curve,
        include_selected_bindings=True,
    )

    assert second['disposition'] == 'live'
    assert second_evidence.eligible is False
    assert second_evidence.producer_evidence == 'evidence-unavailable'
    assert second_evidence.provenance['runtime_version'] == {
        'tag': 'unknown',
        'value': None,
        'reason': 'version getter failed: ValueError',
    }
    assert admission.gate_curve_memo_eligibility(sim, curve)
    assert any(
        notice['reason'] == 'MAGEMin runtime version unknown'
        for notice in sim._engine_binding_admission_notices
    )
    assert len(dispatch_calls) == 2
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert shared_cache == {}

    def successful_probe(args, **_kwargs):
        return subprocess.CompletedProcess(
            args,
            0,
            stdout='MAGEMin 1.9.6\n',
            stderr='',
        )

    monkeypatch.setattr(magemin_module.subprocess, 'run', successful_probe)
    third = sim._freeze_gate_curve_record()
    normal_evidence = admission.gate_curve_memo_evidence(
        sim,
        curve,
        include_selected_bindings=True,
    )
    assert admission.gate_curve_memo_eligibility(sim, curve)
    fourth = sim._freeze_gate_curve_record()

    assert normal_evidence.eligible is True
    assert normal_evidence.provenance['runtime_version'] == {
        'tag': 'value',
        'value': 'MAGEMin 1.9.6',
        'reason': None,
    }
    assert third['disposition'] == 'live'
    assert third['origin']['producer_evidence'] == (
        normal_evidence.producer_evidence
    )
    assert fourth['disposition'] == 'memo-hit'
    assert len(dispatch_calls) == 3
    assert isinstance(sim._freeze_gate_liquid_fraction_cache, dict)
    assert len(shared_cache) == 1


def _installed_magemin_runtime_binaries():
    import hashlib
    from pathlib import Path
    import subprocess

    from simulator.engine_local_config import configured_magemin_binary_path
    from simulator.melt_backend.magemin import MAGEMinBackend

    worktree_root = Path(__file__).resolve().parents[2]
    candidates = [
        configured_magemin_binary_path(),
        MAGEMinBackend._locate_binary(None),
    ]
    try:
        common_dir = subprocess.run(
            ['git', 'rev-parse', '--git-common-dir'],
            cwd=worktree_root,
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    else:
        if common_dir:
            common_dir_path = Path(common_dir)
            if not common_dir_path.is_absolute():
                common_dir_path = worktree_root / common_dir_path
            main_repo_root = common_dir_path.resolve().parent
            candidates.extend((
                main_repo_root / 'engines' / 'magemin' / 'bin' / 'MAGEMin',
                main_repo_root / 'engines' / 'magemin' / 'MAGEMin',
            ))
    runtime_binaries = []
    seen_digests = set()
    for candidate in candidates:
        if candidate is None:
            continue
        binary = Path(candidate).expanduser().resolve()
        if not binary.is_file() or not os.access(binary, os.X_OK):
            continue
        with binary.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest not in seen_digests:
            runtime_binaries.append(binary)
            seen_digests.add(digest)
    return runtime_binaries


def _write_delegating_magemin_launcher(tmp_path):
    from pathlib import Path
    import sys

    target_file = tmp_path / 'delegated-magemin'
    launcher = tmp_path / 'MAGEMin-launcher'
    launcher.write_text(
        f'#!{sys.executable}\n'
        'from pathlib import Path\n'
        'import hashlib\n'
        'import subprocess\n'
        'import sys\n'
        'metadata = Path(__file__).with_name("delegated-magemin").read_text().splitlines()\n'
        'target = Path(metadata[0])\n'
        'result = subprocess.run([str(target), *sys.argv[1:]], capture_output=True, text=True)\n'
        'if sys.argv[1:2] == ["--version"] and result.returncode == 0:\n'
        '    output = result.stdout or result.stderr\n'
        '    lines = output.strip().splitlines()\n'
        '    if lines:\n'
        '        with target.open("rb") as stream:\n'
        '            runtime_digest = hashlib.file_digest(stream, "sha256").hexdigest()\n'
        '        label = metadata[1] if len(metadata) > 1 else f"runtime sha256={runtime_digest}"\n'
        '        print(f"{lines[0]} ({label})")\n'
        '    else:\n'
        '        sys.stdout.write(result.stdout)\n'
        '        sys.stderr.write(result.stderr)\n'
        'else:\n'
        '    sys.stdout.write(result.stdout)\n'
        '    sys.stderr.write(result.stderr)\n'
        'sys.exit(result.returncode)\n'
    )
    launcher.chmod(0o755)
    return target_file, launcher


def _advance_delegating_magemin_launcher_mtime(launcher):
    launcher_stat = launcher.stat()
    # One second is 1,000,000,000 ns; this guarantees a distinct mtime.
    os.utime(
        launcher,
        ns=(
            launcher_stat.st_atime_ns,
            launcher_stat.st_mtime_ns + 1_000_000_000,
        ),
    )


def test_gate_curve_memo_origin_rejects_changed_magemin_runtime_version(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator import engine_local_config
    from simulator.melt_backend.magemin import MAGEMinBackend

    runtime_binaries = _installed_magemin_runtime_binaries()
    if len(runtime_binaries) < 2:
        pytest.skip('requires two installed MAGEMin runtime builds')

    monkeypatch.setattr(
        engine_local_config,
        'cache_version_for',
        lambda _engine: None,
    )
    target_file, launcher = _write_delegating_magemin_launcher(tmp_path)

    curve = {
        'source': 'gate_liquid_fraction:fallback:magemin-shadow',
        'status': 'ok',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1300.0,
    }

    def build_sim(binary):
        sim = _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        sim._register_freeze_gate_liquid_fraction_providers()
        backend = MAGEMinBackend()
        backend._binary_path = launcher
        provider = sim._chem_registry.fallback_for(
            ChemistryIntent.GATE_LIQUID_FRACTION
        )
        provider._backend = backend
        target_file.write_text(f'{binary}\n')
        _advance_delegating_magemin_launcher_mtime(launcher)
        return sim, backend

    producer, producer_backend = build_sim(runtime_binaries[0])
    producer_version = producer_backend.get_engine_version()
    producer_evidence = engine_binding_admission.gate_curve_memo_evidence(
        producer,
        curve,
        include_selected_bindings=False,
    )
    record = engine_binding_admission.write_gate_curve_memo_record(
        producer,
        curve,
        evidence=producer_evidence,
    )

    receiver, receiver_backend = build_sim(runtime_binaries[1])
    receiver_version = receiver_backend.get_engine_version()
    receiver_evidence = engine_binding_admission.gate_curve_memo_evidence(
        receiver,
        curve,
        include_selected_bindings=False,
    )

    assert producer_version != receiver_version
    assert producer_evidence.provenance['runtime_artifacts'][
        'magemin_selected_binary'
    ]['sha256'] == receiver_evidence.provenance['runtime_artifacts'][
        'magemin_selected_binary'
    ]['sha256']
    assert not engine_binding_admission.gate_curve_memo_origin_matches(
        receiver,
        curve,
        record['origin'],
        fresh_evidence=True,
        evidence=receiver_evidence,
    )


def test_gate_curve_memo_origin_rejects_changed_magemin_runtime_version_on_one_install(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator import engine_local_config
    from simulator.melt_backend.magemin import MAGEMinBackend

    runtime_binaries = _installed_magemin_runtime_binaries()
    if not runtime_binaries:
        pytest.skip('requires one installed MAGEMin runtime')

    monkeypatch.setattr(
        engine_local_config,
        'cache_version_for',
        lambda _engine: None,
    )
    target_file, launcher = _write_delegating_magemin_launcher(tmp_path)
    curve = {
        'source': 'gate_liquid_fraction:fallback:magemin-shadow',
        'status': 'ok',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1300.0,
    }

    def build_sim(*, change_reported_version):
        sim = _build_freeze_gate_sim(
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            enabled=True,
        )
        sim._register_freeze_gate_liquid_fraction_providers()
        backend = MAGEMinBackend()
        backend._binary_path = launcher
        provider = sim._chem_registry.fallback_for(
            ChemistryIntent.GATE_LIQUID_FRACTION
        )
        provider._backend = backend
        reported_version = (
            '\nreported-runtime-version=changed-by-test\n'
            if change_reported_version
            else '\n'
        )
        target_file.write_text(f'{runtime_binaries[0]}{reported_version}')
        _advance_delegating_magemin_launcher_mtime(launcher)
        return sim, backend

    producer, producer_backend = build_sim(change_reported_version=False)
    producer_version = producer_backend.get_engine_version()
    producer_evidence = engine_binding_admission.gate_curve_memo_evidence(
        producer,
        curve,
        include_selected_bindings=False,
    )
    record = engine_binding_admission.write_gate_curve_memo_record(
        producer,
        curve,
        evidence=producer_evidence,
    )

    receiver, receiver_backend = build_sim(change_reported_version=True)
    receiver_version = receiver_backend.get_engine_version()
    receiver_evidence = engine_binding_admission.gate_curve_memo_evidence(
        receiver,
        curve,
        include_selected_bindings=False,
    )

    assert producer_version != receiver_version
    assert producer_evidence.provenance['runtime_artifacts'][
        'magemin_selected_binary'
    ]['sha256'] == receiver_evidence.provenance['runtime_artifacts'][
        'magemin_selected_binary'
    ]['sha256']
    assert producer_evidence.producer_evidence != (
        receiver_evidence.producer_evidence
    )
    assert not engine_binding_admission.gate_curve_memo_origin_matches(
        receiver,
        curve,
        record['origin'],
        fresh_evidence=True,
        evidence=receiver_evidence,
    )


def test_core_gate_curve_memo_reuses_local_slot_refused_curve(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    provider_calls = []
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            provider_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    sim._melt_redox_liquidus_gate_curve()
    sim._freeze_gate_liquid_fraction_cache['key'] = ('wrong-key',)
    sim._melt_redox_liquidus_gate_curve()
    sim._melt_redox_liquidus_gate_curve()

    # GREEN checks the keyed memo after a local-slot miss and stores each live
    # normalized curve: simulator/core.py:4709-4713, 4811-4812.
    assert len(provider_calls) == 1


@pytest.mark.parametrize('veto', ['uncacheable-status', 'sticky-disposition'])
def test_core_gate_curve_memo_does_not_keep_r15_vetoed_live_curve(
    veto,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.reduced_real_determinism import (
        mark_uncacheable_replay_disposition,
    )

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'unavailable' if veto == 'uncacheable-status' else 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    sticky_reason = (
        'test sticky disposition'
        if veto == 'sticky-disposition'
        else None
    )
    provider_calls = []

    def produce_gate_curve(
        reasons,
        *,
        fO2_log,
        repair_notices=None,
        redox_state=None,
    ):
        provider_calls.append(fO2_log)
        if sticky_reason is not None:
            mark_uncacheable_replay_disposition(sim, sticky_reason)
        return dict(curve)

    sim._freeze_gate_curve_from_gate_dispatch = produce_gate_curve
    store = PT0DeterminismStore(
        'capture',
        db_path=tmp_path / f'r15-{veto}.db',
    )
    sim.configure_pt0_determinism_store(store)
    shared_cache = {}
    sim._freeze_gate_shared_curve_cache = shared_cache
    key = _freeze_gate_key_for_current_state(sim)

    first = sim._melt_redox_liquidus_gate_curve()

    assert first == curve
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert shared_cache == {}
    assert key not in sim._freeze_gate_liquid_fraction_curve_memo
    assert store.capture_sequence == []

    second = sim._melt_redox_liquidus_gate_curve()

    assert second == first
    assert len(provider_calls) == 2
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert shared_cache == {}
    assert key not in sim._freeze_gate_liquid_fraction_curve_memo
    assert store.capture_sequence == []


def test_missing_gate_provider_outcome_is_not_reusable():
    from simulator.reduced_real_determinism import (
        gate_curve_memo_record_is_reusable,
        gate_curve_provider_outcome_is_reusable,
    )

    assert not gate_curve_provider_outcome_is_reusable(None)
    assert not gate_curve_memo_record_is_reusable({})


@pytest.mark.parametrize(
    ('status', 'diagnostic', 'expected'),
    [
        ('out_of_domain', {}, GateCurveProviderOutcome.STABLE_REFUSAL),
        ('unsupported', {}, GateCurveProviderOutcome.STABLE_REFUSAL),
        (
            'out_of_domain',
            {'backend_status_reason': 'forbidden_species'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'silicate_window'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'major_sum'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'magemin_mode_vector_mass_deficit'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'temperature_range'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'liquid_state'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'sum_pressure_sanity'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'input_composition_projected'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'clamped_operating_point'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'invalid_input'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'unrecognized'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'timeout'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'subprocess_died'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'out_of_domain',
            {'backend_status_reason': 'no_convergence'},
            GateCurveProviderOutcome.NUMERICAL_FAILURE,
        ),
        (
            'unsupported',
            {'backend_status_reason': 'unrecognized'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'ok',
            {'backend_status_reason': 'timeout'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'ok',
            {'backend_failure_reason_code': 'timeout'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'ok',
            {'reason_refused': 'engine_crash'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'ok',
            {'reason': 'backend_unavailable'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'ok',
            {'backend_status_reason': 'composition_projected'},
            GateCurveProviderOutcome.PRODUCED,
        ),
        (
            'ok',
            {'backend_status_reason': 'informational_unknown'},
            GateCurveProviderOutcome.PRODUCED,
        ),
        (
            'ok',
            {
                'backend_status_reason': 'unrecognized',
                'reason': 'timeout',
            },
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'refused',
            {'reason': 'invalid_input'},
            GateCurveProviderOutcome.FAILED,
        ),
        (
            'refused',
            {},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'refused',
            {'reason': 'forbidden_species'},
            GateCurveProviderOutcome.STABLE_REFUSAL,
        ),
        (
            'refused',
            {'reason': 'worker_pool_error'},
            GateCurveProviderOutcome.FAILED,
        ),
        ('unavailable', {}, GateCurveProviderOutcome.FAILED),
        ('error', {}, GateCurveProviderOutcome.FAILED),
    ],
)
def test_gate_curve_provider_outcome_follows_status_determinism(
    status,
    diagnostic,
    expected,
):
    from simulator.reduced_real_determinism import (
        gate_curve_provider_outcome_for_status,
        gate_curve_provider_outcome_is_reusable,
    )

    outcome = gate_curve_provider_outcome_for_status(status, diagnostic)

    assert outcome is expected
    assert gate_curve_provider_outcome_is_reusable(outcome) is (
        expected not in {
            GateCurveProviderOutcome.FAILED,
            GateCurveProviderOutcome.NUMERICAL_FAILURE,
        }
    )


def test_core_gate_curve_memo_hit_skips_install_provenance(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    provider_calls = []
    provenance_calls = []
    original_install_provenance = admission_module.install_provenance
    binary = tmp_path / 'magemin-fixture'
    binary.write_text('selected producer fixture\n')
    sim.backend = SimpleNamespace(
        name='MAGEMinBackend',
        _binary_path=binary,
        get_engine_version=lambda: 'fixture-runtime',
    )

    def count_install_provenance(*args, **kwargs):
        provenance_calls.append(None)
        return original_install_provenance(*args, **kwargs)

    monkeypatch.setattr(
        admission_module,
        'install_provenance',
        count_install_provenance,
    )
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            provider_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    first = sim._melt_redox_liquidus_gate_curve()
    assert provenance_calls
    assert len(provider_calls) == 1
    provenance_calls.clear()
    sim._freeze_gate_liquid_fraction_cache = None
    second = sim._melt_redox_liquidus_gate_curve()

    # GREEN returns a keyed hit before provider work or install_provenance:
    # simulator/core.py:4709-4713.
    assert second == first
    assert provenance_calls == []
    assert len(provider_calls) == 1


def test_core_gate_curve_local_slot_reads_match_green_provenance_count(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    binary = tmp_path / 'magemin-fixture'
    binary.write_text('selected producer fixture\n')
    sim.backend = SimpleNamespace(
        name='MAGEMinBackend',
        _binary_path=binary,
        get_engine_version=lambda: 'fixture-runtime',
    )
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    original_install_provenance = admission_module.install_provenance
    provenance_calls = []

    def count_install_provenance(*args, **kwargs):
        provenance_calls.append(None)
        return original_install_provenance(*args, **kwargs)

    monkeypatch.setattr(
        admission_module,
        'install_provenance',
        count_install_provenance,
    )
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        curve,
    )
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    record['law_disclosures'] = []
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }
    provenance_calls.clear()
    sim._freeze_gate_curve_record = lambda: pytest.fail(
        'a local-slot hit must not enter the producer'
    )

    for _ in range(5):
        assert sim._melt_redox_liquidus_gate_curve() == curve

    assert provenance_calls == []


def test_gate_memo_origin_reuses_live_binding_provenance_per_read(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    binary = tmp_path / 'magemin-fixture'
    binary.write_text('selected producer fixture\n')
    sim.backend = SimpleNamespace(
        name='MAGEMinBackend',
        _binary_path=binary,
        get_engine_version=lambda: 'fixture-runtime',
    )
    curve = {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    monkeypatch.setattr(
        admission_module,
        'selected_binding_identities',
        lambda *_args, **_kwargs: (),
    )
    original_install_provenance = admission_module.install_provenance
    provenance_calls = []

    def count_install_provenance(*args, **kwargs):
        provenance_calls.append(None)
        return original_install_provenance(*args, **kwargs)

    monkeypatch.setattr(
        admission_module,
        'install_provenance',
        count_install_provenance,
    )
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        curve,
    )
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    record['law_disclosures'] = []
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }
    provenance_calls.clear()
    sim._freeze_gate_curve_from_gate_dispatch = lambda *_args, **_kwargs: pytest.fail(
        'a local memo hit must not run the producer'
    )

    hit = sim._freeze_gate_curve_record()

    assert hit['curve'] == curve
    assert hit['disposition'] == 'memo-hit'
    assert len(provenance_calls) == 1


def test_gate_memo_origin_keeps_producer_dependency_vector(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }

    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)

    assert record['origin']['producer_configuration'] == (
        gate_curve_memo_producer_configuration(sim, curve)
    )
    assert set(record['origin']['producer_configuration']) == {
        'namespace_id',
        'vapor_pressure_provider_selection',
        'sulfur_side',
        'model',
    }
    assert set(
        record['origin']['producer_configuration']['sulfur_side']
    ) == {'sulfsat_available', 'sulfsat_provider_selection'}
    assert set(record['origin']['producer_configuration']['model']) == {
        'model',
        'mode',
        'magemin_database',
    }
    assert record['origin']['producer_evidence'] == 'no-external-install'


def test_gate_memo_origin_writer_records_three_members(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }

    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)

    assert set(record) == {'curve', 'origin', 'repair_notices', 'disposition'}
    assert record['curve'] == curve
    assert set(record['origin']) == {
        'producer_pid',
        'producer_configuration',
        'producer_evidence',
    }
    assert record['origin']['producer_pid'] == os.getpid()
    assert record['origin']['producer_evidence'] == 'no-external-install'


def test_gate_memo_origin_stays_outside_curve_and_serialized_bytes(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    key_before = _freeze_gate_key_for_current_state(sim)

    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    record['origin']['producer_pid'] += 1
    sim._freeze_gate_liquid_fraction_cache = {
        'key': key_before,
        **record,
    }
    payload = canonical_json_bytes({'curve': record['curve']})

    assert set(record['curve']) == set(curve)
    assert b'producer_pid' not in payload
    assert b'producer_configuration' not in payload
    assert b'producer_evidence' not in payload
    assert _freeze_gate_key_for_current_state(sim) == key_before


def test_gate_memo_origin_missing_is_a_miss(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    expected_curve = _freeze_gate_curve_fixture(sim, curve)
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        curve,
        provider_outcome=GateCurveProviderOutcome.PRODUCED,
    )
    assert not engine_binding_admission.gate_curve_memo_reuse_eligible(
        sim,
        record['curve'],
        None,
        fresh_evidence=False,
    )
    record['origin'] = None
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }
    producer_calls = []
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            producer_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    result = sim._freeze_gate_curve_record()

    assert result['curve'] == expected_curve
    assert result['disposition'] == 'live'
    assert len(producer_calls) == 1


def test_gate_memo_origin_rejects_install_fingerprint_change(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    first_digest = 'a' * 64
    provenance = [{
        'binding_provenance_verifiable': True,
        'runtime_version': {
            'tag': 'value',
            'value': 'MAGEMin fixture runtime',
            'reason': None,
        },
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': first_digest},
        },
    }]
    identity = _configure_magemin_origin_evidence(
        sim,
        monkeypatch,
        lambda: dict(provenance[0]),
    )
    curve = {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    expected_curve = _freeze_gate_curve_fixture(sim, curve)
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }
    provenance[0] = {
        'binding_provenance_verifiable': True,
        'runtime_version': {
            'tag': 'value',
            'value': 'MAGEMin fixture runtime',
            'reason': None,
        },
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': 'b' * 64},
        },
    }
    producer_calls = []
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            producer_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    result = sim._freeze_gate_curve_record()

    assert result['curve'] == expected_curve
    assert result['origin']['producer_evidence'] == (
        admission_module.admission_fingerprint(identity, provenance[0])
    )
    assert len(producer_calls) == 1


def test_gate_memo_origin_requires_current_pid_fork(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    read_fd, write_fd = os.pipe()
    child_pid = os.fork()
    if child_pid == 0:
        os.close(read_fd)
        try:
            matched = engine_binding_admission.gate_curve_memo_origin_matches(
                sim,
                curve,
                record['origin'],
                fresh_evidence=False,
            )
            os.write(write_fd, b'hit' if matched else b'miss')
            os._exit(0)
        except BaseException:
            os.write(write_fd, b'error')
            os._exit(1)
    os.close(write_fd)
    result = os.read(read_fd, 16)
    os.close(read_fd)
    _, wait_status = os.waitpid(child_pid, 0)

    assert os.WIFEXITED(wait_status)
    assert os.WEXITSTATUS(wait_status) == 0
    assert result == b'miss'


def test_gate_memo_origin_unproven_is_miss_and_noticed(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    monkeypatch.setattr(
        admission_module,
        'selected_binding_identities',
        lambda *_args, **_kwargs: (),
    )
    sim.backend = SimpleNamespace(name='unregistered-gate-backend')
    curve = {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    expected_curve = _freeze_gate_curve_fixture(sim, curve)
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    assert record['origin']['producer_evidence'] == 'unproven'
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    result = sim._freeze_gate_curve_record()
    notice = admission_module.binding_admission_run_notice(sim)

    assert result['curve'] == expected_curve
    assert notice is not None
    reason = (
        'unproven gate producer; register its adapter; in-process reuse '
        "of this producer's gate curves is off"
    )
    identity = admission_module.BindingIdentity(
        'unproven-gate-producer',
        'unknown',
        'unproven-r1',
        'unknown',
    )
    assert notice == {
        'notices': [
            {
                'type': 'typed_notice',
                'kind': 'engine_binding_not_admitted',
                'identity': identity.as_dict(),
                'reason': reason,
                'governs': (
                    'cross-process cache replay and capture, plus '
                    'in-process gate-curve memo reuse'
                ),
                'message': (
                    'Engine binding not admitted on this host '
                    f'({reason}); this disables cross-process cache replay '
                    'and capture, plus in-process gate-curve memo reuse. '
                    'The gate curve is recomputed; live computation and its '
                    'value are unaffected. To admit, run '
                    'scripts/assess_engine_bindings.py'
                ),
            }
        ]
    }


def test_gate_memo_unproven_primary_with_admitted_binding_is_recomputed(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.engine_binding_admission import (
        BindingIdentity,
        gate_curve_memo_evidence,
        gate_curve_memo_origin_matches,
        gate_curve_memo_reuse_eligible,
    )
    from simulator.reduced_real_determinism import GateCurveProviderOutcome

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    identity = BindingIdentity(
        'magemin', 'ig', 'magemin-ig-r1', 'subprocess'
    )
    provenance = {
        'binding_provenance_verifiable': True,
        'runtime_version': {
            'tag': 'value',
            'value': 'MAGEMin fixture runtime',
            'reason': None,
        },
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': 'a' * 64},
        },
    }
    monkeypatch.setattr(
        admission_module,
        'selected_binding_identities',
        lambda *_args, **_kwargs: (identity,),
    )
    monkeypatch.setattr(
        admission_module,
        'selected_binding_provenance',
        lambda *_args, **_kwargs: dict(provenance),
    )
    _write_gate_receipt_for_test(
        monkeypatch,
        tmp_path,
        identity,
        provenance,
    )
    sim.backend = SimpleNamespace(name='unregistered-gate-backend')
    curve = {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    evidence = gate_curve_memo_evidence(
        sim,
        curve,
        include_selected_bindings=True,
    )
    assert evidence.producer_evidence == 'unproven'
    assert evidence.eligible
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        curve,
        evidence=evidence,
        provider_outcome=GateCurveProviderOutcome.PRODUCED,
    )
    assert not gate_curve_memo_origin_matches(
        sim,
        curve,
        record['origin'],
        fresh_evidence=False,
    )
    assert not gate_curve_memo_reuse_eligible(
        sim,
        curve,
        record['origin'],
        fresh_evidence=False,
        evidence=evidence,
    )
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
        'law_disclosures': [],
    }
    producer_calls = []

    def recompute(*_args, **_kwargs):
        producer_calls.append(None)
        return _freeze_gate_curve_with_outcome(sim, curve)

    sim._freeze_gate_curve_from_gate_dispatch = recompute
    result = sim._freeze_gate_curve_record()

    assert result['curve'] == _freeze_gate_curve_fixture(sim, curve)
    assert result['disposition'] == 'live'
    assert len(producer_calls) == 1


@pytest.mark.parametrize(
    'evidence_case',
    ['provenance-raises', 'null-digest', 'null-digest-missing-receipt'],
)
def test_gate_memo_evidence_unavailable_is_a_miss(
    evidence_case,
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provenance_calls = []
    provenance = {
        'binding_provenance_verifiable': True,
        'runtime_version': {
            'tag': 'value',
            'value': 'MAGEMin fixture runtime',
            'reason': None,
        },
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': None},
        },
    }

    def provenance_for_read():
        provenance_calls.append(None)
        if evidence_case == 'provenance-raises':
            raise OSError('install provenance fixture failed')
        return dict(provenance)

    identity = _configure_magemin_origin_evidence(
        sim,
        monkeypatch,
        provenance_for_read,
    )
    if evidence_case == 'null-digest':
        _write_gate_receipt_for_test(
            monkeypatch,
            tmp_path,
            identity,
            provenance,
        )
        monkeypatch.setattr(
            sim.backend,
            '_engine_binding_admission_fingerprint',
            admission_module.admission_fingerprint(identity, provenance),
            raising=False,
        )
    elif evidence_case == 'null-digest-missing-receipt':
        monkeypatch.setattr(
            admission_module,
            'binding_receipt_path',
            lambda *_args, **_kwargs: tmp_path / 'missing-binding-receipt.json',
        )
    curve = {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    expected_curve = _freeze_gate_curve_fixture(sim, curve)
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    assert record['origin']['producer_evidence'] == 'evidence-unavailable'
    assert len(provenance_calls) == 1
    assert not engine_binding_admission.gate_curve_memo_origin_matches(
        sim,
        curve,
        record['origin'],
        fresh_evidence=False,
    )
    assert len(provenance_calls) == 1
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }
    producer_calls = []
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            producer_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    result = sim._freeze_gate_curve_record()

    assert result['curve'] == expected_curve
    assert len(producer_calls) == 1
    assert len(provenance_calls) == 2
    notice = admission_module.binding_admission_run_notice(sim)
    if evidence_case != 'null-digest':
        assert notice is not None
        assert [item['reason'] for item in notice['notices']] == [
            (
                'install provenance unverifiable'
                if evidence_case == 'provenance-raises'
                else 'receipt missing'
            )
        ]
        assert notice['notices'][0]['governs'] == (
            'cross-process cache replay and capture, plus '
            'in-process gate-curve memo reuse'
        )
        message = notice['notices'][0]['message'].lower()
        assert 'in-process gate-curve memo reuse' in message
        assert 'gate curve is recomputed' in message
        assert 'live computation and its value are unaffected' in message
        if evidence_case == 'null-digest-missing-receipt':
            assert producer_calls
    else:
        assert notice is None


@pytest.mark.parametrize(
    'producer_evidence',
    [
        'no-external-install',
        'unproven',
        'evidence-unavailable',
        'a' * 64,
    ],
)
@pytest.mark.parametrize('selected_binding', [False, True])
def test_gate_memo_notice_scope_matches_reuse_predicate(
    producer_evidence,
    selected_binding,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.reduced_real_determinism import _gate_curve_provider_role

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = {
        'source': 'gate_liquid_fraction:scope-test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    evidence = admission_module.GateCurveEvidence(producer_evidence, True)
    provider_role = _gate_curve_provider_role(curve)
    origin = engine_binding_admission.write_gate_curve_memo_origin(
        sim,
        curve,
        evidence,
    )
    reusable = engine_binding_admission.gate_curve_memo_origin_matches(
        sim,
        curve,
        origin,
        fresh_evidence=False,
    )
    identity = admission_module.BindingIdentity(
        'scope-test',
        'fixture-producer',
        'scope-r1',
        'native',
    )

    admission_module._record_live_cache_refusal(
        sim,
        identity,
        'receipt missing',
        scope=(
            admission_module._BindingAdmissionRefusalScope.SELECTED_BINDING_ONLY
            if selected_binding
            else admission_module._BindingAdmissionRefusalScope.GATE_CURVE_MEMO
        ),
        producer_evidence=producer_evidence,
        memo_provider_role=provider_role,
    )

    notice = admission_module.binding_admission_run_notice(sim)
    assert notice is not None
    expected_scope = (
        'cross-process cache replay and capture only'
        if reusable and not selected_binding
        else (
            'cross-process cache replay and capture for the selected '
            'binding only'
            if reusable
            else 'cross-process cache replay and capture, plus '
            'in-process gate-curve memo reuse'
        )
    )
    assert notice['notices'][0]['governs'] == expected_scope


def test_gate_memo_reuses_live_curve_without_metadata_receipt_digests(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provenance = {
        'binding_provenance_verifiable': False,
        'runtime_version': {
            'tag': 'value',
            'value': 'MAGEMin fixture runtime',
            'reason': None,
        },
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': 'a' * 64},
        },
        'selected_source_digests': {
            'species_catalog': {'sha256': None},
        },
    }
    _configure_magemin_origin_evidence(
        sim,
        monkeypatch,
        lambda: dict(provenance),
    )
    curve = {
        'source': 'gate_liquid_fraction:authoritative:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    }
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    record['law_disclosures'] = []
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }
    sim._freeze_gate_curve_from_gate_dispatch = lambda *_args, **_kwargs: pytest.fail(
        'an unchanged selected producer digest should reuse the live curve'
    )

    hit = sim._freeze_gate_curve_record()

    assert hit['curve'] == curve
    assert hit['disposition'] == 'memo-hit'


def test_gate_capture_rejects_foreign_origin_with_valid_consumer_receipt(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provenance = {
        'binding_provenance_verifiable': True,
        'runtime_version': {
            'tag': 'value',
            'value': 'MAGEMin fixture runtime',
            'reason': None,
        },
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': 'a' * 64},
        },
    }
    identity = _configure_magemin_origin_evidence(
        sim,
        monkeypatch,
        lambda: dict(provenance),
    )
    _write_gate_receipt_for_test(
        monkeypatch,
        tmp_path,
        identity,
        provenance,
    )
    from simulator.chemistry.kernel import ProviderRegistry
    from tests.binding_admission_fixtures import (
        register_synthetic_gate_curve_producer,
    )

    sim._chem_registry = ProviderRegistry()
    register_synthetic_gate_curve_producer(sim)
    curve = _freeze_gate_curve_fixture(
        sim,
        {
            'source': 'gate_liquid_fraction:fallback:test',
            'status': 'ok',
            'solidus_T_C': 1000.0,
            'liquidus_T_C': 1300.0,
        },
    )
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }

    control_store = PT0DeterminismStore(
        'capture', db_path=tmp_path / 'same-origin.db'
    )
    control_store.capture_gate_curve(
        sim,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        curve=curve,
    )
    assert control_store.summary()['entries'] == 1
    assert control_store.summary()['capture_calls'] == 1

    foreign_record = deepcopy(record)
    foreign_record['origin']['producer_configuration']['model']['model'] = (
        'foreign-producer-model'
    )
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **foreign_record,
    }
    store = PT0DeterminismStore(
        'capture', db_path=tmp_path / 'foreign-origin.db'
    )

    store.capture_gate_curve(
        sim,
        fO2_log=sim._compute_intrinsic_melt_fO2(),
        curve=curve,
    )

    assert store.summary()['entries'] == 0
    assert store.summary()['capture_calls'] == 0


def test_gate_capture_requires_curve_associated_with_active_record(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provenance = {
        'binding_provenance_verifiable': True,
        'runtime_version': {
            'tag': 'value',
            'value': 'MAGEMin fixture runtime',
            'reason': None,
        },
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': 'a' * 64},
        },
    }
    identity = _configure_magemin_origin_evidence(
        sim,
        monkeypatch,
        lambda: dict(provenance),
    )
    _write_gate_receipt_for_test(
        monkeypatch,
        tmp_path,
        identity,
        provenance,
    )
    from simulator.chemistry.kernel import ProviderRegistry
    from tests.binding_admission_fixtures import (
        register_synthetic_gate_curve_producer,
    )

    sim._chem_registry = ProviderRegistry()
    register_synthetic_gate_curve_producer(sim)
    curve = _freeze_gate_curve_fixture(
        sim,
        {
            'source': 'gate_liquid_fraction:fallback:test',
            'status': 'ok',
            'solidus_T_C': 1000.0,
            'liquidus_T_C': 1300.0,
        },
    )
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    record['provider_outcome'] = GateCurveProviderOutcome.FAILED
    sim._freeze_gate_liquid_fraction_cache = {
        'key': _freeze_gate_key_for_current_state(sim),
        **record,
    }
    fO2_log = sim._compute_intrinsic_melt_fO2()

    control_store = PT0DeterminismStore(
        'capture', db_path=tmp_path / 'associated-curve.db'
    )
    failed_store = PT0DeterminismStore(
        'capture', db_path=tmp_path / 'failed-provider.db'
    )
    failed_store.capture_gate_curve(
        sim,
        fO2_log=fO2_log,
        curve=curve,
    )
    assert failed_store.summary()['capture_calls'] == 0
    assert failed_store.summary()['entries'] == 0

    sim._freeze_gate_liquid_fraction_cache['provider_outcome'] = (
        GateCurveProviderOutcome.PRODUCED
    )
    control_store.capture_gate_curve(
        sim,
        fO2_log=fO2_log,
        curve=curve,
    )
    assert control_store.summary()['capture_calls'] == 1
    assert control_store.summary()['entries'] == 1

    different_curve = {**curve, 'liquidus_T_C': 1500.0}
    mismatch_store = PT0DeterminismStore(
        'capture', db_path=tmp_path / 'unassociated-curve.db'
    )
    mismatch_store.capture_gate_curve(
        sim,
        fO2_log=fO2_log,
        curve=different_curve,
    )
    assert mismatch_store.summary()['capture_calls'] == 0
    assert mismatch_store.summary()['entries'] == 0


def test_gate_memo_replay_return_is_not_written_to_core_memo(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'gate_liquid_fraction:replay:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    replay_calls = []
    store = PT0DeterminismStore('replay')

    def replay_gate_curve(target, *, fO2_log):
        replay_calls.append(fO2_log)
        target._last_reduced_real_replay_notices = []
        return dict(curve)

    monkeypatch.setattr(store, 'replay_gate_curve', replay_gate_curve)
    sim.configure_pt0_determinism_store(store)
    shared_cache = {}
    sim._freeze_gate_shared_curve_cache = shared_cache
    key = _freeze_gate_key_for_current_state(sim)
    prior_authority = sim._melt_redox_gate_authority_this_tick

    record = sim._melt_redox_liquidus_gate_record()
    assert record['disposition'] == 'replay'
    assert sim._establish_melt_redox_gate_authority_for_current_hour() == curve

    assert len(replay_calls) == 2
    assert key not in sim._freeze_gate_liquid_fraction_curve_memo
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert shared_cache == {}
    assert sim._melt_redox_gate_authority_this_tick is prior_authority
    assert sim._melt_redox_gate_authority_tick_hour is None


@pytest.mark.parametrize('foreign_member', ['pid', 'configuration'])
def test_core_gate_curve_memo_rejects_foreign_pid_or_configuration(
    foreign_member,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    if foreign_member == 'pid':
        record['origin']['producer_pid'] += 1
    else:
        record['origin']['producer_configuration']['model']['model'] = (
            'foreign-producer-model'
        )
    key = _freeze_gate_key_for_current_state(sim)
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo[key] = record
    producer_calls = []
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            producer_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    result = sim._melt_redox_liquidus_gate_curve()

    assert result == curve
    assert len(producer_calls) == 1
    assert sim._freeze_gate_liquid_fraction_curve_memo[key]['origin'][
        'producer_pid'
    ] == os.getpid()


@pytest.mark.parametrize('foreign_member', ['pid', 'configuration'])
def test_per_tick_gate_authority_rejects_foreign_pid_or_configuration(
    monkeypatch,
    foreign_member,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    record = engine_binding_admission.write_gate_curve_memo_record(sim, curve)
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    if foreign_member == 'pid':
        record['origin']['producer_pid'] += 1
    else:
        record['origin']['producer_configuration']['model']['model'] = (
            'foreign-producer-model'
        )
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()
    sim._melt_redox_gate_authority_this_tick = record
    sim._melt_redox_gate_authority_tick_hour = int(sim.melt.hour)
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    matching_identity = MAGEMinDomainIdentity(
        silica_verdict='in_band',
        projection_threshold_verdict='clear',
        certified_band=None,
        refusal_reason=None,
    )
    monkeypatch.setattr(
        sim,
        '_melt_redox_gate_current_pin_verdict',
        lambda: (matching_identity, True),
    )
    sim._melt_redox_gate_authority_tick_verdict_identity = matching_identity
    producer_calls = []
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            producer_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    result = sim._establish_melt_redox_gate_authority_for_current_hour()

    assert result == curve
    assert len(producer_calls) == 1
    assert sim._melt_redox_gate_authority_this_tick['origin'][
        'producer_pid'
    ] == os.getpid()


def test_per_tick_gate_authority_recomputes_unproven_primary_with_admitted_binding(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    identity = admission_module.BindingIdentity(
        'magemin', 'ig', 'magemin-ig-r1', 'subprocess'
    )
    provenance = {
        'binding_provenance_verifiable': True,
        'runtime_version': {
            'tag': 'value',
            'value': 'MAGEMin fixture runtime',
            'reason': None,
        },
        'runtime_artifacts': {
            'magemin_selected_binary': {'sha256': 'a' * 64},
        },
    }
    monkeypatch.setattr(
        admission_module,
        'selected_binding_identities',
        lambda *_args, **_kwargs: (identity,),
    )
    monkeypatch.setattr(
        admission_module,
        'selected_binding_provenance',
        lambda *_args, **_kwargs: dict(provenance),
    )
    _write_gate_receipt_for_test(
        monkeypatch,
        tmp_path,
        identity,
        provenance,
    )
    sim.backend = SimpleNamespace(name='unregistered-gate-backend')
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    evidence = engine_binding_admission.gate_curve_memo_evidence(
        sim,
        curve,
        include_selected_bindings=True,
    )
    assert evidence.producer_evidence == 'unproven'
    assert evidence.eligible
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        curve,
        evidence=evidence,
        provider_outcome=GateCurveProviderOutcome.PRODUCED,
    )
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()
    sim._melt_redox_gate_authority_this_tick = record
    sim._melt_redox_gate_authority_tick_hour = int(sim.melt.hour)

    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    matching_identity = MAGEMinDomainIdentity(
        silica_verdict='in_band',
        projection_threshold_verdict='clear',
        certified_band=None,
        refusal_reason=None,
    )
    monkeypatch.setattr(
        sim,
        '_melt_redox_gate_current_pin_verdict',
        lambda: (matching_identity, True),
    )
    sim._melt_redox_gate_authority_tick_verdict_identity = matching_identity
    producer_calls = []
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            producer_calls.append(fO2_log)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    assert sim._establish_melt_redox_gate_authority_for_current_hour() == curve
    assert len(producer_calls) == 1


def test_per_tick_gate_authority_matches_requested_buffer_offset_redox_state(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    state_a = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.1)
    state_b = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2)
    _set_freeze_gate_redox_state(sim, state_a)
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'unit-test',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        curve,
        redox_state=state_a,
    )
    record['provider_outcome'] = GateCurveProviderOutcome.PRODUCED
    sim._freeze_gate_liquid_fraction_cache = None
    sim._freeze_gate_liquid_fraction_curve_memo.clear()
    sim._melt_redox_gate_authority_this_tick = record
    sim._melt_redox_gate_authority_tick_hour = int(sim.melt.hour)
    from simulator.melt_backend.magemin import MAGEMinDomainIdentity

    matching_identity = MAGEMinDomainIdentity(
        silica_verdict='in_band',
        projection_threshold_verdict='clear',
        certified_band=None,
        refusal_reason=None,
    )
    monkeypatch.setattr(
        sim,
        '_melt_redox_gate_current_pin_verdict',
        lambda: (matching_identity, True),
    )
    sim._melt_redox_gate_authority_tick_verdict_identity = matching_identity
    producer_calls = []
    sim._freeze_gate_curve_from_gate_dispatch = (
        lambda reasons, *, fO2_log, repair_notices=None, redox_state=None: (
            producer_calls.append(redox_state)
            or _freeze_gate_curve_with_outcome(sim, curve)
        )
    )

    assert sim._establish_melt_redox_gate_authority_for_current_hour(
        redox_state=state_a,
    ) == curve
    assert producer_calls == []

    _set_freeze_gate_redox_state(sim, state_b)
    assert sim._establish_melt_redox_gate_authority_for_current_hour(
        redox_state=state_b,
    ) == curve
    assert producer_calls == [state_b]


def test_core_gate_curve_memo_does_not_reuse_fallback_after_provider_unavailable(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    _configure_kernel_liquidus_authority(sim, monkeypatch)
    provider_calls = []
    def unavailable(intent, **kwargs):
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        provider_calls.append(intent)
        raise ProviderUnavailableError('declared gate unavailable')
    monkeypatch.setattr(sim, '_dispatch_only', unavailable)
    for _ in range(2):
        with pytest.raises(EvaporationFluxRefusal):
            sim._melt_redox_liquidus_gate_curve()
    assert len(provider_calls) == 2
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert _freeze_gate_key_for_current_state(sim) not in sim._freeze_gate_liquid_fraction_curve_memo


@pytest.mark.parametrize(
    'stable_reason',
    [None, 'forbidden_species'],
    ids=['no-reason', 'forbidden-species'],
)
def test_core_gate_curve_memo_predicts_and_flags_after_stable_out_of_domain(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    stable_reason,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provider_calls = []
    shared_cache = {}
    sim._freeze_gate_shared_curve_cache = shared_cache

    def stable_out_of_domain(intent, *args, **kwargs):
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        provider_calls.append(intent)
        diagnostic = {'backend_status': 'out_of_domain'}
        if stable_reason is not None:
            diagnostic['backend_status_reason'] = stable_reason
        return IntentResult(
            intent=intent,
            status='out_of_domain',
            transition=None,
            diagnostic=diagnostic,
        )

    monkeypatch.setattr(sim, '_dispatch_only', stable_out_of_domain)
    curves = [sim._melt_redox_liquidus_gate_curve() for _ in range(2)]
    assert curves[0] == curves[1]
    expected = sim._freeze_gate_kress_floor_curve(None, [])
    assert curves[0]['path'] == expected['path']
    assert curves[0]['gate_provider_refusal']['status'] == 'out_of_domain'
    assert curves[0]['gate_provider_refusal']['reason'] == stable_reason
    assert curves[0]['gate_provider_refusal']['qualification'] == 'out_of_domain_kress91_floor_prediction'
    assert sim._freeze_gate_provider_outcome is GateCurveProviderOutcome.STABLE_REFUSAL
    snapshot = sim._make_snapshot()
    assert snapshot.liquid_fraction_gate['redox']['gate_provider_refusal']['status'] == 'out_of_domain'
    assert len(provider_calls) == 1


def test_core_gate_curve_memo_preserves_reason_only_refusal(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    diagnostic = {
        'backend_status': 'out_of_domain',
        'reason': 'silicate_window',
    }

    def stable_out_of_domain(intent, *args, **kwargs):
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        return IntentResult(
            intent=intent,
            status='out_of_domain',
            transition=None,
            diagnostic=diagnostic,
        )

    monkeypatch.setattr(sim, '_dispatch_only', stable_out_of_domain)
    curve = sim._melt_redox_liquidus_gate_curve()

    assert curve['gate_provider_refusal']['qualification'] == (
        'out_of_domain_kress91_floor_prediction'
    )
    assert curve['gate_provider_refusal']['reason'] == (
        'silicate_window'
    )



def test_ok_gate_curve_with_informational_reason_is_reused(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provider_calls = []

    def informational_provider_result(intent, *args, **kwargs):
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        provider_calls.append(intent)
        return IntentResult(
            intent=intent,
            status='ok',
            transition=None,
            diagnostic={
                'backend_status': 'ok',
                'backend_status_reason': 'composition_projected',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
                'liquid_fraction_path': (
                    (1000.0, 0.0),
                    (1300.0, 1.0),
                ),
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', informational_provider_result)

    first = sim._melt_redox_liquidus_gate_curve()
    key = _freeze_gate_key_for_current_state(sim)
    second = sim._melt_redox_liquidus_gate_curve()

    assert first == second
    assert first['source'] == 'gate_liquid_fraction'
    assert len(provider_calls) == 1
    assert sim._freeze_gate_liquid_fraction_curve_memo[key][
        'provider_outcome'
    ] is GateCurveProviderOutcome.PRODUCED


@pytest.mark.parametrize(
    ('initial_status', 'initial_diagnostic'),
    [
        pytest.param(
            'not_converged',
            {'backend_status': 'not_converged'},
            id='gate-provider-transient',
        ),
        pytest.param(
            'out_of_domain',
            {'backend_status': 'out_of_domain', 'backend_status_reason': 'timeout'},
            id='declared-gate-timeout-out-of-domain',
        ),
    ],
)
def test_core_gate_curve_memo_recomputes_after_provider_failure(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    initial_status,
    initial_diagnostic,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provider_calls = []

    def injected_provider_result(intent, *args, **kwargs):
        if intent is ChemistryIntent.GATE_LIQUID_FRACTION:
            provider_calls.append(intent)
            failure_attempts = (
                2 if initial_diagnostic.get('backend_status_reason') == 'timeout' else 1
            )
            if len(provider_calls) <= failure_attempts:
                return IntentResult(
                    intent=intent,
                    status=initial_status,
                    transition=None,
                    diagnostic=initial_diagnostic,
                )
            return IntentResult(
                intent=intent,
                status='ok',
                transition=None,
                diagnostic={
                    'backend_status': 'ok',
                    'solidus_T_C': 1000.0,
                    'liquidus_T_C': 1300.0,
                    'liquid_fraction_path': (
                        (1000.0, 0.0),
                        (1300.0, 1.0),
                    ),
                },
            )
        raise AssertionError(f'unexpected intent: {intent}')

    monkeypatch.setattr(sim, '_dispatch_only', injected_provider_result)
    monkeypatch.setattr(
        sim.backend,
        'find_liquidus_solidus',
        None,
        raising=False,
    )
    first = sim._melt_redox_liquidus_gate_curve()
    assert first['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
    assert first['gate_provider_refusal']['authority'] == 'extrapolated (lower-rung)'
    sim.melt.hour += 1
    key = _freeze_gate_key_for_current_state(sim)
    assert key not in sim._freeze_gate_liquid_fraction_curve_memo
    second = sim._melt_redox_liquidus_gate_curve()
    assert second['source'] == 'gate_liquid_fraction'
    assert second['solidus_T_C'] == 1000.0
    assert second['liquidus_T_C'] == 1300.0
    assert len(provider_calls) == (
        3 if initial_diagnostic.get('backend_status_reason') == 'timeout' else 2
    )
    assert sim._freeze_gate_liquid_fraction_curve_memo[key]['provider_outcome'] is GateCurveProviderOutcome.PRODUCED


def test_replay_gate_curve_is_not_written_to_core_memo(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'gate_liquid_fraction:replay:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    replay_calls = []
    store = PT0DeterminismStore('replay')

    def replay_gate_curve(target, *, fO2_log):
        replay_calls.append(fO2_log)
        target._last_reduced_real_replay_notices = []
        return dict(curve)

    monkeypatch.setattr(store, 'replay_gate_curve', replay_gate_curve)
    sim.configure_pt0_determinism_store(store)
    key = _freeze_gate_key_for_current_state(sim)

    assert sim._melt_redox_liquidus_gate_curve() == curve
    assert len(replay_calls) == 1
    assert key not in sim._freeze_gate_liquid_fraction_curve_memo


def test_replay_gate_curve_is_not_pinned_as_tick_authority(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve = _freeze_gate_curve_fixture(sim, {
        'source': 'gate_liquid_fraction:replay:test',
        'status': 'ok',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
    })
    replay_calls = []
    store = PT0DeterminismStore('replay')

    def replay_gate_curve(target, *, fO2_log):
        replay_calls.append(fO2_log)
        target._last_reduced_real_replay_notices = []
        return dict(curve)

    monkeypatch.setattr(store, 'replay_gate_curve', replay_gate_curve)
    sim.configure_pt0_determinism_store(store)
    prior_authority = object()
    prior_tick_hour = -1
    sim._melt_redox_gate_authority_this_tick = prior_authority
    sim._melt_redox_gate_authority_tick_hour = prior_tick_hour

    assert sim._establish_melt_redox_gate_authority_for_current_hour() == curve
    assert len(replay_calls) == 1
    assert sim._melt_redox_gate_authority_this_tick is prior_authority
    assert sim._melt_redox_gate_authority_tick_hour == prior_tick_hour


@pytest.mark.parametrize(
    ('silica_wt_pct', 'expect_miss'),
    [(29.999, True), (30.001, False)],
)
def test_legacy_unflagged_gate_replay_row_is_missed_only_out_of_band(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    silica_wt_pct,
    expect_miss,
):
    from simulator.reduced_real_determinism import (
        PT0CacheMiss,
        _curve_payload,
        canonical_replay_key,
    )

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
        liquid_fraction_provider='magemin',
    )
    composition_wt_pct = {
        'SiO2': silica_wt_pct,
        'MgO': 50.0,
        'FeO': 50.0 - silica_wt_pct,
    }
    composition_mol = {
        species: amount / resolve_species_formula(
            species,
            sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species, amount in composition_wt_pct.items()
    }
    ledger = AtomLedger(registry=sim.atom_ledger.registry)
    ledger.load_external_mol(
        _CLEANED_MELT_ACCOUNT,
        composition_mol,
        source='legacy MAGEMin gate row admission test',
        material_origin='feedstock',
    )
    sim.atom_ledger = ledger
    sim._register_freeze_gate_liquid_fraction_providers()

    store = PT0DeterminismStore('replay')
    monkeypatch.setattr(
        store,
        '_authorize_cached_real_replay',
        lambda *_args, **_kwargs: None,
    )
    fO2_log = sim._freeze_gate_liquidus_fO2_log(
        float(sim._current_melt_redox_fO2_log())
    )
    replay_key = canonical_replay_key(
        sim,
        artifact='freeze_gate_curve',
        intent=ChemistryIntent.GATE_LIQUID_FRACTION,
        fO2_log=fO2_log,
        fe_redox_policy='intrinsic',
        provider_role='fallback',
        control_quantization=store.control_quantization,
    )
    legacy_curve = {
        'source': 'gate_liquid_fraction:legacy',
        'solidus_T_C': 1000.0,
        'liquidus_T_C': 1300.0,
        'path': ((1000.0, 0.0), (1300.0, 1.0)),
    }
    store._store(
        'freeze_gate_curve',
        replay_key,
        {'curve': _curve_payload(legacy_curve)},
        law_disclosures=[],
    )

    if expect_miss:
        with pytest.raises(PT0CacheMiss):
            store.replay_gate_curve(sim, fO2_log=fO2_log)
        assert store.hits == 0
        assert store.last_cache_state is None
    else:
        replayed = store.replay_gate_curve(sim, fO2_log=fO2_log)
        assert replayed == legacy_curve
        assert replayed.get('authority') is None
        assert store.hits == 1


@pytest.mark.parametrize('memo_form', ('local', 'shared'))
def test_gate_memo_origin_rejects_configuration_change(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    memo_form,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    key = _freeze_gate_key_for_current_state(sim)
    stale_curve = {
        'source': 'stale-binding',
        'solidus_T_C': 900.0,
        'liquidus_T_C': 1200.0,
    }
    record = engine_binding_admission.write_gate_curve_memo_record(
        sim,
        stale_curve,
    )
    record['origin']['producer_configuration']['model']['model'] = (
        'other-admitted-model'
    )
    shared_cache = {}
    if memo_form == 'local':
        sim._freeze_gate_liquid_fraction_cache = {
            'key': key,
            **record,
        }
    else:
        sim._freeze_gate_shared_curve_cache = shared_cache
        shared_cache[key] = record
    calls = []

    def dispatch(intent, *args, **kwargs):
        calls.append(intent)
        return IntentResult(
            intent=intent,
            status='ok',
            transition=None,
            diagnostic={'solidus_T_C': 1000.0, 'liquidus_T_C': 1300.0},
        )

    monkeypatch.setattr(sim, '_dispatch_only', dispatch)

    curve = sim._freeze_gate_curve()

    assert calls == [ChemistryIntent.GATE_LIQUID_FRACTION]
    assert curve['source'] == 'gate_liquid_fraction'


def test_freeze_gate_curve_path_records_sr18_repair_notice(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )

    curve = sim._freeze_gate_curve_from_path(
        (
            {'temperature_C': 1000.0, 'liquid_fraction': -0.2},
            {'temperature_C': 1100.0, 'liquid_fraction': 0.5},
            {'temperature_C': 1200.0, 'liquid_fraction': 1.2},
            {'temperature_C': None, 'liquid_fraction': 0.7},
        ),
        solidus_T_C=1000.0,
        liquidus_T_C=1200.0,
        source='gate_liquid_fraction',
    )

    assert curve['path'] == ((1000.0, 0.0), (1100.0, 0.5), (1200.0, 1.0))
    assert [notice['site'] for notice in sim._reduced_real_repair_notices] == [
        'SR18',
        'SR18',
        'SR18',
    ]
    assert [notice['action'] for notice in sim._reduced_real_repair_notices] == [
        'clamp_fraction',
        'clamp_fraction',
        'drop_point',
    ]
    assert [notice['raw_fraction'] for notice in sim._reduced_real_repair_notices] == [
        -0.2,
        1.2,
        0.7,
    ]


def _external_liquidus_points(raw_fraction: float) -> tuple:
    return (
        {'temperature_C': 1000.0, 'liquid_fraction': 0.0},
        {'temperature_C': 1150.0, 'liquid_fraction': 0.5},
        {'temperature_C': 1300.0, 'liquid_fraction': raw_fraction},
    )


def test_external_liquidus_fraction_below_epsilon_is_refused(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """An external path must not have f(liquidus) overwritten to 1."""

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    raw_fraction = 0.95
    curve = sim._freeze_gate_curve_from_path(
        _external_liquidus_points(raw_fraction),
        solidus_T_C=1000.0,
        liquidus_T_C=1300.0,
        source='external-engine',
    )

    assert curve is None
    notices = sim._reduced_real_repair_notices
    assert [notice['kind'] for notice in notices] == [
        FREEZE_GATE_LIQUIDUS_FRACTION_INCONSISTENT,
    ]
    assert notices[0]['type'] == 'typed_notice'
    assert notices[0]['action'] == 'refuse_curve'
    assert notices[0]['temperature_C'] == 1300.0
    assert notices[0]['raw_fraction'] == raw_fraction


def test_external_liquidus_fraction_within_epsilon_snaps_to_one(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """A supplied fraction inside the finder band still snaps to 1."""

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    raw_fraction = 1.0 - LIQUIDUS_LIQUID_EPSILON
    expected_path = ((1000.0, 0.0), (1150.0, 0.5), (1300.0, 1.0))
    curve = sim._freeze_gate_curve_from_path(
        _external_liquidus_points(raw_fraction),
        solidus_T_C=1000.0,
        liquidus_T_C=1300.0,
        source='external-engine',
    )

    assert curve['path'] == expected_path
    assert getattr(sim, '_reduced_real_repair_notices', []) == []


def test_failed_freeze_gate_refusal_preserves_repair_notices_without_memoizing(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    shared_cache = {}
    sim._freeze_gate_shared_curve_cache = shared_cache
    store = PT0DeterminismStore('capture')
    sim.configure_pt0_determinism_store(store)
    gate_provider_calls = []

    def dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            return IntentResult(
                intent=intent,
                status='ok',
                transition=None,
                diagnostic={},
            )
        gate_provider_calls.append(intent)
        return IntentResult(
            intent=intent,
            status='ok',
            transition=None,
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1300.0,
                'liquidus_T_C': 1200.0,
                'liquid_fraction_path': (
                    {'temperature_C': 1000.0, 'liquid_fraction': -0.2},
                    {'temperature_C': None, 'liquid_fraction': 0.5},
                ),
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', dispatch)
    for _ in range(2):
        sim._reduced_real_repair_notices = []
        with pytest.raises(EvaporationFluxRefusal):
            sim._freeze_gate_curve()
        assert [notice['site'] for notice in sim._reduced_real_repair_notices] == ['SR18', 'SR18']
        assert sim._freeze_gate_liquid_fraction_cache is None
        assert shared_cache == {}
        assert store._entries == {}
    assert len(gate_provider_calls) == 2


def test_uncacheable_gate_curve_refusal_skips_every_memo(
    monkeypatch,
    tmp_path,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    shared_cache = {}
    sim._freeze_gate_shared_curve_cache = shared_cache
    store = PT0DeterminismStore('capture', db_path=tmp_path / 'uncacheable.db')
    sim.configure_pt0_determinism_store(store)
    def unavailable_dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.OVERHEAD_GAS_EQUILIBRIUM:
            return IntentResult(
                intent=intent,
                status='ok',
                transition=None,
                diagnostic={},
            )
        raise ProviderUnavailableError('gate provider runtime failure')

    monkeypatch.setattr(sim, '_dispatch_only', unavailable_dispatch)
    with pytest.raises(EvaporationFluxRefusal):
        sim._freeze_gate_curve()
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert shared_cache == {}
    assert store.capture_sequence == []


def test_freeze_gate_invalid_curve_refuses_without_source_replacement(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    monkeypatch.setattr(
        sim,
        '_dispatch_only',
        lambda intent, **_kwargs: IntentResult(
            intent=intent,
            status='ok',
            transition=None,
            diagnostic={'solidus_T_C': 1300.0, 'liquidus_T_C': 1200.0},
        ),
    )
    monkeypatch.setattr(
        sim.backend,
        'find_liquidus_solidus',
        lambda **_kwargs: pytest.fail('invalid gate called backend'),
        raising=False,
    )
    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_from_kernel_liquidus',
        lambda *_args, **_kwargs: pytest.fail('invalid gate called kernel'),
    )

    with pytest.raises(EvaporationFluxRefusal):
        sim._freeze_gate_curve()
    assert not getattr(sim, '_reduced_real_repair_notices', [])


def test_fallback_authorized_redox_transition_is_balanced_and_provenanced(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1500.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 10_000.0},
        source='test fallback transition oxygen provenance',
        material_origin="feedstock",
    )

    def unavailable_curve():
        raise ProviderUnavailableError('fallback transition test failure')

    monkeypatch.setattr(sim, '_freeze_gate_curve_record', unavailable_curve)
    transition_count = len(sim.atom_ledger.transitions)

    diagnostic = sim._apply_fe_redox_respeciation()

    assert len(sim.atom_ledger.transitions) == transition_count + 1
    transition = sim.atom_ledger.transitions[-1]
    transition.validate_conservation(sim.atom_ledger.registry)
    assert transition.name == 'fe_redox_respeciation'
    assert transition.reason == 'fe_redox_respeciation'
    assert diagnostic['transition_name'] == transition.name
    assert diagnostic['gate_authority']['kind'] == 'fallback'
    assert all(
        lot.source == 'melt_redox_gate_authority:fallback'
        for lot in (*transition.debits, *transition.credits)
    )
    assert all(
        lot.meta['melt_redox_gate_authority']['fallback_status']
        == 'liquidus_unavailable_floor_fallback'
        for lot in (*transition.debits, *transition.credits)
    )
    fallback_record = sim._melt_redox_liquidus_gate_fallback_diagnostics[-1]
    assert fallback_record['status'] == 'liquidus_unavailable_floor_fallback'
    assert fallback_record['source'] == (
        'none:liquidus_unavailable'
    )


def test_fallback_diagnostic_log_survives_recovered_last_value(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    curve_calls = 0

    def fail_then_recover_curve():
        nonlocal curve_calls
        curve_calls += 1
        if curve_calls == 1:
            raise ProviderUnavailableError('durable diagnostic test failure')
        return gate_curve_memo_record(
            _freeze_gate_curve_fixture(sim, {
                'source': 'test_recovered_curve',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1700.0,
            }),
            None,
            (),
            'live',
        )

    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        fail_then_recover_curve,
    )

    sim._melt_redox_liquidus_gate_curve()
    fallback_record = dict(
        sim._melt_redox_liquidus_gate_fallback_diagnostics[0]
    )
    sim._melt_redox_liquidus_gate_curve()

    assert sim._last_melt_redox_liquidus_gate_diagnostic['status'] == 'ok'
    assert sim._melt_redox_liquidus_gate_fallback_count == 1
    assert list(sim._melt_redox_liquidus_gate_fallback_diagnostics) == [
        fallback_record
    ]
    assert fallback_record['status'] == 'liquidus_unavailable_floor_fallback'
    assert fallback_record['source'] == 'none:liquidus_unavailable'


def test_fallback_log_is_bounded_and_snapshot_serializes_hourly_summary(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )

    def unavailable_curve():
        raise ProviderUnavailableError('bounded fallback history failure')

    monkeypatch.setattr(sim, '_freeze_gate_curve_record', unavailable_curve)

    for _ in range(300):
        sim._melt_redox_liquidus_gate_curve()

    snapshot = sim._make_snapshot()
    summary = snapshot.oxygen_reservoir['melt_redox_gate_fallback']

    assert sim._melt_redox_liquidus_gate_fallback_count == 300
    assert len(sim._melt_redox_liquidus_gate_fallback_diagnostics) == 256
    assert len(sim._melt_redox_liquidus_gate_fallback_hourly) == 1
    assert summary['engaged'] is True
    assert summary['total_count'] == 300
    assert summary['history_maxlen'] == 256
    assert len(summary['recent']) == 256
    assert summary['recent_hourly'] == [{
        'campaign': sim.melt.campaign.name,
        'hour': int(sim.melt.hour),
        'campaign_hour': int(sim.melt.campaign_hour),
        'count': 300,
    }]


def test_unrecognised_engine_status_does_not_authorize_the_redox_floor_fallback(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """An engine contract violation must NOT become "melt is fully liquid".

    THIS IS THE CONSEQUENCE TEST for the provider-side status validation. The
    provider tests pin the mechanism -- an unrecognised adapter token raises
    IntentResultStatusError at the DTO boundary. They cannot see what happens
    to that exception afterwards, and the answer used to be: it was caught by
    a generic handler in _resolved_melt_redox_gate_authority, reclassified as
    'unavailable' by a substring test on the message, and routed to the floor
    fallback -- which declares the melt fully liquid above the Kress91
    calibration floor and can commit an fe_redox_respeciation transition.

    So the fix was cosmetic on this path: the DTO raised exactly as designed
    and the next frame turned it straight back into a permissive default.

    CONTRAST WITH THE SIBLING TEST above,
    test_fallback_authorized_redox_transition_is_balanced_and_provenanced,
    which raises ProviderUnavailableError and asserts the fallback DOES
    authorize a transition. That behaviour is correct and must not change: a
    KNOWN absence is a measurement failure, and asserting solid without data
    would be worse. The distinction this test defends is between "nobody
    answered" (fall back) and "somebody answered something we cannot
    interpret" (refuse) -- the same two fail-closed categories the kernel
    vocabulary exists to keep apart.

    FALSIFIABILITY: goes red if the IntentResultStatusError re-raise is
    removed from _resolved_melt_redox_gate_authority, because the generic
    handler then swallows it, no exception reaches the caller, and a
    transition is appended. It also goes red if the error is re-raised but a
    transition is somehow still committed. Verified against the pre-fix code:
    without the re-raise the ledger gains a transition and pytest.raises
    fails on the missing exception.
    """
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1500.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': 10_000.0},
        source='test unrecognised status refusal oxygen provenance',
        material_origin="feedstock",
    )

    def unrecognised_status_curve():
        # Exactly what the MAGEMin / AlphaMELTS providers now raise when an
        # adapter reports a token outside INTENT_RESULT_STATUSES.
        raise IntentResultStatusError('failed')

    monkeypatch.setattr(
        sim,
        '_freeze_gate_curve_record',
        unrecognised_status_curve,
    )
    transition_count = len(sim.atom_ledger.transitions)
    fallback_count = len(sim._melt_redox_liquidus_gate_fallback_diagnostics)

    with pytest.raises(IntentResultStatusError) as excinfo:
        sim._apply_fe_redox_respeciation()

    # The offending token survives to the caller rather than being flattened
    # into a generic availability failure.
    assert excinfo.value.status == 'failed'

    # No ledger authority was taken on the strength of an uninterpretable
    # engine answer, and no fallback record was manufactured for it.
    assert len(sim.atom_ledger.transitions) == transition_count
    assert (
        len(sim._melt_redox_liquidus_gate_fallback_diagnostics)
        == fallback_count
    )


def test_freeze_gate_dispatches_its_absolute_redox_state(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provider = _FakeMAGEMinGateFallbackProvider()
    sim._chem_registry._authoritative[
        ChemistryIntent.GATE_LIQUID_FRACTION
    ] = provider
    monkeypatch.setattr(
        sim,
        '_register_freeze_gate_liquid_fraction_providers',
        lambda: None,
    )

    redox_state = RedoxState.absolute(
        sim._freeze_gate_liquidus_fO2_log(
            float(sim._current_melt_redox_fO2_log())
        )
    )
    curve = sim._freeze_gate_curve(redox_state=redox_state)

    assert curve['liquidus_T_C'] == pytest.approx(1300.0)
    request = provider.requests[0]
    assert isinstance(request.redox_state, RedoxState)
    assert request.redox_state.kind == 'absolute'
    assert request.redox_state is redox_state
    assert request.fO2_log == pytest.approx(
        request.redox_state.log_fO2_at(REDOX_STATE_REFERENCE_T_K)
    )


def test_freeze_gate_wrapper_passes_buffer_offset_redox_state(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.fe_redox import _reanchor_redox_state

    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    fO2_log = sim._freeze_gate_liquidus_fO2_log(
        float(sim._current_melt_redox_fO2_log())
    )
    redox_state = _reanchor_redox_state(
        RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2),
        fO2_log,
    )
    provider = _FakeMAGEMinGateFallbackProvider()
    sim._chem_registry._authoritative[
        ChemistryIntent.GATE_LIQUID_FRACTION
    ] = provider
    monkeypatch.setattr(
        sim,
        '_register_freeze_gate_liquid_fraction_providers',
        lambda: None,
    )

    curve = sim._freeze_gate_curve(redox_state=redox_state)

    assert curve['liquidus_T_C'] == pytest.approx(1300.0)
    request = provider.requests[0]
    assert request.redox_state is redox_state
    assert request.redox_state.kind == 'buffer_offset'
    assert request.fO2_log == pytest.approx(fO2_log)



@pytest.mark.parametrize(
    ('initial_status', 'initial_diagnostic'),
    [
        pytest.param(
            'ok',
            {
                'backend_status': 'ok',
                'solidus_T_C': 1300.0,
                'liquidus_T_C': 1200.0,
            },
            id='invalid-bounds',
        ),
        pytest.param(
            'ok',
            {
                'backend_status': 'ok',
                'backend_status_reason': 'timeout',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
                'liquid_fraction_path': (
                    (1000.0, 0.0),
                    (1300.0, 1.0),
                ),
            },
            id='ok-timeout-retries-provider',
        ),
        pytest.param(
            'unavailable',
            {'backend_status': 'unavailable'},
            id='initialization-failure',
        ),
        pytest.param(
            'out_of_domain',
            {
                'backend_status': 'out_of_domain',
                'backend_status_reason': 'timeout',
            },
            id='timeout-retries-provider',
        ),
        pytest.param(
            'out_of_domain',
            {
                'backend_status': 'out_of_domain',
                'backend_status_reason': 'subprocess_died',
            },
            id='subprocess-death-retries-provider',
        ),
    ],
)
def test_failed_gate_provider_refusal_does_not_enter_any_memo(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    initial_status,
    initial_diagnostic,
):
    sim = _build_freeze_gate_sim(
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        enabled=True,
    )
    provider_calls = []
    shared_cache = {}
    captures = []
    sim._freeze_gate_shared_curve_cache = shared_cache
    capture_store = SimpleNamespace(
        capture_enabled=True,
        capture_gate_curve=lambda *args, **kwargs: captures.append(
            (args, kwargs)
        ),
    )
    monkeypatch.setattr(sim, '_pt0_store', lambda: capture_store)

    def injected_provider_result(intent, *args, **kwargs):
        assert intent is ChemistryIntent.GATE_LIQUID_FRACTION
        provider_calls.append(intent)
        failure_attempts = (
            2 if initial_diagnostic.get('backend_status_reason') == 'timeout' else 1
        )
        if len(provider_calls) <= failure_attempts:
            return IntentResult(
                intent=intent,
                status=initial_status,
                transition=None,
                diagnostic=initial_diagnostic,
            )
        return IntentResult(
            intent=intent,
            status='ok',
            transition=None,
            diagnostic={
                'backend_status': 'ok',
                'solidus_T_C': 1000.0,
                'liquidus_T_C': 1300.0,
                'liquid_fraction_path': (
                    (1000.0, 0.0),
                    (1300.0, 1.0),
                ),
            },
        )

    monkeypatch.setattr(sim, '_dispatch_only', injected_provider_result)

    if initial_diagnostic.get('backend_status_reason') == 'timeout':
        first = sim._melt_redox_liquidus_gate_curve()
        assert first['source'] == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
        assert first['gate_provider_refusal']['authority'] == 'extrapolated (lower-rung)'
        sim.melt.hour += 1
    else:
        with pytest.raises(EvaporationFluxRefusal):
            sim._melt_redox_liquidus_gate_curve()
    key = _freeze_gate_key_for_current_state(sim)
    assert sim._freeze_gate_liquid_fraction_cache is None
    assert shared_cache == {}
    assert captures == []
    assert key not in sim._freeze_gate_liquid_fraction_curve_memo
    second = sim._melt_redox_liquidus_gate_curve()
    assert len(provider_calls) == (
        3 if initial_diagnostic.get('backend_status_reason') == 'timeout' else 2
    )
    assert second['source'] == 'gate_liquid_fraction'
    assert second['solidus_T_C'] == 1000.0
    assert second['liquidus_T_C'] == 1300.0
    assert shared_cache[key]['curve']['source'] == 'gate_liquid_fraction'
    assert sim._freeze_gate_liquid_fraction_curve_memo[key]['provider_outcome'] is GateCurveProviderOutcome.PRODUCED
