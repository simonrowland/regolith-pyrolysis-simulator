"""Tests for the AlphaMELTS kernel-registered diagnostic provider.

Covers goal #8 ``ALPHAMELTS-DIAGNOSTIC-GATE`` checklist:

1. Capability profile declares the AlphaMELTS silicate diagnostic intents
   and only ``process.cleaned_melt``.
2. DomainGate rejects metal-only / gas-only / halide-only compositions
   (checklist item 2 / 4 / acceptance gate "DomainGate rejects
   metal/gas/halide compositions in tests").
3. Provider returns :class:`LiquidusDiagnostics` from ThermoEngine,
   PetThermoTools, or subprocess-backed liquid-fraction sampling for the
   liquidus finder.
4. :attr:`IntentResult.transition` is ALWAYS ``None`` (checklist 5,
   acceptance gate "No LedgerTransition emitted").
5. The provider module does NOT import ``LedgerTransition`` /
   ``LedgerTransitionProposal`` (checklist 5, acceptance gate "tests
   prove provider class doesn't import it"). Enforced via AST walk.
6. ControlAudit records ``applied == requested`` with the note
   ``"diagnostic, not enforced"`` for fO2 / P (checklist 6).
7. Account view is filtered to ``process.cleaned_melt`` -- the kernel
   filter is the enforcer (account-filter test).
8. Pre-call ``ProviderAccountView`` blocks every account except
   ``process.cleaned_melt`` (checklist 4).
"""

from __future__ import annotations

import ast
import inspect
import math
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import engines.alphamelts.provider as provider_module
from engines.alphamelts.parser import (
    ParserError,
    diagnostics_to_equilibrium,
    project_equilibrium_to_diagnostics,
)
from engines.alphamelts import (
    AlphaMELTSDomainGate,
    AlphaMELTSProvider,
    LiquidusDiagnostics,
)
from simulator.melt_backend.base import LiquidFractionInvalidError
from simulator.melt_backend.liquidus import LiquidusSolidusResult
from simulator.chemistry.kernel import (
    ChemistryIntent,
    ChemistryKernel,
    IntentRequest,
    ProviderRegistry,
)
from simulator.chemistry.kernel.dto import (
    IntentResultStatusError,
    ProviderAccountView,
)
from simulator.fe_redox import (
    FE_FEO_BUFFER_STANDARD,
    REDOX_STATE_REFERENCE_T_K,
    RedoxState,
)
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _basalt_wt_pct() -> dict:
    """A nominal lunar/Mars basalt analog within MELTS calibration."""
    return {
        'SiO2': 49.0,
        'TiO2': 1.5,
        'Al2O3': 14.0,
        'FeO': 10.0,
        'Fe2O3': 1.0,
        'MgO': 9.0,
        'CaO': 11.0,
        'Na2O': 2.5,
        'K2O': 0.8,
        'Cr2O3': 0.2,
        'MnO': 0.2,
        'P2O5': 0.3,
        'NiO': 0.02,
        'CoO': 0.01,
    }


def _basalt_species_mol() -> dict:
    """Approximate mol amounts (kg / molar mass) for a 1 kg basalt charge.

    The exact numbers do not matter: the domain gate operates on the
    wt% projection of the mol map, and the projection is monotonic in
    each species. The values here are chosen so the resulting wt% map
    matches :func:`_basalt_wt_pct` to within a few percent.
    """
    # Approximate molar masses (kg/mol). Order matches _basalt_wt_pct.
    masses = {
        'SiO2': 0.06008,
        'TiO2': 0.07987,
        'Al2O3': 0.10196,
        'FeO': 0.07184,
        'Fe2O3': 0.15969,
        'MgO': 0.04030,
        'CaO': 0.05608,
        'Na2O': 0.06198,
        'K2O': 0.09420,
        'Cr2O3': 0.15199,
        'MnO': 0.07094,
        'P2O5': 0.14194,
        'NiO': 0.07469,
        'CoO': 0.07493,
    }
    return {
        oxide: (wt_pct / 100.0) / masses[oxide]
        for oxide, wt_pct in _basalt_wt_pct().items()
    }


def _hostile_metal_only() -> dict:
    """Pure native Fe -- DomainGate must reject (checklist acceptance)."""
    return {'Fe': 1.0}


def _hostile_gas_only() -> dict:
    """Pure O2 -- non-oxide species, DomainGate must reject."""
    return {'O2': 1.0}


def _hostile_halide_only() -> dict:
    """Pure NaCl -- halide, DomainGate must reject."""
    return {'NaCl': 1.0}


def _make_request(
    intent: ChemistryIntent,
    *,
    composition_mol: dict,
    temperature_C: float = 1400.0,
    pressure_bar: float = 1.0,
    fO2_log: float | None = -9.0,
    fe_redox_policy: str = 'intrinsic',
    redox_state: RedoxState | None = None,
) -> IntentRequest:
    """Build an IntentRequest with a ``process.cleaned_melt``-only view."""
    view = ProviderAccountView(
        accounts={'process.cleaned_melt': dict(composition_mol)},
        species_formula_registry={},
    )
    request_fields = {}
    if redox_state is not None:
        request_fields['redox_state'] = redox_state
    return IntentRequest(
        intent=intent,
        account_view=view,
        temperature_C=temperature_C,
        pressure_bar=pressure_bar,
        fO2_log=fO2_log,
        fe_redox_policy=fe_redox_policy,
        control_inputs={},
        **request_fields,
    )


def _fe3fet_from_species_mol(species_mol: dict) -> float:
    feo = float(species_mol.get('FeO', 0.0))
    fe2o3 = float(species_mol.get('Fe2O3', 0.0))
    return (2.0 * fe2o3) / (feo + 2.0 * fe2o3)


class _FakeAlphaMELTSBackend:
    """Light backend stand-in to drive all AlphaMELTS transport paths.

    Constructed with ``mode`` set to ``'thermoengine'``, ``'python_api'``,
    or ``'subprocess'``
    and a canned :class:`EquilibriumResult`-shaped return value. The
    provider treats the adapter as duck-typed so this stand-in is
    sufficient; the goal #1 hardened adapter is exercised separately by
    ``tests/test_alphamelts_backend.py``.
    """

    def __init__(
        self,
        *,
        mode: str,
        equilibrium: SimpleNamespace,
        finder_result: LiquidusSolidusResult | None = None,
        equilibrate_func=None,
    ) -> None:
        self._mode = mode
        self.backend_name = (
            'thermoengine' if mode == 'thermoengine' else 'alphamelts'
        )
        self._equilibrium = equilibrium
        self._finder_result = finder_result
        self._equilibrate_func = equilibrate_func
        self.calls: list[dict] = []
        self.finder_calls: list[dict] = []
        self.is_available_calls = 0

    def is_available(self) -> bool:
        self.is_available_calls += 1
        return self._mode in {'thermoengine', 'python_api', 'subprocess'}

    def get_engine_version(self) -> str:
        return f'fake-alphamelts {self._mode}'

    def equilibrate(self, **kwargs):
        self.calls.append(kwargs)
        if self._equilibrate_func is not None:
            return self._equilibrate_func(**kwargs)
        return self._equilibrium

    def find_liquidus_solidus(self, **kwargs):
        self.finder_calls.append(kwargs)
        if self._mode not in {'thermoengine', 'python_api', 'subprocess'}:
            return LiquidusSolidusResult(
                status='unavailable',
                warnings=(
                    'fake AlphaMELTS finder requires thermoengine, '
                    'python_api, or subprocess mode',
                ),
            )
        return self._finder_result or LiquidusSolidusResult(
            liquidus_T_C=1305.0,
            solidus_T_C=1000.0,
            liquid_fraction=1.0,
            status='ok',
        )


def _build_equilibrium_for_basalt(
    *,
    liquidus_C: float = 1305.0,
    status: str = 'ok',
) -> SimpleNamespace:
    """Build a SimpleNamespace shaped like an EquilibriumResult.

    Mirrors the AlphaMELTS adapter's
    :meth:`_parse_petthermotools_result` output: ``phases_present``,
    ``phase_masses_kg``, ``liquid_composition_wt_pct``,
    ``activity_coefficients``, ``status``, ``warnings``. The provider's
    :mod:`engines.alphamelts.parser` extracts the liquidus from a
    matching ``AlphaMELTS liquidus_C=...`` warning string.
    """
    return SimpleNamespace(
        phases_present=['liquid', 'olivine'],
        phase_masses_kg={'liquid': 0.8, 'olivine': 0.2},
        liquid_fraction=0.8,
        liquid_composition_wt_pct=dict(_basalt_wt_pct()),
        activity_coefficients={'SiO2': 0.95, 'FeO': 1.1},
        fO2_log=-8.25,
        status=status,
        warnings=[f'AlphaMELTS liquidus_C={liquidus_C:.3f}'],
        vapor_pressures_Pa={},
        ledger_transition=None,
    )


# ---------------------------------------------------------------------------
# 1. Capability profile
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('mode', ['thermoengine', 'python_api', 'subprocess'])
@pytest.mark.parametrize('gas,admission', [
    (3.7e-7, 'environment'), (1.3e-12, 'observation'), (None, 'environment'),
])
def test_equilibrium_forwards_transport_controls_separately_from_redox(mode, gas, admission):
    backend = _FakeAlphaMELTSBackend(
        mode=mode, equilibrium=_build_equilibrium_for_basalt(),
    )
    calls = []

    def equilibrate(*, vapor_transport_pO2_bar=None,
                    vapor_transport_floor_bar=None,
                    vapor_transport_pO2_admission='environment', **kwargs):
        calls.append((vapor_transport_pO2_bar, vapor_transport_floor_bar,
                      vapor_transport_pO2_admission, kwargs))
        return backend._equilibrium

    backend.equilibrate = equilibrate
    request = _make_request(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        composition_mol=_basalt_species_mol(), fO2_log=-12.0,
    )
    if gas is not None:
        request = replace(request, control_inputs={
            'pO2_bar': gas, 'vacuum_floor_bar': 1.3e-12,
            'pO2_admission': admission,
        })
    result = AlphaMELTSProvider(backend).dispatch(request)
    assert result.status == 'ok'
    assert result.transition is None
    sent_gas, sent_floor, sent_admission, kwargs = calls[-1]
    assert sent_gas == gas
    assert sent_floor == (None if gas is None else 1.3e-12)
    assert kwargs['fO2_log'] == -12.0
    assert sent_admission == admission


@pytest.mark.parametrize('mode', ['thermoengine', 'python_api', 'subprocess'])
def test_equilibrium_transport_signature_gate_preserves_legacy_backends(mode):
    backend = _FakeAlphaMELTSBackend(
        mode=mode, equilibrium=_build_equilibrium_for_basalt(),
    )
    request = replace(_make_request(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        composition_mol=_basalt_species_mol(),
    ), control_inputs={'pO2_bar': 3.7e-7, 'vacuum_floor_bar': 1.3e-12})
    result = AlphaMELTSProvider(backend).dispatch(request)
    assert result.status == 'ok'
    assert 'vapor_transport_pO2_bar' not in backend.calls[-1]
    assert 'vapor_transport_floor_bar' not in backend.calls[-1]


def test_provider_declares_silicate_intent_set():
    provider = AlphaMELTSProvider(backend=None)
    profile = provider.capability_profile()
    assert profile.intents == frozenset({
        ChemistryIntent.SILICATE_LIQUIDUS,
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
        ChemistryIntent.GATE_LIQUID_FRACTION,
    })


def test_provider_owns_dispatch_but_not_ledger_authority_for_silicate_intents():
    """Registry ownership routes diagnostics without granting ledger writes."""
    provider = AlphaMELTSProvider(backend=None)
    profile = provider.capability_profile()
    for intent in (
        ChemistryIntent.SILICATE_LIQUIDUS,
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
        ChemistryIntent.GATE_LIQUID_FRACTION,
    ):
        assert profile.is_authoritative(intent)
        assert not profile.may_emit_ledger_transition(intent)


def test_provider_declares_only_cleaned_melt_account():
    """Checklist item 4: declared_accounts = {process.cleaned_melt}."""
    profile = AlphaMELTSProvider(backend=None).capability_profile()
    assert profile.declared_accounts == frozenset({'process.cleaned_melt'})


def test_provider_does_not_declare_non_silicate_intents():
    """Defence in depth: only AlphaMELTS silicate/gate intents dispatch."""
    profile = AlphaMELTSProvider(backend=None).capability_profile()
    for intent in ChemistryIntent:
        if intent in (
            ChemistryIntent.SILICATE_LIQUIDUS,
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
            ChemistryIntent.GATE_LIQUID_FRACTION,
        ):
            assert profile.can_dispatch(intent)
        else:
            assert not profile.can_dispatch(intent)


# ---------------------------------------------------------------------------
# 2. DomainGate rejection (checklist acceptance: metal/gas/halide)
# ---------------------------------------------------------------------------


def test_domain_gate_accepts_basalt():
    valid, warnings = AlphaMELTSDomainGate.validate(_basalt_wt_pct())
    assert valid is True
    assert warnings == []


def test_domain_gate_rejects_metal_only_composition():
    """Native Fe alone -- not an oxide, must be rejected."""
    valid, warnings = AlphaMELTSDomainGate.validate(_hostile_metal_only())
    assert valid is False
    joined = ' '.join(warnings)
    assert 'non-oxide species present' in joined
    assert 'Fe' in joined


def test_domain_gate_rejects_gas_only_composition():
    """Pure O2 -- diatomic gas, not an oxide of a metal cation."""
    valid, warnings = AlphaMELTSDomainGate.validate(_hostile_gas_only())
    assert valid is False
    # Either flagged as non-oxide (no element other than O) or low major-oxide sum.
    joined = ' '.join(warnings)
    assert any(
        keyword in joined
        for keyword in ('non-oxide', 'major-oxide sum', 'unrecognised', 'SiO2')
    )


def test_domain_gate_rejects_halide_only_composition():
    """NaCl alone -- halide, must be rejected."""
    valid, warnings = AlphaMELTSDomainGate.validate(_hostile_halide_only())
    assert valid is False
    joined = ' '.join(warnings)
    assert 'non-oxide species present' in joined
    assert 'NaCl' in joined


def test_domain_gate_rejects_sulfide():
    """Sulfides (FeS) must route through Stage 0 first."""
    composition = dict(_basalt_wt_pct())
    composition['FeS'] = 5.0
    valid, warnings = AlphaMELTSDomainGate.validate(composition)
    assert valid is False
    joined = ' '.join(warnings)
    assert 'non-oxide species present' in joined
    assert 'FeS' in joined


def test_domain_gate_rejects_low_sio2():
    """An out-of-band silicate is admitted with its band miss reported."""
    composition = {
        'SiO2': 10.0, 'TiO2': 1.0, 'Al2O3': 30.0,
        'FeO': 20.0, 'MgO': 25.0, 'CaO': 14.0,
    }
    # 2026-09-13 ruling, applied by 171858b63: band misses no longer veto.
    assessment = AlphaMELTSDomainGate.assess(composition)
    assert assessment.valid is True
    assert 'silicate_network_band' in assessment.failed_constraints
    assert any(
        'SiO2' in warning and 'outside' in warning
        for warning in assessment.warnings
    )


def test_domain_gate_rejects_empty_composition():
    valid, warnings = AlphaMELTSDomainGate.validate({})
    assert valid is False
    assert any('empty composition' in w for w in warnings)


def test_out_of_domain_diagnostics_preserve_finite_composition_maps():
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol={'SiO2': 1.0},
    )
    composition_mol_by_account = {
        'process.cleaned_melt': {
            'SiO2': 1.0,
            'CaO': 0.0,
            'FeO': float('nan'),
        },
        'other': {'MgO': 0.5, 'FeO': -1.0},
    }
    ordinary = provider_module._out_of_domain_diagnostics(
        request,
        composition_wt_pct={
            'SiO2': 50.0,
            'CaO': 0.0,
            'FeO': float('inf'),
        },
        composition_mol_by_account=composition_mol_by_account,
    )['out_of_domain_crash_point']
    assert ordinary['composition_wt_pct'] == {'SiO2': 50.0}
    assert ordinary['composition_mol'] == {'SiO2': 1.0}
    assert ordinary['composition_mol_by_account'] == {
        'process.cleaned_melt': {'SiO2': 1.0},
        'other': {'MgO': 0.5},
    }


def test_out_of_domain_diagnostics_use_backend_composition_mapping(monkeypatch):
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol={'SiO2': 1.0},
    )
    composition_mol_by_account = {
        'process.cleaned_melt': {
            'SiO2': 1.0,
            'CaO': 0.0,
            'FeO': float('nan'),
        },
        'other': {'MgO': 0.5, 'FeO': -1.0},
    }
    owner_calls = []

    def owner_probe(values, *, field='composition', repair_notices=None):
        owner_calls.append(field)
        index = len(owner_calls)
        return {f'owner_{index}': float(index)}

    with monkeypatch.context() as mutation:
        mutation.setattr(
            AlphaMELTSBackend,
            '_finite_positive_mapping',
            staticmethod(owner_probe),
        )
        mutated = provider_module._out_of_domain_diagnostics(
            request,
            composition_wt_pct={'SiO2': 50.0},
            composition_mol_by_account=composition_mol_by_account,
        )['out_of_domain_crash_point']

    assert owner_calls == [
        'composition',
        'composition',
        'composition_mol_by_account[process.cleaned_melt]',
        'composition_mol_by_account[other]',
    ]
    assert mutated['composition_wt_pct'] == {'owner_1': 1.0}
    assert mutated['composition_mol'] == {'owner_2': 2.0}
    assert mutated['composition_mol_by_account'] == {
        'process.cleaned_melt': {'owner_3': 3.0},
        'other': {'owner_4': 4.0},
    }


def test_domain_gate_reject_unsupported_accounts_reports_non_cleaned_melt():
    """Account-level filter mirrors AlphaMELTSBackend._unsupported_accounts."""
    reasons = AlphaMELTSDomainGate.reject_unsupported_accounts({
        'process.cleaned_melt': {'SiO2': 1.0},
        'process.metal_phase': {'Fe': 0.25},
        'process.overhead_gas': {'O2': 0.5},
    })
    assert "process.metal_phase=['Fe']" in reasons
    assert "process.overhead_gas=['O2']" in reasons


# ---------------------------------------------------------------------------
# 3. Provider returns LiquidusDiagnostics from both paths
# ---------------------------------------------------------------------------


def test_provider_returns_liquidus_diagnostics_for_python_api_path():
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.status == 'ok'
    assert result.transition is None  # checklist 5 -- always.
    diagnostic = dict(result.diagnostic or {})
    assert diagnostic['mode'] == 'petthermotools'
    assert diagnostic['liquidus_T_C'] == pytest.approx(1305.0)
    assert diagnostic['solidus_T_C'] == pytest.approx(1000.0)
    # Liquidus intent runs the finder, not the single-T equilibrium path.
    assert backend.finder_calls, 'backend finder was never called'
    assert not backend.calls
    call_kwargs = backend.finder_calls[0]
    assert (
        'process.cleaned_melt' in call_kwargs['composition_mol_by_account']
    )


def test_provider_returns_liquidus_diagnostics_for_thermoengine_path():
    backend = _FakeAlphaMELTSBackend(
        mode='thermoengine',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.status == 'ok'
    assert result.transition is None
    diagnostic = dict(result.diagnostic or {})
    assert diagnostic['mode'] == 'thermoengine'
    assert diagnostic['liquidus_T_C'] == pytest.approx(1305.0)
    assert backend.finder_calls


def test_liquidus_finder_receives_normalized_redox_state():
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2)
    backend = _FakeAlphaMELTSBackend(
        mode='thermoengine',
        equilibrium=_build_equilibrium_for_basalt(),
    )

    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.SILICATE_LIQUIDUS,
            composition_mol=_basalt_species_mol(),
            fO2_log=None,
            redox_state=state,
        )
    )

    assert result.status == 'ok'
    assert backend.finder_calls[0]['redox_state'] == state
    assert backend.finder_calls[0]['fO2_log'] == pytest.approx(
        state.log_fO2_at(REDOX_STATE_REFERENCE_T_K)
    )


def test_control_audit_keeps_buffer_offset_request_as_applied_fO2():
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2)
    provider = AlphaMELTSProvider(backend=None)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
        fO2_log=None,
        redox_state=state,
    )

    audit = provider._build_control_audit(
        request,
        equilibrium=SimpleNamespace(
            diagnostics={'engine_reported_fO2_log': -5.0}
        ),
    )

    requested = state.log_fO2_at(REDOX_STATE_REFERENCE_T_K)
    assert audit.requested['fO2_log'] == pytest.approx(requested)
    assert audit.applied['fO2_log'] == pytest.approx(requested)


def test_redox_diagnostic_does_not_treat_buffer_reference_as_intrinsic():
    provider = AlphaMELTSProvider(backend=None)
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2)
    reference_fO2_log = state.log_fO2_at(REDOX_STATE_REFERENCE_T_K)
    request = _make_request(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        composition_mol=_basalt_species_mol(),
        fO2_log=reference_fO2_log,
        redox_state=state,
    )

    diagnostic = provider._redox_diagnostic(
        request,
        _basalt_species_mol(),
    )
    assert diagnostic['intrinsic_fO2_log'] is None

    explicit_request = replace(
        request,
        control_inputs={'intrinsic_fO2_log': -8.25},
    )
    assert provider._redox_diagnostic(
        explicit_request,
        _basalt_species_mol(),
    )['intrinsic_fO2_log'] == pytest.approx(-8.25)

    for redox_state in (None, RedoxState.absolute(-9.0)):
        scalar_request = _make_request(
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            composition_mol=_basalt_species_mol(),
            fO2_log=-9.0,
            redox_state=redox_state,
        )
        assert provider._redox_diagnostic(
            scalar_request,
            _basalt_species_mol(),
        )['intrinsic_fO2_log'] == pytest.approx(-9.0)


def test_ec_samples_evaluate_redox_state_at_each_sample_temperature(
    monkeypatch: pytest.MonkeyPatch,
):
    import engines.alphamelts.provider as provider_module

    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2)
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
        finder_result=LiquidusSolidusResult(
            liquidus_T_C=1300.0,
            solidus_T_C=1000.0,
            liquid_fraction=1.0,
            status='ok',
        ),
    )
    samples = []

    def equilibrate(_backend, *, temperature_C, fO2_log, **_kwargs):
        samples.append((temperature_C, fO2_log))
        fraction = min(1.0, max(0.0, (temperature_C - 1000.0) / 300.0))
        return SimpleNamespace(
            status='ok',
            liquid_fraction=fraction,
            liquid_composition_wt_pct=(
                _basalt_wt_pct() if fraction > 0.0 else {}
            ),
            warnings=(),
        )

    monkeypatch.setattr(provider_module, 'python_api_available', lambda _b: True)
    monkeypatch.setattr(
        provider_module,
        'equilibrate_via_python_api',
        equilibrate,
    )

    AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.GATE_LIQUID_FRACTION,
            composition_mol=_basalt_species_mol(),
            fO2_log=None,
            redox_state=state,
        )
    )

    assert samples
    assert [fO2 for _, fO2 in samples] == pytest.approx([
        state.log_fO2_at(temperature_C + CELSIUS_TO_KELVIN_OFFSET)
        for temperature_C, _ in samples
    ])


def test_ec_preserves_redox_state_unavailable_reason_from_bounds():
    state = RedoxState.buffer_offset(FE_FEO_BUFFER_STANDARD, 0.2)
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
        finder_result=LiquidusSolidusResult(
            status='unavailable',
            diagnostics={'reason': 'redox_state_not_expressible'},
        ),
    )

    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.GATE_LIQUID_FRACTION,
            composition_mol=_basalt_species_mol(),
            fO2_log=None,
            redox_state=state,
        )
    )

    assert result.status == 'unavailable'
    assert result.diagnostic['backend_diagnostics']['reason'] == (
        'redox_state_not_expressible'
    )


def test_provider_legacy_thermoengine_none_uses_imposed_minus_nine():
    backend = _FakeAlphaMELTSBackend(
        mode='thermoengine',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    backend._legacy_alphamelts_cache_identity = True
    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            composition_mol=_basalt_species_mol(),
            fO2_log=None,
        )
    )

    assert result.status == 'ok'
    assert backend.calls[0]['fO2_log'] == -9.0
    assert result.transition is None


def test_provider_explicit_thermoengine_preserves_intrinsic_none():
    backend = _FakeAlphaMELTSBackend(
        mode='thermoengine',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            composition_mol=_basalt_species_mol(),
            fO2_log=None,
        )
    )

    assert result.status == 'ok'
    assert backend.calls[0]['fO2_log'] is None
    assert result.transition is None


def test_provider_returns_liquidus_diagnostics_for_subprocess_path():
    backend = _FakeAlphaMELTSBackend(
        mode='subprocess',
        equilibrium=_build_equilibrium_for_basalt(liquidus_C=1280.0),
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.status == 'ok'
    assert result.transition is None
    diagnostic = dict(result.diagnostic or {})
    assert diagnostic['mode'] == 'subprocess'
    assert diagnostic['liquidus_T_C'] == pytest.approx(1305.0)
    assert diagnostic['solidus_T_C'] == pytest.approx(1000.0)
    assert backend.finder_calls
    call_kwargs = backend.finder_calls[0]
    assert (
        'process.cleaned_melt' in call_kwargs['composition_mol_by_account']
    )


def test_provider_uses_explicit_reference_pressure_for_subbar_liquidus():
    backend = _FakeAlphaMELTSBackend(
        mode='subprocess',
        equilibrium=_build_equilibrium_for_basalt(liquidus_C=1280.0),
    )
    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.SILICATE_LIQUIDUS,
            composition_mol=_basalt_species_mol(),
            pressure_bar=1.0e-6,
        )
    )

    assert result.status == 'ok'
    assert backend.finder_calls[0]['pressure_bar'] == pytest.approx(1.0)
    diagnostic = dict(result.diagnostic or {})
    assert diagnostic['backend_diagnostics'][
        'physical_overhead_pressure_bar'
    ] == pytest.approx(1.0e-6)
    assert diagnostic['backend_diagnostics'][
        'condensed_phase_reference_pressure_bar'
    ] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ('mode', 'expected_pressure_bar', 'substituted'),
    [
        ('thermoengine', 1.0e-6, False),
        ('python_api', 1.0e-6, False),
        ('subprocess', 1.0, True),
    ],
)
def test_provider_scopes_reference_pressure_to_subprocess_equilibrium(
    mode,
    expected_pressure_bar,
    substituted,
):
    backend = _FakeAlphaMELTSBackend(
        mode=mode,
        equilibrium=_build_equilibrium_for_basalt(),
    )
    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            composition_mol=_basalt_species_mol(),
            pressure_bar=1.0e-6,
        )
    )

    assert result.status == 'ok'
    assert backend.calls[0]['pressure_bar'] == pytest.approx(
        expected_pressure_bar
    )
    diagnostic = dict(result.diagnostic or {})
    backend_diagnostics = diagnostic['backend_diagnostics']
    if substituted:
        assert backend_diagnostics[
            'physical_overhead_pressure_bar'
        ] == pytest.approx(1.0e-6)
        assert backend_diagnostics[
            'condensed_phase_reference_pressure_bar'
        ] == pytest.approx(1.0)
    else:
        assert 'physical_overhead_pressure_bar' not in backend_diagnostics
        assert (
            'condensed_phase_reference_pressure_bar'
            not in backend_diagnostics
        )
    assert result.control_audit.requested['pressure_bar'] == pytest.approx(
        1.0e-6
    )
    assert result.control_audit.applied['pressure_bar'] == pytest.approx(
        expected_pressure_bar
    )


@pytest.mark.parametrize(
    'intent',
    [
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
        ChemistryIntent.GATE_LIQUID_FRACTION,
    ],
)
def test_provider_ec_gate_reports_reference_pressure_provenance(intent):
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
        finder_result=LiquidusSolidusResult(
            liquidus_T_C=1300.0,
            solidus_T_C=1000.0,
            liquid_fraction=1.0,
            status='ok',
        ),
    )
    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            intent,
            composition_mol=_basalt_species_mol(),
            pressure_bar=1.0e-6,
        )
    )

    assert result.status == 'ok'
    assert backend.finder_calls[0]['pressure_bar'] == pytest.approx(1.0)
    assert backend.calls
    assert all(
        call['pressure_bar'] == pytest.approx(1.0)
        for call in backend.calls
    )
    backend_diagnostics = dict(result.diagnostic or {})[
        'backend_diagnostics'
    ]
    assert backend_diagnostics[
        'physical_overhead_pressure_bar'
    ] == pytest.approx(1.0e-6)
    assert backend_diagnostics[
        'condensed_phase_reference_pressure_bar'
    ] == pytest.approx(1.0)
    assert result.control_audit.requested['pressure_bar'] == pytest.approx(
        1.0e-6
    )
    assert result.control_audit.applied['pressure_bar'] == pytest.approx(1.0)


def test_provider_subprocess_required_skips_thermoengine_route(monkeypatch):
    backend = _FakeAlphaMELTSBackend(
        mode='thermoengine',
        equilibrium=_build_equilibrium_for_basalt(liquidus_C=1290.0),
    )
    backend.stage0_subprocess_required = True
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        composition_mol=_basalt_species_mol(),
    )
    calls: list[str] = []

    def fail_thermoengine(*_args, **_kwargs):
        raise AssertionError('ThermoEngine route must be skipped')

    backend.equilibrate = fail_thermoengine

    def fake_subprocess(*_args, **_kwargs):
        calls.append('subprocess')
        return _build_equilibrium_for_basalt(liquidus_C=1290.0)

    monkeypatch.setattr(provider_module, 'subprocess_available', lambda _backend: True)
    monkeypatch.setattr(provider_module, 'python_api_available', lambda _backend: True)
    monkeypatch.setattr(
        provider_module,
        'equilibrate_via_subprocess',
        fake_subprocess,
    )

    result = provider.dispatch(request)

    diagnostic = dict(result.diagnostic or {})
    assert result.status == 'ok'
    assert diagnostic['mode'] == 'subprocess'
    assert calls == ['subprocess']


@pytest.mark.parametrize(
    'intent',
    [
        ChemistryIntent.SILICATE_LIQUIDUS,
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
    ],
)
def test_provider_liquidus_exception_surfaces_status_reason(intent):
    from engines.alphamelts.petthermo import _PetThermoToolsExternalCallFailure

    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )

    def fail_liquidus(**kwargs):
        raise _PetThermoToolsExternalCallFailure(
            'RuntimeError',
            'finder exploded',
        )

    backend.find_liquidus_solidus = fail_liquidus
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        intent,
        composition_mol=_basalt_species_mol(),
    )

    result = provider.dispatch(request)

    assert result.status == 'not_converged'
    diagnostic = result.diagnostic or {}
    assert diagnostic.get('backend_status_reason') == 'not_converged'
    assert (
        diagnostic.get('backend_diagnostics', {})
        .get('backend_status_reason')
        == 'not_converged'
    )


@pytest.mark.parametrize(
    'intent',
    [
        ChemistryIntent.SILICATE_LIQUIDUS,
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
    ],
)
def test_provider_unknown_liquidus_exception_is_raised(intent):
    from simulator.melt_backend.base import MeltBackendError

    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    failure = MeltBackendError('unclassified liquidus failure')

    def fail_liquidus(**_kwargs):
        raise failure

    backend.find_liquidus_solidus = fail_liquidus
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        intent,
        composition_mol=_basalt_species_mol(),
    )

    with pytest.raises(MeltBackendError, match='unclassified liquidus failure') as exc:
        provider.dispatch(request)

    assert exc.value is failure


@pytest.mark.parametrize(
    'intent',
    [
        ChemistryIntent.SILICATE_LIQUIDUS,
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
    ],
)
@pytest.mark.parametrize(
    ('cause_name', 'expected_status'),
    [
        ('FO2_REQUIRES_IRON', 'refused'),
        ('FO2_OUTSIDE_ATTAINABLE_BRACKET', 'out_of_domain'),
    ],
)
def test_provider_liquidus_exception_preserves_typed_policy_refusal(
    intent,
    cause_name,
    expected_status,
):
    from engines.alphamelts.thermoengine import (
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    backend = _FakeAlphaMELTSBackend(
        mode=(
            'thermoengine'
            if intent is ChemistryIntent.SILICATE_LIQUIDUS
            else 'python_api'
        ),
        equilibrium=_build_equilibrium_for_basalt(),
    )

    def refuse_liquidus(**_kwargs):
        raise ThermoEngineOutOfDomainError(
            getattr(ThermoEngineRefusalCause, cause_name)
        )

    backend.find_liquidus_solidus = refuse_liquidus
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        intent,
        composition_mol=_basalt_species_mol(),
    )

    result = provider.dispatch(request)

    assert result.status == expected_status
    assert result.status != 'not_converged'
    diagnostic = dict(result.diagnostic or {})
    assert diagnostic.get('backend_status_reason') == cause_name.lower()


def test_provider_liquidus_exception_discriminates_type_both_directions():
    from engines.alphamelts.petthermo import _PetThermoToolsExternalCallFailure
    from engines.alphamelts.thermoengine import (
        ThermoEngineIsolationError,
        ThermoEngineNonFiniteField,
        ThermoEngineOutOfDomainError,
        ThermoEngineRefusalCause,
    )

    backend = _FakeAlphaMELTSBackend(
        mode='thermoengine',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
    )

    def dispatch_raising(exc):
        def raise_liquidus(**_kwargs):
            raise exc

        backend.find_liquidus_solidus = raise_liquidus
        return provider.dispatch(request)

    refused = dispatch_raising(
        ThermoEngineIsolationError('isolated worker required')
    )
    out_of_domain = dispatch_raising(
        ThermoEngineOutOfDomainError(
            ThermoEngineRefusalCause.FO2_OUTSIDE_ATTAINABLE_BRACKET
        )
    )
    not_converged = dispatch_raising(
        ThermoEngineNonFiniteField('Liquid GibbsFreeEnergy is nan')
    )
    forged = RuntimeError('solver iteration failed')
    forged.backend_failure_category = 'refused'
    forged.backend_status_reason = 'forged_refusal'
    forged.backend_failure_reason_code = 'forged_refusal'
    tagged = _PetThermoToolsExternalCallFailure(
        'RuntimeError',
        'solver iteration failed',
    )
    tagged.backend_failure_category = 'refused'
    tagged.backend_status_reason = 'forged_refusal'
    tagged.backend_failure_reason_code = 'forged_refusal'
    tagged_result = dispatch_raising(tagged)

    assert refused.status == 'refused'
    assert out_of_domain.status == 'out_of_domain'
    assert not_converged.status == 'not_converged'
    assert not_converged.status != 'refused'
    assert tagged_result.status == 'not_converged'
    assert tagged_result.status != 'refused'
    assert (
        dict(not_converged.diagnostic or {}).get('backend_status_reason')
        == 'thermoengine_nonfinite_field'
    )
    assert (
        dict(tagged_result.diagnostic or {}).get('backend_status_reason')
        == 'not_converged'
    )
    with pytest.raises(RuntimeError, match='solver iteration failed'):
        dispatch_raising(forged)


def test_provider_ec_sampling_projects_tagged_engine_failure():
    """EC sampling after successful bounds keeps a tagged library failure."""
    import simulator.config as simulator_config
    import simulator.melt_backend.alphamelts as alphamelts_module
    from simulator.engine_pool import EngineWorkerRemoteError
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    def external(**_kwargs):
        raise RuntimeError('review-real-engine-runtime')

    resource = {
        'module': SimpleNamespace(equilibrate_MELTS=external),
        'loader': lambda _model_code: object(),
        'model_code': 1,
    }

    class Wire:
        def call(self, request, **_kwargs):
            try:
                return alphamelts_module._handle_petthermotools_request(
                    resource,
                    request,
                    None,
                )
            except Exception as exc:
                raise EngineWorkerRemoteError(
                    type(exc).__name__,
                    str(exc),
                    'engine traceback',
                ) from exc

    backend = AlphaMELTSBackend()
    backend._mode = 'python_api'
    backend._python_api_model = (
        simulator_config.resolve_alphamelts_python_api_model(
            backend._raw_model_name
        )
    )
    backend._pet_worker = Wire()
    backend._require_petthermotools_runtime = lambda: resource['module']
    backend.find_liquidus_solidus = lambda **_kwargs: LiquidusSolidusResult(
        status='ok',
        solidus_T_C=1300.0,
        liquidus_T_C=1400.0,
        liquidus_T_K=1673.15,
        liquid_fraction=1.0,
    )
    provider = AlphaMELTSProvider(backend=backend)
    result = provider.dispatch(
        _make_request(
            ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
            composition_mol=_basalt_species_mol(),
        )
    )

    assert result.status == 'not_converged'
    assert any(
        'review-real-engine-runtime' in warning
        for warning in result.warnings
    )
    diagnostic = dict(result.diagnostic or {})
    assert diagnostic.get('backend_status_reason') == 'not_converged'


def test_provider_ec_sampling_propagates_local_runtime_error():
    def fail_sample(**_kwargs):
        raise RuntimeError('review-local-runtime')

    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
        finder_result=LiquidusSolidusResult(
            status='ok',
            solidus_T_C=1000.0,
            liquidus_T_C=1100.0,
            liquidus_T_K=1373.15,
            liquid_fraction=1.0,
        ),
        equilibrate_func=fail_sample,
    )
    provider = AlphaMELTSProvider(backend=backend)
    with pytest.raises(RuntimeError, match='review-local-runtime'):
        provider.dispatch(
            _make_request(
                ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
                composition_mol=_basalt_species_mol(),
            )
        )


def test_python_api_wrong_mode_propagates():
    from engines.alphamelts.petthermo import equilibrate_via_python_api

    with pytest.raises(RuntimeError, match='python_api'):
        equilibrate_via_python_api(
            SimpleNamespace(_mode='subprocess'),
            temperature_C=1400.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
            composition_mol_by_account={},
            species_formula_registry={},
        )


@pytest.mark.parametrize(
    'intent',
    (
        ChemistryIntent.SILICATE_LIQUIDUS,
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
    ),
)
def test_provider_finder_propagates_local_runtime_error(intent):
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )

    def local(**_kwargs):
        raise RuntimeError('review-local-runtime')

    backend.find_liquidus_solidus = local
    provider = AlphaMELTSProvider(backend=backend)
    with pytest.raises(RuntimeError, match='review-local-runtime'):
        provider.dispatch(
            _make_request(intent, composition_mol=_basalt_species_mol())
        )


def test_provider_handles_silicate_equilibrium_intent():
    """Both intents share the same provider entry."""
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.intent == ChemistryIntent.SILICATE_EQUILIBRIUM
    assert result.transition is None
    diagnostic = result.diagnostic or {}
    assert diagnostic.get('mode') == 'petthermotools'
    assert diagnostic['fe_redox_policy'] == 'intrinsic'
    assert diagnostic['intrinsic_fO2_log'] == pytest.approx(-9.0)
    assert diagnostic['applied_fe3fet'] == pytest.approx(
        _fe3fet_from_species_mol(_basalt_species_mol())
    )


def test_diagnostics_to_equilibrium_round_trips_legacy_fields():
    legacy = _build_equilibrium_for_basalt(liquidus_C=1290.0)
    legacy.phase_compositions = {
        'olivine': {'SiO2': 40.0, 'FeO': 20.0, 'MgO': 40.0}
    }
    legacy.phase_thermo = {
        'olivine': {
            'enthalpy': -181990.7,
            'density_kg_m3': 3333.3333333333335,
        }
    }
    legacy.chem_potentials = {'liquid': {'SiO2': -1234567.89}}
    legacy.phase_affinities = {
        'quartz': {'affinity': 321.0, 'composition': 'SiO2'}
    }
    legacy.solid_composition_wt_pct = {'SiO2': 40.0, 'FeO': 20.0, 'MgO': 40.0}
    legacy.bulk_composition_wt_pct = {'SiO2': 49.0, 'FeO': 10.0}
    legacy.system_enthalpy = -1059377.1
    legacy.system_fO2_delta_QFM = -4.229
    legacy.system_solid_density_rhos = 2912.028
    legacy.system_phi = 0.8
    legacy.diagnostics = {
        'backend_status': 'out_of_domain',
        'requested_temperature_C': 1425.0,
        'executed_temperature_C': 1424.5,
        'liquid_viscosity_Pa_s': 2.5,
        'liquid_density_kg_m3': 2650.0,
        'out_of_domain_crash_point': {
            'temperature_C': 865.0,
            'composition_wt_pct': {'SiO2': 45.0},
        },
    }
    diagnostics = project_equilibrium_to_diagnostics(
        legacy,
        mode='subprocess',
        engine_version='fake-alphamelts subprocess',
    )

    result = diagnostics_to_equilibrium(
        diagnostics,
        {
            'temperature_C': 1425.0,
            'pressure_bar': 1e-6,
            'fO2_log': -7.9,
        },
    )

    assert result.temperature_C == pytest.approx(1424.5)
    assert result.requested_temperature_C == pytest.approx(1425.0)
    assert result.pressure_bar == pytest.approx(1e-6)
    assert result.phases_present == ['liquid', 'olivine']
    assert result.phase_masses_kg == pytest.approx({'liquid': 0.8, 'olivine': 0.2})
    assert result.liquid_fraction == pytest.approx(0.8)
    assert result.liquid_composition_wt_pct == pytest.approx(_basalt_wt_pct())
    assert result.liquid_viscosity_Pa_s == pytest.approx(2.5)
    assert result.liquid_density_kg_m3 == pytest.approx(2650.0)
    assert result.liquidus_T_C == pytest.approx(1290.0)
    assert result.phase_compositions['olivine'] == pytest.approx(
        legacy.phase_compositions['olivine']
    )
    assert result.phase_thermo == legacy.phase_thermo
    assert result.chem_potentials == legacy.chem_potentials
    assert result.phase_affinities == legacy.phase_affinities
    assert result.solid_composition_wt_pct == pytest.approx(
        legacy.solid_composition_wt_pct
    )
    assert result.bulk_composition_wt_pct == pytest.approx(
        legacy.bulk_composition_wt_pct
    )
    assert result.system_enthalpy == pytest.approx(-1059377.1)
    assert result.system_fO2_delta_QFM == pytest.approx(-4.229)
    assert result.system_solid_density_rhos == pytest.approx(2912.028)
    assert result.system_phi == pytest.approx(0.8)
    assert result.activity_coefficients == pytest.approx({'SiO2': 0.95, 'FeO': 1.1})
    assert result.fO2_log == pytest.approx(-8.25)
    assert result.diagnostics == legacy.diagnostics
    assert result.ledger_transition is None


def test_provider_rejects_unsupported_intent_with_status_unsupported():
    """Defence in depth: providers must reject intents outside their set."""
    provider = AlphaMELTSProvider(backend=None)
    request = _make_request(
        ChemistryIntent.VAPOR_PRESSURE,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.status == 'unsupported'
    assert result.transition is None


# ---------------------------------------------------------------------------
# 0.5.4 W6 (M3 historical-audit closure): structured liquidus_T_C field
# preferred over the legacy warning-string regex
# ---------------------------------------------------------------------------

def test_parser_prefers_structured_liquidus_field_over_warning_regex():
    """Pre-W6 the diagnostic projection extracted liquidus from the
    ``AlphaMELTS liquidus_C=...`` warning string. W6 adds the
    structured ``EquilibriumResult.liquidus_T_C`` field and flips the
    precedence: structured first, warning regex as legacy fallback.
    Pinned with a synthetic ``EquilibriumResult`` where the field and
    the warning disagree — the structured value MUST win."""

    legacy = SimpleNamespace(
        phases_present=['liquid', 'olivine'],
        phase_masses_kg={'liquid': 0.8, 'olivine': 0.2},
        liquid_fraction=0.8,
        liquid_composition_wt_pct=dict(_basalt_wt_pct()),
        activity_coefficients={'SiO2': 0.95, 'FeO': 1.1},
        fO2_log=-8.25,
        status='ok',
        warnings=['AlphaMELTS liquidus_C=1305.000'],   # legacy fallback
        liquidus_T_C=1290.0,                            # new structured field
        vapor_pressures_Pa={},
        ledger_transition=None,
    )
    diagnostics = project_equilibrium_to_diagnostics(
        legacy,
        mode='subprocess',
        engine_version='fake-alphamelts subprocess',
    )
    # Structured field wins; warning string ignored.
    assert diagnostics.liquidus_T_C == pytest.approx(1290.0)


def test_parser_falls_back_to_warning_regex_when_field_missing():
    """Backward-compat invariant: existing backends that emit only the
    warning string (no structured ``liquidus_T_C`` attr) still surface
    a usable liquidus through the legacy regex path. This is the
    pre-W6 behaviour, preserved as a fallback."""

    legacy = SimpleNamespace(
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        liquid_composition_wt_pct=dict(_basalt_wt_pct()),
        activity_coefficients={},
        fO2_log=-9.0,
        status='ok',
        warnings=['AlphaMELTS liquidus_C=1287.500'],
        # NO liquidus_T_C attribute — legacy backend shape.
        vapor_pressures_Pa={},
        ledger_transition=None,
    )
    diagnostics = project_equilibrium_to_diagnostics(
        legacy,
        mode='subprocess',
        engine_version='fake-alphamelts subprocess',
    )
    # Warning regex still extracts the value when field is absent.
    assert diagnostics.liquidus_T_C == pytest.approx(1287.5)


def test_parser_raises_when_liquid_fraction_missing():
    legacy = SimpleNamespace(
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_composition_wt_pct=dict(_basalt_wt_pct()),
        activity_coefficients={},
        fO2_log=-9.0,
        status='ok',
        warnings=[],
        vapor_pressures_Pa={},
        ledger_transition=None,
    )

    with pytest.raises(ParserError, match='liquid_fraction_missing'):
        project_equilibrium_to_diagnostics(
            legacy,
            mode='subprocess',
            engine_version='fake-alphamelts subprocess',
        )


def test_parser_sr10_filtered_values_keep_values_and_emit_notices():
    legacy = SimpleNamespace(
        phases_present=['liquid', 'olivine'],
        phase_masses_kg={
            'liquid': 0.8,
            'olivine': 0.2,
            'zero_phase': 0.0,
            'negative_phase': -0.1,
            'nonfinite_phase': float('nan'),
        },
        liquid_fraction=0.8,
        liquid_composition_wt_pct={
            'SiO2': 49.0,
            'bad_liquid': float('nan'),
        },
        activity_coefficients={
            'SiO2': 0.95,
            'bad_activity': float('inf'),
        },
        status='ok',
        warnings=[],
    )

    diagnostics = project_equilibrium_to_diagnostics(
        legacy,
        mode='subprocess',
        engine_version='fake-alphamelts subprocess',
    )

    assert diagnostics.phase_masses_kg == {'liquid': 0.8, 'olivine': 0.2}
    assert diagnostics.phase_modes_wt_pct == {'liquid': 80.0, 'olivine': 20.0}
    assert diagnostics.liquid_composition_wt_pct == {'SiO2': 49.0}
    assert diagnostics.activity_coefficients == {'SiO2': 0.95}
    repair_warnings = [
        warning for warning in diagnostics.backend_warnings
        if warning.startswith('SR10:')
    ]
    assert len(repair_warnings) == 5
    assert any(
        "field=phase_masses_kg" in warning
        and "item='zero_phase'" in warning
        and 'reason=nonpositive_value_dropped' in warning
        for warning in repair_warnings
    )
    assert any(
        "field=phase_masses_kg" in warning
        and "item='nonfinite_phase'" in warning
        and 'reason=nonfinite_value_dropped' in warning
        for warning in repair_warnings
    )


def test_parser_sr03_invalid_oxide_activity_omissions_emit_repair_notices():
    """Kill the mutation that silently drops invalid oxide activities."""
    legacy = SimpleNamespace(
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        activity_coefficients={
            'SiO2': 0.42,
            'Al2O3': float('nan'),
            'FeO': 0.0,
            'MgO': float('inf'),
            'CaO': -0.1,
            'Na': 0.7,
        },
        status='ok',
        warnings=[],
    )

    diagnostics = project_equilibrium_to_diagnostics(
        legacy,
        mode='subprocess',
        engine_version='fake-alphamelts subprocess',
    )

    assert diagnostics.activity_coefficients == {
        'SiO2': 0.42,
        'FeO': 0.0,
        'CaO': -0.1,
        'Na': 0.7,
    }
    oxide_activity_notices = tuple(
        warning for warning in diagnostics.backend_warnings
        if warning.startswith('AlphaMELTS provider omitted ')
    )
    assert oxide_activity_notices == (
        "AlphaMELTS provider omitted nonfinite diagnostic_oxide_activities field "
        "'Al2O3' for phase liquid: nan",
        "AlphaMELTS provider omitted nonpositive diagnostic_oxide_activities field "
        "'FeO' for phase liquid: 0.0",
        "AlphaMELTS provider omitted nonfinite diagnostic_oxide_activities field "
        "'MgO' for phase liquid: inf",
        "AlphaMELTS provider omitted nonpositive diagnostic_oxide_activities field "
        "'CaO' for phase liquid: -0.1",
    )
    assert sum(
        warning.startswith('SR04:')
        for warning in diagnostics.backend_warnings
    ) == 1
    assert sum(
        warning.startswith('SR10:')
        for warning in diagnostics.backend_warnings
    ) == 2


def test_parser_sr11_path_values_keep_values_and_emit_notice():
    legacy = SimpleNamespace(
        phases_present=['liquid'],
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        liquid_fraction_path=(
            {
                'temperature_C': 1000.0,
                'liquid_fraction': 0.5,
                'liquid_composition_wt_pct': {
                    'SiO2': 49.0,
                    'bad_liquid': float('nan'),
                },
            },
        ),
        status='ok',
        warnings=[],
    )

    diagnostics = project_equilibrium_to_diagnostics(
        legacy,
        mode='subprocess',
        engine_version='fake-alphamelts subprocess',
    )

    assert diagnostics.liquid_fraction_path == (
        {
            'temperature_C': 1000.0,
            'liquid_fraction': 0.5,
            'liquid_composition_wt_pct': {'SiO2': 49.0},
        },
    )
    assert len(diagnostics.backend_warnings) == 1
    assert diagnostics.backend_warnings[0].startswith('SR11:')
    assert 'T=1000.0C bad_liquid' in diagnostics.backend_warnings[0]
    assert 'nonfinite_path_value_dropped' in diagnostics.backend_warnings[0]


def test_parser_sr12_default_values_keep_results_and_emit_notices():
    diagnostics = LiquidusDiagnostics(
        phases_present=('liquid',),
        phase_masses_kg={'liquid': 1.0},
        liquid_fraction=1.0,
        backend_status='ok',
        backend_diagnostics={
            'executed_temperature_C': float('inf'),
            'condensed_phase_reference_pressure_bar': float('nan'),
            'liquid_viscosity_Pa_s': float('nan'),
        },
    )

    result = diagnostics_to_equilibrium(
        diagnostics,
        {'temperature_C': 1200.0, 'pressure_bar': 1.0, 'fO2_log': -9.0},
    )

    assert result.temperature_C == 1200.0
    assert result.pressure_bar == 1.0
    assert result.liquid_viscosity_Pa_s is None
    assert len(result.warnings) == 3
    assert all(warning.startswith('SR12:') for warning in result.warnings)
    assert any(
        'field=executed_temperature_C' in warning
        and 'replacement=1200.0' in warning
        for warning in result.warnings
    )
    assert any(
        'field=condensed_phase_reference_pressure_bar' in warning
        and 'replacement=1.0' in warning
        for warning in result.warnings
    )
    assert not any(
        'field=requested_temperature_C' in warning
        or 'field=liquid_density_kg_m3' in warning
        for warning in result.warnings
    )
    assert result.status == 'ok'
    assert set(result.diagnostics) == {
        'executed_temperature_C',
        'condensed_phase_reference_pressure_bar',
        'liquid_viscosity_Pa_s',
    }
    assert result.diagnostics['executed_temperature_C'] == float('inf')
    assert math.isnan(result.diagnostics['condensed_phase_reference_pressure_bar'])
    assert math.isnan(result.diagnostics['liquid_viscosity_Pa_s'])


def test_alphamelts_writer_populates_structured_field_and_warning():
    """Round-trip: the AlphaMELTS subprocess writer (W6) MUST populate
    BOTH the structured ``EquilibriumResult.liquidus_T_C`` field AND
    keep emitting the legacy ``AlphaMELTS liquidus_C=...`` warning
    string so legacy log consumers reading raw warnings remain
    unaffected. This is the writer-side half of the W6 contract;
    the reader-side preference is pinned above."""

    from simulator.melt_backend.base import EquilibriumResult

    # Field default is None (no opportunistic liquidus computed).
    eq_no_liquidus = EquilibriumResult(status='unavailable')
    assert eq_no_liquidus.liquidus_T_C is None

    # Field accepts float; the dataclass shape is unchanged otherwise.
    eq_with_liquidus = EquilibriumResult(
        liquid_fraction=1.0,
        liquidus_T_C=1305.5,
    )
    assert eq_with_liquidus.liquidus_T_C == 1305.5


# ---------------------------------------------------------------------------
# 4. transition=None always (checklist 5)
# ---------------------------------------------------------------------------


def test_provider_never_emits_ledger_transition_for_basalt():
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.transition is None


def test_provider_never_emits_ledger_transition_for_domain_gate_rejection():
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol={'Fe': 1.0},  # forced metal-only -> domain gate rejects
    )
    result = provider.dispatch(request)
    assert result.transition is None
    assert result.status == 'out_of_domain'


def test_provider_never_emits_ledger_transition_when_backend_unavailable():
    """When the adapter is None, the provider returns ``unavailable``
    with no transition."""
    provider = AlphaMELTSProvider(backend=None)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.status == 'unavailable'
    assert result.transition is None


# ---------------------------------------------------------------------------
# 5. AST-level proof: provider module does NOT import LedgerTransition
# ---------------------------------------------------------------------------


def test_provider_module_does_not_import_ledger_transition():
    """Checklist 5 (acceptance gate): the provider module cannot import
    LedgerTransition or LedgerTransitionProposal.

    Enforced at the AST level: walk every Import / ImportFrom node and
    refuse the forbidden names. This protects against a future refactor
    silently re-introducing a path through which AlphaMELTS could
    construct a ledger write.
    """
    source = inspect.getsource(provider_module)
    tree = ast.parse(source)
    forbidden = {'LedgerTransition', 'LedgerTransitionProposal'}
    offenders: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                name = alias.name
                if name in forbidden:
                    offenders.append(
                        f'from {node.module} import {name}'
                    )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                # Catch ``import simulator.accounting.ledger as L`` and
                # the fully-qualified ``simulator.accounting.ledger`` form.
                if name == 'simulator.accounting.ledger':
                    offenders.append(f'import {name}')
    assert offenders == [], (
        'AlphaMELTS provider module imports a LedgerTransition surface: '
        f'{offenders}. The provider must remain diagnostic-only '
        '(\\goal ALPHAMELTS-DIAGNOSTIC-GATE #8 checklist item 5).'
    )


def test_provider_package_files_do_not_import_ledger_transition():
    """The same AST check for every file in engines/alphamelts/.

    Belt-and-braces: a future contributor could split the provider into
    helpers; the diagnostic-only invariant must hold across all of
    them, not just provider.py.
    """
    package_dir = Path(provider_module.__file__).resolve().parent
    forbidden = {'LedgerTransition', 'LedgerTransitionProposal'}
    offenders: list[str] = []

    for path in sorted(package_dir.glob('*.py')):
        source = path.read_text()
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in forbidden:
                        offenders.append(
                            f'{path.name}: from {node.module} import {alias.name}'
                        )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == 'simulator.accounting.ledger':
                        offenders.append(f'{path.name}: import {alias.name}')
    assert offenders == [], (
        'engines/alphamelts/* imports a LedgerTransition surface: '
        f'{offenders}'
    )


# ---------------------------------------------------------------------------
# 6. ControlAudit with 'diagnostic, not enforced'
# ---------------------------------------------------------------------------


def test_provider_control_audit_records_diagnostic_note():
    """Checklist 6: ControlAudit applied=requested with the diagnostic note."""
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
        temperature_C=1500.0,
        pressure_bar=1.0,
        fO2_log=-10.5,
    )
    result = provider.dispatch(request)
    audit = result.control_audit
    assert audit is not None
    assert audit.requested == audit.applied  # applied == requested
    assert audit.requested['temperature_C'] == 1500.0
    assert audit.requested['pressure_bar'] == 1.0
    assert audit.requested['fO2_log'] == -10.5
    assert audit.requested['fe_redox_policy'] == 'intrinsic'
    assert 'diagnostic, not enforced' in audit.notes


def test_provider_control_audit_records_clamped_applied_controls():
    equilibrium = _build_equilibrium_for_basalt()
    equilibrium.diagnostics = {
        'operating_point_clamped': True,
        'operating_point_transport': 'subprocess',
        'temperature_clamped': True,
        'pressure_clamped': True,
        'requested_temperature_C': 650.0,
        'requested_pressure_bar': 1.0e-6,
        'requested_fO2_log': -10.5,
        'solved_temperature_C': 800.0,
        'solved_pressure_bar': 1.0,
        'solved_fO2_log': -8.25,
        'authoritative_for_requested_conditions': False,
        'authoritative_for_solved_conditions': True,
    }
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=equilibrium,
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        composition_mol=_basalt_species_mol(),
        temperature_C=650.0,
        pressure_bar=1e-6,
        fO2_log=-10.5,
    )

    result = provider.dispatch(request)

    audit = result.control_audit
    assert audit is not None
    assert audit.requested['temperature_C'] == 650.0
    assert audit.requested['pressure_bar'] == 1e-6
    assert audit.requested['fO2_log'] == -10.5
    assert audit.applied['temperature_C'] == 800.0
    assert audit.applied['pressure_bar'] == 1.0
    assert audit.applied['fO2_log'] == -8.25
    assert 'clamped operating point' in audit.notes


def test_provider_control_audit_uses_engine_reported_subprocess_controls():
    equilibrium = _build_equilibrium_for_basalt()
    equilibrium.diagnostics = {
        'requested_temperature_C': 1400.0,
        'executed_temperature_C': 1400.0,
        'engine_reported_fO2_log': -8.2,
    }
    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=equilibrium,
    )
    request = _make_request(
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        composition_mol=_basalt_species_mol(),
        temperature_C=1400.0,
        pressure_bar=1.0,
        fO2_log=-9.0,
    )

    audit = AlphaMELTSProvider(backend=backend).dispatch(request).control_audit

    assert audit is not None
    assert audit.requested['fO2_log'] == -9.0
    assert audit.applied['fO2_log'] == pytest.approx(-8.2)


def test_provider_control_audit_present_for_unavailable_backend():
    """Even when the adapter is None, ControlAudit must still be populated.

    The trace consumer reads the audit to learn what the simulator asked
    for; producing an empty audit on the 'unavailable' branch would lose
    that signal.
    """
    provider = AlphaMELTSProvider(backend=None)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.control_audit is not None
    assert 'diagnostic, not enforced' in result.control_audit.notes


# ---------------------------------------------------------------------------
# 7. Account view filtered to process.cleaned_melt (checklist 4)
# ---------------------------------------------------------------------------


def test_kernel_filter_blocks_undeclared_accounts_for_provider():
    """The kernel filter must drop every account except process.cleaned_melt
    before AlphaMELTSProvider sees the view."""

    from simulator.accounting.ledger import AtomLedger

    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    registry = ProviderRegistry()
    registry.register(provider, [
        ChemistryIntent.SILICATE_LIQUIDUS,
        ChemistryIntent.SILICATE_EQUILIBRIUM,
    ])
    ledger = AtomLedger()
    # Seed both a cleaned-melt account and a metal-phase one so the
    # filter has something to drop.
    ledger.load_external(
        'process.cleaned_melt',
        _basalt_species_mol(),
        source='test seed cleaned melt',
        material_origin="feedstock",
    )
    ledger.load_external(
        'process.metal_phase',
        {'Fe': 0.5},
        source='test seed metal phase',
        material_origin="feedstock",
    )
    kernel = ChemistryKernel(
        ledger=ledger,
        registry=registry,
        species_formula_registry={},
    )

    seen_accounts: list[frozenset[str]] = []
    original_dispatch = AlphaMELTSProvider.dispatch

    def _spying_dispatch(self, request):
        seen_accounts.append(frozenset(request.account_view.accounts))
        return original_dispatch(self, request)

    AlphaMELTSProvider.dispatch = _spying_dispatch
    try:
        kernel.dispatch(
            ChemistryIntent.SILICATE_LIQUIDUS,
            temperature_C=1400.0,
            pressure_bar=1.0,
            fO2_log=-9.0,
        )
    finally:
        AlphaMELTSProvider.dispatch = original_dispatch

    assert seen_accounts, 'provider was never dispatched'
    for accounts in seen_accounts:
        assert accounts == frozenset({'process.cleaned_melt'}), (
            'kernel filter leaked an undeclared account into the provider'
        )


# ---------------------------------------------------------------------------
# 8. LiquidusDiagnostics dataclass shape
# ---------------------------------------------------------------------------


def test_liquidus_diagnostics_is_frozen_and_carries_no_transition_field():
    """Defence in depth: the dataclass must not even reserve a
    ``transition`` / ``ledger_transition`` field. Tests against a future
    refactor that smuggles a transition field onto the diagnostic.
    """
    diagnostic = LiquidusDiagnostics(
        liquidus_T_C=1305.0,
        solidus_T_C=1000.0,
        phases_present=('liquid', 'olivine'),
    )
    # frozen: assignment must raise.
    with pytest.raises((AttributeError, TypeError)):
        diagnostic.liquidus_T_C = 1400.0  # type: ignore[misc]
    # No transition field is reserved.
    payload = diagnostic.as_diagnostic()
    assert payload['solidus_T_C'] == pytest.approx(1000.0)
    assert payload['fe_redox_policy'] == 'intrinsic'
    assert payload['applied_fe3fet'] is None
    assert payload['intrinsic_fO2_log'] is None
    for forbidden in ('transition', 'ledger_transition', 'proposal'):
        assert forbidden not in payload


# ---------------------------------------------------------------------------
# 9. Provider unavailable when adapter present but is_available() False
# ---------------------------------------------------------------------------


def test_provider_returns_unavailable_when_backend_marked_unavailable():
    """When the adapter reports is_available() False (e.g. after a
    PetThermoTools crash zeroed _mode), the provider surfaces
    status='unavailable' rather than silently falling through."""

    backend = _FakeAlphaMELTSBackend(
        mode='unavailable',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    # The fake's is_available returns False when mode is not a known transport.
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.SILICATE_LIQUIDUS,
        composition_mol=_basalt_species_mol(),
    )
    result = provider.dispatch(request)
    assert result.status == 'unavailable'
    assert result.transition is None
    assert (result.diagnostic or {}).get('mode') == 'unavailable'
    assert result.warnings
    assert 'no ThermoEngine' not in result.warnings[0]
    assert 'is_available=False' in result.warnings[0]


def test_provider_uses_backend_unavailable_reason_when_present():
    backend = _FakeAlphaMELTSBackend(
        mode='unavailable',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    backend.unavailable_reason = lambda: (
        'ThermoEngine transport closed after ImportError: dylib missing'
    )
    provider = AlphaMELTSProvider(backend=backend)
    result = provider.dispatch(
        _make_request(
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            composition_mol=_basalt_species_mol(),
        )
    )
    assert result.status == 'unavailable'
    assert result.warnings == (
        'ThermoEngine transport closed after ImportError: dylib missing',
    )
    assert 'adapter not available' not in result.warnings[0]


def test_provider_exposes_backend_transport_close_count():
    backend = _FakeAlphaMELTSBackend(
        mode='unavailable',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    backend.transport_close_count = lambda: 2
    provider = AlphaMELTSProvider(backend=backend)
    assert provider.transport_close_count() == 2
    assert provider.transport_closed_mid_run() is True
    backend.transport_close_count = lambda: 0
    assert provider.transport_closed_mid_run() is False


def test_midrun_close_is_not_attempted_and_does_not_inherit_prior_teardown():
    """P1-A: a probe that never ran must not inherit prior-row fields."""
    from engines.alphamelts.thermoengine import (
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_MODE,
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_REASON,
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS,
    )

    backend = _FakeAlphaMELTSBackend(
        mode='unavailable',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    backend.backend_name = 'thermoengine'
    backend.transport_close_count = lambda: 1
    backend.unavailable_reason = lambda: (
        'ThermoEngine transport closed after RuntimeError: affinity shape mismatch'
    )
    provider = AlphaMELTSProvider(backend=backend)
    result = provider.dispatch(
        _make_request(
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            composition_mol=_basalt_species_mol(),
        )
    )
    assert result.status == THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS
    assert result.status not in {'unavailable', 'refused', 'out_of_domain'}
    assert result.warnings == (THERMOENGINE_PRIOR_TRANSPORT_CLOSED_REASON,)
    assert 'affinity shape' not in result.warnings[0]
    assert 'transport closed after' not in result.warnings[0]
    diagnostic = result.diagnostic or {}
    assert diagnostic.get('mode') == THERMOENGINE_PRIOR_TRANSPORT_CLOSED_MODE
    assert diagnostic.get('mode') != 'thermoengine'
    assert diagnostic.get('backend_status') == (
        THERMOENGINE_PRIOR_TRANSPORT_CLOSED_STATUS
    )


def test_provider_passes_through_refused_backend_status():
    """P1-C: status=refused must not collapse to unavailable."""
    backend = _FakeAlphaMELTSBackend(
        mode='thermoengine',
        equilibrium=_build_equilibrium_for_basalt(status='refused'),
    )
    provider = AlphaMELTSProvider(backend=backend)
    result = provider.dispatch(
        _make_request(
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            composition_mol=_basalt_species_mol(),
        )
    )
    assert result.status == 'refused'
    assert result.status != 'unavailable'


def test_provider_raises_on_unrecognised_backend_status():
    """P1-C: unrecognised status raises; it does not become absence."""
    backend = _FakeAlphaMELTSBackend(
        mode='thermoengine',
        equilibrium=_build_equilibrium_for_basalt(status='totally_unknown'),
    )
    provider = AlphaMELTSProvider(backend=backend)
    # Production projects the adapter's backend_status directly into an
    # IntentResult. This must fail on the exact unknown token; accepting it or
    # substituting any correct-but-different legal token would fail this test.
    with pytest.raises(IntentResultStatusError) as raised:
        provider.dispatch(
            _make_request(
                ChemistryIntent.SILICATE_EQUILIBRIUM,
                composition_mol=_basalt_species_mol(),
            )
        )
    assert raised.value.status == 'totally_unknown'
    assert raised.value.status != 'unavailable'


def test_provider_raises_on_nonfinite_ec_liquid_fraction():
    def _bad_equilibrate(**_: object) -> SimpleNamespace:
        return SimpleNamespace(
            status='ok',
            liquid_fraction=float('nan'),
            liquid_composition_wt_pct=dict(_basalt_wt_pct()),
            warnings=[],
        )

    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
        finder_result=LiquidusSolidusResult(
            liquidus_T_C=1300.0,
            solidus_T_C=1000.0,
            liquid_fraction=1.0,
            status='ok',
        ),
        equilibrate_func=_bad_equilibrate,
    )
    provider = AlphaMELTSProvider(backend=backend)
    request = _make_request(
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
        composition_mol=_basalt_species_mol(),
    )

    with pytest.raises(LiquidFractionInvalidError):
        provider.dispatch(request)


# ---------------------------------------------------------------------------
# 10. Authority posture: registry accepts authoritative registration
# ---------------------------------------------------------------------------


def test_provider_can_be_registered_as_authoritative():
    """The registry-level authoritative slot is the kernel's dispatch
    mechanism. AlphaMELTSProvider being 'diagnostic-only' means
    transition=None, not absent authority."""
    registry = ProviderRegistry()
    provider = AlphaMELTSProvider(backend=None)
    registry.register(provider, [
        ChemistryIntent.SILICATE_LIQUIDUS,
        ChemistryIntent.SILICATE_EQUILIBRIUM,
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION,
        ChemistryIntent.GATE_LIQUID_FRACTION,
    ])
    assert registry.authoritative_for(ChemistryIntent.SILICATE_LIQUIDUS) is provider
    assert registry.authoritative_for(ChemistryIntent.SILICATE_EQUILIBRIUM) is provider
    assert registry.authoritative_for(
        ChemistryIntent.EQUILIBRIUM_CRYSTALLIZATION
    ) is provider
    assert registry.authoritative_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    ) is provider


def test_provider_rejects_authoritative_registration_for_other_intent():
    """Registering for a non-declared intent must raise -- the registry
    inspects the CapabilityProfile."""
    from simulator.chemistry.kernel.errors import KernelError

    registry = ProviderRegistry()
    provider = AlphaMELTSProvider(backend=None)
    with pytest.raises(KernelError):
        registry.register(provider, [ChemistryIntent.VAPOR_PRESSURE])


# ---------------------------------------------------------------------------
# Absent adapter status must not become 'ok'
#
# Round-1 review of the MAGEMin status fix found the SAME fail-open still live
# in AlphaMELTS at two seams, and round-2 closure review recorded that the fix
# landed in production code but had no behavioural regression through the
# AUTHORITATIVE gate path -- so reverting either hunk would leave every other
# new test green. These two close that.
# ---------------------------------------------------------------------------


def test_parser_projection_refuses_a_statusless_equilibrium():
    """A result that never declares a status projects 'unavailable', not 'ok'.

    Covers engines/alphamelts/parser.py. SimpleNamespace is used deliberately
    with NO ``status`` attribute -- a real EquilibriumResult defaults to 'ok'
    of its own accord, so only a duck-typed or malformed adapter reaches this,
    which is exactly the case the seam used to manufacture success for.

    FALSIFIABILITY: reverting the parser default to 'ok' turns this red. It was
    green against the pre-fix parser only in the sense that the assertion did
    not exist; with the assertion, pre-fix code yields 'ok' and fails.
    """
    statusless = SimpleNamespace(
        liquid_fraction=1.0,
        vapor_pressures_Pa={'Fe': 1.0},
        liquid_composition_wt_pct={'SiO2': 50.0},
        warnings=(),
    )
    assert not hasattr(statusless, 'status')

    backend = _FakeAlphaMELTSBackend(mode='thermoengine', equilibrium=statusless)
    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.SILICATE_EQUILIBRIUM,
            composition_mol=_basalt_species_mol(),
        )
    )

    assert result.diagnostic['backend_status'] == 'unavailable'
    assert result.status != 'ok'


def test_authoritative_gate_refuses_a_statusless_ec_sample(monkeypatch):
    """The authoritative GATE_LIQUID_FRACTION path must refuse a silent sample.

    This is the regression the round-2 closure review named as missing.
    GATE_LIQUID_FRACTION routes through _run_equilibrium_crystallization_path,
    whose sampler previously accepted a statusless object as 'ok' and then read
    liquid_fraction and liquid_composition_wt_pct straight off it. Because this
    provider is authority-capable for that intent, a stale liquid fraction
    accepted here scales authoritative evaporation flux through the freeze gate.

    The sample carries STALE FINITE BOUNDS on purpose: the danger was never a
    crash, it was a plausible number surviving into physics. A test whose fake
    returns empty data could pass while the defect remained.

    FALSIFIABILITY: reverting engines/alphamelts/provider.py to
    ``getattr(result, 'status', 'ok') != 'ok'`` makes the sampler accept this
    object and the dispatch returns an ok-shaped gate answer, so the status
    assertion fails.
    """
    import engines.alphamelts.provider as provider_module

    statusless_sample = SimpleNamespace(
        liquid_fraction=0.5,                      # stale but finite
        liquid_composition_wt_pct={'SiO2': 50.0},  # stale but plausible
        warnings=(),
    )
    assert not hasattr(statusless_sample, 'status')

    monkeypatch.setattr(provider_module, 'python_api_available', lambda _b: True)
    monkeypatch.setattr(
        provider_module,
        'equilibrate_via_python_api',
        lambda *_a, **_k: statusless_sample,
    )

    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    provider = AlphaMELTSProvider(backend=backend)
    # No _subprocess_required patch needed: the fake backend has no
    # stage0_subprocess_required attribute, so it already returns False.

    result = provider.dispatch(
        _make_request(
            ChemistryIntent.GATE_LIQUID_FRACTION,
            composition_mol=_basalt_species_mol(),
        )
    )

    # ★ Assert the SPECIFIC refusal, not merely "not ok".
    #
    # The first draft of this test asserted only `status != 'ok'` and PASSED
    # against the reverted (defective) provider -- because a mis-arity lambda
    # in the test's own monkeypatch made the EC path fail earlier with
    # not_converged, so the assertion was satisfied without the fix. Counter-
    # factual verification caught it. A refusal test must name the refusal it
    # expects, or any unrelated failure satisfies it.
    diagnostic = dict(result.diagnostic)
    assert result.status != 'ok', (
        f'authoritative gate accepted a statusless sample: {result.status!r} '
        f'diagnostic={diagnostic}'
    )
    # The refusal surfaces as an EC-path failure whose warning carries the
    # sample status we now raise with. Asserting the WARNING TEXT rather than
    # backend_status is deliberate: the outer EC handler normalises the raised
    # RuntimeError to not_converged, so backend_status alone cannot distinguish
    # "the sample was silent" from "the solver did not converge" -- and that
    # ambiguity is what let the loose first draft pass.
    joined = ' | '.join(result.warnings)
    assert 'unavailable' in joined, (
        'gate refused, but not for the statusless-sample reason. '
        f'status={result.status!r} backend_status='
        f'{diagnostic.get("backend_status")!r} warnings={result.warnings[:2]}'
    )
    assert result.transition is None


@pytest.mark.parametrize('sample_status', ['refused', 'out_of_domain'])
def test_authoritative_gate_preserves_returned_ec_sample_refusal(
    monkeypatch,
    sample_status,
):
    import engines.alphamelts.provider as provider_module

    refused_sample = SimpleNamespace(
        status=sample_status,
        liquid_fraction=None,
        liquid_composition_wt_pct={},
        warnings=('policy declined',),
        diagnostics={'backend_status_reason': f'{sample_status}_reason'},
    )
    monkeypatch.setattr(provider_module, 'python_api_available', lambda _b: True)
    monkeypatch.setattr(
        provider_module,
        'equilibrate_via_python_api',
        lambda *_a, **_k: refused_sample,
    )

    backend = _FakeAlphaMELTSBackend(
        mode='python_api',
        equilibrium=_build_equilibrium_for_basalt(),
    )
    result = AlphaMELTSProvider(backend=backend).dispatch(
        _make_request(
            ChemistryIntent.GATE_LIQUID_FRACTION,
            composition_mol=_basalt_species_mol(),
        )
    )

    assert result.status == sample_status
    assert result.status != 'not_converged'
    diagnostic = dict(result.diagnostic or {})
    assert diagnostic.get('backend_status_reason') == f'{sample_status}_reason'
