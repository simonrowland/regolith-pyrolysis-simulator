"""Tests for the BuiltinEvaporationFluxProvider -- second intent flip of
\\goal BUILTIN-ENGINE-EXTRACTION (#7).

Covers:

* Capability profile: provider declares only ``EVAPORATION_FLUX`` and
  ``process.cleaned_melt``; authoritative for the intent.
* Unit: provider's Hertz-Knudsen-Langmuir math matches the legacy
  per-species flux loop for a known composition + T + vapor pressure
  payload.
* Account filter: kernel filter scopes the provider's view to
  ``process.cleaned_melt`` only (defence in depth).
* Shadow parity: across a multi-step simulation run on lunar + Mars +
  asteroid feedstocks, the kernel dispatch agrees with the standalone
  series-resistance reference species by species within 1e-9 kg/hr
  (relative + absolute floor).
* Diagnostic only: ``transition`` is always ``None`` -- EVAPORATION_FLUX
  owns no ledger mutation (that belongs to EVAPORATION_TRANSITION, not
  yet migrated).
* Below 400 K: provider returns empty flux dict.
* Ground truth: pure-Si HKL mass flux matches the Safarian & Engh
  alpha=1 branch cited in vapor_pressures.yaml, not the parity helper.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from engines.builtin.evaporation_flux import (
    BuiltinEvaporationFluxProvider,
    _series_pressure_provenance_diagnostic,
    _series_resistance_evaporation_flux_kg_m2_s,
)
from simulator.chemistry.kernel import (
    ChemistryIntent,
    IntentRequest,
)
from simulator.account_ids import SPENT_REDUCTANT_RESIDUE_ACCOUNT
from simulator.accounting import AccountingError
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.condensation import GAS_CONSTANT_J_MOL_K, alpha_s
from simulator.core import PyrolysisSimulator
from simulator.evaporation import (
    EvaporationFluxRefusal,
    _legacy_evaporation_shadow_pressure_map,
    _load_evaporation_alpha_by_species,
    _pre_rg_effective_pressure_source,
    refuse_viscous_p_bulk_out_of_domain,
    viscous_p_bulk_out_of_domain_diagnostic,
)
from simulator.state import (
    MOLAR_MASS,
    CampaignPhase,
    DecisionType,
)
from tests.chemistry.conftest import _build_sim


# shadow-parity simulation runs clip/fail under xdist coscheduling.
pytestmark = [pytest.mark.serial]

_FLUX_TOLERANCE_REL = 1e-9
_FLUX_TOLERANCE_ABS_KG_HR = 1e-9


@pytest.mark.parametrize("spec", [0.3, {"form": "scalar", "value": 0.3}])
def test_declared_alpha_without_authority_does_not_claim_measurement(spec):
    from engines.builtin.evaporation_flux import publisher_effective_alpha

    decision = publisher_effective_alpha(
        "Na", 1723.15, {"Na": spec},
        allow_unmeasured_alpha_fallback=True,
        unmeasured_alpha_fallback_species_allowlist=None,
    )
    assert decision.alpha == 0.3
    assert decision.policy_emits() is True
    assert decision.evaluation["authority_status"] == "unavailable"


def _series_resistance_reference_flux(
    sim: PyrolysisSimulator,
    vapor_pressures_Pa: dict,
) -> dict:
    """Re-invoke the publisher law using the surface owner's pressure map.

    NOTE (2026-06-29 review): this calls the SAME production helper
    ``_series_resistance_evaporation_flux_kg_m2_s`` (below), so the parity tests
    that consume it validate CALLER WIRING -- that ``_calculate_evaporation``
    feeds the helper the right per-species args and reproduces its result -- NOT
    that the series-resistance MATH is independently correct. The math's
    first-principles properties (free-molecular limit, alpha_eff<=alpha_i,
    double-count guard, stir saturation, and vacuum gas-film limit) are pinned
    independently in ``tests/chemistry/test_evaporation_series_resistance_flux.py``.
    """

    # d-376 amendment 1 closes the persisted mass-action pressures before
    # publishing flux. Re-enter the same physics owner for the reference
    # path so this caller-wiring check compares like pressure vectors; the
    # surface root itself has separate pins.
    context = getattr(sim, "_langmuir_flux_closure_context", None)
    if isinstance(context, dict) and context.get("root_closed"):
        surface = sim._reclose_langmuir_pressures(
            context.get("film_partials_Pa", {})
        )
        if surface is not None and surface.applied:
            vapor_pressures_Pa = dict(surface.pressures_Pa)

    T_K = sim.melt.temperature_C + 273.15
    flux: dict[str, float] = {}
    if T_K < 400 or not vapor_pressures_Pa:
        return flux

    alpha_by_species = _load_evaporation_alpha_by_species(
        sim.vapor_pressures
    )
    metals_data = sim.vapor_pressures.get('metals', {}) or {}
    oxide_vapors_data = sim.vapor_pressures.get('oxide_vapors', {}) or {}
    for species, P_eq_Pa in vapor_pressures_Pa.items():
        if P_eq_Pa <= 0:
            continue

        sp_data = metals_data.get(species, {})
        if not sp_data:
            sp_data = oxide_vapors_data.get(species, {})

        M_g_mol = sp_data.get('molar_mass_g_mol')
        if M_g_mol is None:
            M_g_mol = MOLAR_MASS.get(species)
        assert M_g_mol is not None, species
        M_kg_mol = M_g_mol / 1000.0
        stoich = sim._evaporation_stoich(species, sp_data)
        alpha = alpha_s(
            species,
            T_K,
            {
                "coefficient_spec": alpha_by_species.get(species, 1.0),
                "allow_unmeasured_alpha_fallback": True,
            },
        )
        kernel_config = dict(sim.setpoints.get("chemistry_kernel", {}) or {})
        series_config = dict(
            kernel_config.get("evaporation_series_resistance", {}) or {}
        )
        gas_resistance_enabled = bool(
            series_config.get("gas_resistance_enabled", True)
        )
        P_ambient_Pa = (
            sim._evaporation_bulk_partial_pressure_pa(species)
            if gas_resistance_enabled
            else 0.0
        )
        carrier_resolver = getattr(sim, "_resolve_condensation_carrier_gas", None)
        carrier_gas = carrier_resolver() if callable(carrier_resolver) else "N2"
        J_kg_s_m2 = _series_resistance_evaporation_flux_kg_m2_s(
            species=species,
            P_eq_pa=P_eq_Pa,
            P_bulk_pa=P_ambient_Pa,
            T_surface_K=T_K,
            molar_mass_kg_mol=M_kg_mol,
            alpha_i=alpha,
            pipe_diameter_m=float(getattr(sim.overhead_model, "pipe_diameter_m", 0.12)),
            overhead_pressure_pa=float(getattr(sim.overhead, "pressure_mbar", 0.0) or 0.0) * 100.0,
            axial_stir_factor=sim.melt.stir_state.axial,
            radial_stir_factor=sim.melt.stir_state.radial,
            carrier_gas=carrier_gas,
            T_gas_K=float(getattr(sim.overhead, "headspace_temperature_K", 0.0) or T_K),
            melt_resistance_enabled=bool(
                series_config.get("melt_resistance_enabled", False)
            ),
            melt_surface_renewal_base_kg_s_m2_pa=float(
                series_config.get("melt_surface_renewal_base_kg_s_m2_pa", 0.0)
            ),
            melt_surface_renewal_source=str(
                series_config.get(
                    "melt_surface_renewal_source",
                    "disabled:missing-species-state-dependent-melt-transfer-inputs",
                )
            ),
            gas_resistance_enabled=gas_resistance_enabled,
        ).flux_kg_s_m2
        if J_kg_s_m2 <= 0:
            continue
        rate_kg_hr = (
            J_kg_s_m2
            * sim.melt.melt_surface_area_m2
            * 3600.0
        )
        if rate_kg_hr > 1e-12:
            flux[species] = rate_kg_hr
    return flux


# ---------------------------------------------------------------------------
# 1. Capability profile
# ---------------------------------------------------------------------------


@pytest.mark.xdist_group("serial")
def test_provider_declares_only_evaporation_flux_intent():
    provider = BuiltinEvaporationFluxProvider()
    profile = provider.capability_profile()

    assert profile.intents == frozenset({ChemistryIntent.EVAPORATION_FLUX})
    assert profile.is_authoritative_for == frozenset(
        {ChemistryIntent.EVAPORATION_FLUX}
    )
    for intent in ChemistryIntent:
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            assert profile.is_authoritative(intent)
        else:
            assert not profile.is_authoritative(intent)


@pytest.mark.xdist_group("serial")
def test_provider_declares_only_cleaned_melt_account():
    provider = BuiltinEvaporationFluxProvider()
    profile = provider.capability_profile()
    assert profile.declared_accounts == frozenset({"process.cleaned_melt"})


# ---------------------------------------------------------------------------
# 2. Kernel filter scopes the account view
# ---------------------------------------------------------------------------


@pytest.mark.xdist_group("serial")
def test_kernel_filters_provider_to_cleaned_melt_only(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Even when other accounts hold material, the provider must see only
    ``process.cleaned_melt`` -- the kernel account filter is the
    enforcer."""

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.atom_ledger.load_external(
        "process.metal_phase", {"Fe": 0.5}, source="test seed",
        material_origin="feedstock",
    )

    seen_accounts: list[frozenset[str]] = []
    original_dispatch = BuiltinEvaporationFluxProvider.dispatch

    def _spying_dispatch(self, request):
        seen_accounts.append(frozenset(request.account_view.accounts))
        return original_dispatch(self, request)

    BuiltinEvaporationFluxProvider.dispatch = _spying_dispatch
    try:
        sim._chem_kernel.dispatch(
            ChemistryIntent.EVAPORATION_FLUX,
            temperature_C=1400.0,
            pressure_bar=1e-6,
            control_inputs={
                'overhead_pressure_pa': 0.0,
                'vapour_batch_flux_pressures_Pa': {},
                'overhead_partials_Pa': {},
                'molar_mass_kg_mol': {},
                'stoich_by_species': {},
                'available_oxide_kg': {},
                'melt_surface_area_m2': 0.2,
                'stir_factor': 6.0,
                'alpha': {},
            },
        )
    finally:
        BuiltinEvaporationFluxProvider.dispatch = original_dispatch

    assert seen_accounts, "provider was never dispatched"
    for accounts in seen_accounts:
        assert accounts == frozenset({"process.cleaned_melt"}), (
            "kernel filter leaked an undeclared account into the provider"
        )


# ---------------------------------------------------------------------------
# 3. Provider returns transition=None (EVAPORATION_FLUX is diagnostic)
# ---------------------------------------------------------------------------


@pytest.mark.xdist_group("serial")
def test_provider_emits_no_ledger_transition():
    """EVAPORATION_FLUX owns no ledger mutation -- the atom-conserving
    debit/credit step belongs to EVAPORATION_TRANSITION (not yet
    migrated). The provider must always leave the result transition
    None."""

    provider = BuiltinEvaporationFluxProvider()
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"SiO2": 10.0, "FeO": 1.0}},
        species_formula_registry={},
    )
    request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={
            'overhead_pressure_pa': 0.0,
            'vapour_batch_flux_pressures_Pa': {'Na': 100.0},
            'overhead_partials_Pa': {},
            'molar_mass_kg_mol': {'Na': 0.023},
            'stoich_by_species': {
                'Na': {
                    'parent_oxide': 'Na2O',
                    'oxide_per_product_kg': 1.347,
                    'O2_per_product_kg': 0.347,
                },
            },
            'available_oxide_kg': {'Na': 10.0},
            'melt_surface_area_m2': 0.2,
            'stir_factor': 6.0,
            'alpha': 0.5,
        },
    )
    result = provider.dispatch(request)
    assert result.transition is None


@pytest.mark.xdist_group("serial")
def test_evaporation_caller_counts_cro2_mn_alpha_fallback_engagement(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.temperature_C = 1500.0
    sim._dispatch_only = lambda intent, *, control_inputs, redox_state=None: SimpleNamespace(
        status="ok",
        diagnostic={
            "evaporation_flux_kg_hr": {},
            "unmeasured_alpha_fallback_species": ["CrO2", "Mn"],
        },
    )
    # t-383: Na standard_reaction_term refuses pre-RG eligibility without
    # NaO0.5 activity evidence. This counter test only needs a flux-eligible
    # seam claim so the mocked EVAPORATION_FLUX path can record alpha fallbacks.
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa={"Fe": 1.0},
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
    )

    sim._calculate_evaporation(equilibrium)

    summary = sim._degraded_path_engagement_summary()
    assert summary["unmeasured_alpha_evaporation_fallback"]["total_count"] == 2


@pytest.mark.xdist_group("serial")
def test_k_at_1650c_drives_flux_with_extrapolation_status(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    setpoints_data = dict(setpoints_data)
    kernel_config = dict(setpoints_data.get("chemistry_kernel", {}) or {})
    series_config = dict(
        kernel_config.get("evaporation_series_resistance", {}) or {}
    )
    series_config["gas_resistance_enabled"] = False
    kernel_config["evaporation_series_resistance"] = series_config
    setpoints_data["chemistry_kernel"] = kernel_config
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.temperature_C = 1650.0

    equilibrium = sim._get_equilibrium()
    effective_source = _pre_rg_effective_pressure_source(
        sim.vapor_pressures, equilibrium
    )
    flux = sim._calculate_evaporation(equilibrium)

    assert flux.species_kg_hr.get("K", 0.0) > 0.0
    answer = sim._last_vapour_batch.channel("K")
    continuation_pa = answer.pressure.pa
    seam_pa = effective_source.pressure_pa("K")
    assert seam_pa is not None and seam_pa > 0.0
    assert seam_pa != pytest.approx(continuation_pa, rel=1.0e-6)
    assert answer.extra.get("out_of_range") is True
    assert answer.verdict_status == "status_bearing_non_authoritative"
    assert answer.certification_ceiling == "never"
    carrier_authority = flux.carrier_authority_by_species["K"]
    assert carrier_authority["validation_status"] == answer.validation_status
    assert carrier_authority["verdict_status"] == answer.verdict_status
    assert carrier_authority["certification_ceiling"] == answer.certification_ceiling
    assert carrier_authority["is_refused"] is False
    smoothed = sim._apply_analytic_evaporation_depletion(flux)
    assert smoothed.carrier_authority_by_species == (
        flux.carrier_authority_by_species
    )
    overlay = sim._last_vapour_batch_flux_overlay
    assert overlay["selected_runtime_pa_by_species"]["K"] == pytest.approx(
        seam_pa, rel=0.0, abs=0.0
    )
    assert (
        overlay["selected_pressure_source_by_species"]["K"]
        == effective_source.source_id
    )
    assert "K" in overlay["extrapolated_flux_species"]
    assert "K" not in overlay["catalog_continuation_flux_species"]
    expected_flux = _series_resistance_reference_flux(
        sim,
        {"K": seam_pa},
    )
    assert flux.species_kg_hr["K"] == pytest.approx(expected_flux["K"])
    degraded = sim._degraded_path_engagement_summary()
    assert degraded["vapour_pressure_extrapolation"]["total_count"] >= 1


@pytest.mark.xdist_group("serial")
def test_legacy_fallback_allowlist_cannot_suppress_upper_bound():
    for allowlist in (["Na"], ["CrO2", "Mn"]):
        result = _w3_result_with_controls(
            1.0, alpha={},
            allow_unmeasured_alpha_fallback=True,
            unmeasured_alpha_fallback_species=allowlist,
        )
        assert result.status == "ok"
        assert result.diagnostic["evaporation_flux_kg_hr"]["Na"] > 0.0
        assert result.diagnostic["unmeasured_alpha_fallback_species"] == ["Na"]
        assert result.diagnostic["alpha_authority_status_by_species"]["Na"] == "analytical_upper_bound"
        assert any("upper bound" in warning for warning in result.warnings)


@pytest.mark.xdist_group("serial")
def test_provider_attaches_numerator_provenance_and_resistance_shares():
    provider = BuiltinEvaporationFluxProvider()
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"Na2O": 10.0}},
        species_formula_registry={},
    )
    request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={
            'overhead_pressure_pa': 0.0,
            'vapour_batch_flux_pressures_Pa': {'Na': 20.0},
            'vapor_pressures_source': {
                'Na': 'builtin_authoritative:backsolved_vaporock_curve_fit',
            },
            'vapor_pressure_numerator_provenance': {
                'Na': {
                    'pressure_kind': 'effective_equilibrium',
                    'P_reference_Antoine_Pa': 200.0,
                    'P_eq_Pa': 20.0,
                    'pO2_bar': 1e-9,
                    'activity_factor': 0.1,
                    'source_label': (
                        'builtin_authoritative:'
                        'backsolved_vaporock_curve_fit'
                    ),
                },
            },
            'overhead_partials_Pa': {'Na': 2.0},
            'molar_mass_kg_mol': {'Na': 0.02298976928},
            'stoich_by_species': {
                'Na': {
                    'parent_oxide': 'Na2O',
                    'oxide_per_product_kg': 1.347,
                    'O2_per_product_kg': 0.347,
                },
            },
            'available_oxide_kg': {'Na': 10.0},
            'melt_surface_area_m2': 1.0,
            'stir_factor': {'axial': 3.0, 'radial': 2.0},
            'alpha': {'Na': 0.13},
            'pO2_bar': 1e-9,
        },
    )

    result = provider.dispatch(request)

    diagnostic = result.diagnostic['evaporation_series_resistance']['Na']
    assert diagnostic['pressure_kind'] == 'effective_equilibrium'
    assert diagnostic['P_reference_Antoine_Pa'] == pytest.approx(200.0)
    assert diagnostic['P_eq_Pa'] == pytest.approx(20.0)
    assert diagnostic['P_bulk_Pa'] == pytest.approx(2.0)
    assert diagnostic['pO2_bar'] == pytest.approx(1e-9)
    assert diagnostic['activity_factor'] == pytest.approx(0.1)
    assert diagnostic['source_label'] == (
        'builtin_authoritative:backsolved_vaporock_curve_fit'
    )
    share_sum = (
        diagnostic['R_interface_fraction']
        + diagnostic['R_gas_fraction']
        + diagnostic['R_melt_fraction']
    )
    assert share_sum == pytest.approx(1.0, rel=1e-12)
    assert diagnostic['limiting_resistance_label'] in {'interface', 'gas', 'melt'}
    assert diagnostic['alpha_eff'] == diagnostic['alpha_effective']
    assert diagnostic['Kn'] == diagnostic['knudsen_number']


@pytest.mark.xdist_group("serial")
def test_gas_rail_provenance_does_not_fabricate_antoine_reference():
    diagnostic = _series_pressure_provenance_diagnostic(
        species="K",
        P_eq_Pa=12.0,
        P_bulk_Pa=2.0,
        pressure_provenance_by_species={
            "K": {
                "pressure_kind": "effective_equilibrium",
                "pressure_rail": "gas_fugacity",
                "P_eq_Pa": 12.0,
                "source_label": "builtin_authoritative:gas_standard_fugacity",
            }
        },
        vapor_pressure_sources={},
        vapor_pressure_activities={},
        pO2_bar=1e-9,
    )

    assert diagnostic["P_eq_Pa"] == pytest.approx(12.0)
    assert "P_reference_Antoine_Pa" not in diagnostic


@pytest.mark.xdist_group("serial")
def test_evaporation_aux_fails_loud_without_molar_mass_metadata(
    feedstocks_data, setpoints_data
):
    vapor_pressure_data = {
        "metals": {
            "Mystery": {
                "parent_oxide": "FeO",
                "stoich_oxide_per_vapor": 1.0,
                "stoich_O2_per_vapor": 0.0,
            },
        },
        "oxide_vapors": {},
    }
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )

    with pytest.raises(AccountingError, match="Mystery.*molar_mass_g_mol"):
        sim._build_evaporation_aux_maps({"Mystery": 1.0})


@pytest.mark.xdist_group("serial")
def test_evaporation_aux_validation_surfaces_the_accounting_error(
    feedstocks_data, setpoints_data
):
    """A missing-metadata AccountingError must PROPAGATE, not be re-typed.

    An earlier revision converted it here to
    EvaporationFluxRefusal('invalid_evaporation_auxiliary_inputs') so the run
    executor would recognise a typed physics refusal. That discarded the
    specific, actionable message and broke three tests in other files,
    including one named test_vapor_species_without_parent_oxide_fails_before_flux
    whose whole subject is this ordering.

    The concern behind that change is real and unfixed: AccountingError is
    absent from run_executor._ALL_TYPED_PHYSICS_REFUSALS. The repair belongs in
    that registry, not at this call site -- a local re-type cannot know which
    distant contracts depend on the original type. Tracked in t-728.
    """

    vapor_pressure_data = {
        "metals": {
            "Mystery": {
                "parent_oxide": "FeO",
                "stoich_oxide_per_vapor": 1.0,
                "stoich_O2_per_vapor": 0.0,
            },
        },
        "oxide_vapors": {},
    }
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )

    with pytest.raises(AccountingError) as exc_info:
        sim._evaporation_flux_control_inputs(
            SimpleNamespace(vapor_pressures_Pa={}),
            overhead_partials_Pa={},
            vapour_batch_flux_pressures_Pa={"Mystery": 1.0},
        )

    # The message must name the species and the missing metadata: that
    # specificity is what a generic transport reason threw away.
    message = str(exc_info.value)
    assert "Mystery" in message, message
    assert "molar_mass_g_mol" in message or "parent_oxide" in message, message


def test_true_vacuum_is_in_domain_not_invalid_input():
    """Kn = +inf is the free-molecular limit, not a bad number.

    Kn = lambda / L, so Kn -> +inf means the mean free path dwarfs the pipe:
    true vacuum. That is the lunar baseline this project exists to model, and
    the diagnostic must return None (in-domain) rather than refusing.

    This test exists because the regression actually happened: a fix for a real
    NaN fail-open widened its guard from `math.isnan(kn)` to
    `not math.isfinite(kn)`, sweeping +inf in with NaN. Both are "non-finite"
    to float() and only one of them is missing information. Three C7 transport
    tests caught it only once five module patches were run together.
    """

    kwargs = {
        "overhead_pressure_pa": 100.0,
        "pipe_diameter_m": 0.12,
        "gas_temperature_K": 1873.15,
    }

    assert viscous_p_bulk_out_of_domain_diagnostic(
        knudsen_number=math.inf, **kwargs
    ) is None
    # and it must not raise through the refusal wrapper either
    refuse_viscous_p_bulk_out_of_domain(knudsen_number=math.inf, **kwargs)

    # A large finite Kn is the same free-molecular branch; inf must not be
    # special-cased into a different verdict from its own limit.
    assert viscous_p_bulk_out_of_domain_diagnostic(
        knudsen_number=1.0e6, **kwargs
    ) is None


@pytest.mark.parametrize("knudsen_number", [-1.0, 0.0, math.nan])
def test_invalid_knudsen_number_refuses_at_nonzero_overhead(knudsen_number):
    """NaN and non-positive Kn are invalid input and must refuse.

    math.inf is deliberately NOT in this list. See the companion test below:
    Kn = +inf is true vacuum, a determined physical state, and an earlier
    revision of this parametrisation included it -- which made the module
    refuse to compute in the regime the whole simulator is built to model.
    """

    kwargs = {
        "knudsen_number": knudsen_number,
        "overhead_pressure_pa": 100.0,
        "pipe_diameter_m": 0.12,
        "gas_temperature_K": 1873.15,
    }

    diagnostic = viscous_p_bulk_out_of_domain_diagnostic(**kwargs)

    assert diagnostic is not None
    assert diagnostic["reason"] == "invalid_knudsen_number"
    assert diagnostic["ledger_yields_authorized"] is False
    assert diagnostic["evaporation_flux_status"] == "not_evaluated"
    with pytest.raises(EvaporationFluxRefusal) as exc_info:
        refuse_viscous_p_bulk_out_of_domain(**kwargs)
    assert exc_info.value.reason == "invalid_knudsen_number"


def test_true_vacuum_accepts_infinite_knudsen_limit():
    diagnostic = viscous_p_bulk_out_of_domain_diagnostic(
        knudsen_number=math.inf,
        overhead_pressure_pa=0.0,
        pipe_diameter_m=0.12,
        gas_temperature_K=1873.15,
    )

    assert diagnostic is None


@pytest.mark.xdist_group("serial")
def test_evaporation_aux_uses_atom_ledger_for_parent_oxide_availability(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )

    _, _, available_oxide_kg = sim._build_evaporation_aux_maps({"Na": 1.0})

    assert available_oxide_kg["Na"] == pytest.approx(
        sim.atom_ledger.kg_by_account("process.cleaned_melt")["Na2O"]
    )


@pytest.mark.xdist_group("serial")
def test_evaporation_aux_excludes_spent_residue_from_debit_availability(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.atom_ledger.load_external(
        "process.raw_feedstock",
        {"Na2O": 0.375},
        source="evaporation parity regression seed",
        material_origin="feedstock",
    )
    sim.atom_ledger.move(
        "evaporation_parity_cleaned_melt_seed",
        "process.raw_feedstock",
        "process.cleaned_melt",
        {"Na2O": 0.25},
        reason="evaporation parity regression seed",
    )
    sim.atom_ledger.move(
        "evaporation_parity_spent_residue_seed",
        "process.raw_feedstock",
        SPENT_REDUCTANT_RESIDUE_ACCOUNT,
        {"Na2O": 0.125},
        reason="evaporation parity regression seed",
    )
    sim._project_cleaned_melt_from_atom_ledger()

    _, _, available_oxide_kg = sim._build_evaporation_aux_maps({"Na": 1.0})
    cleaned_melt_na2o_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    )["Na2O"]
    spent_residue_na2o_kg = sim.atom_ledger.kg_by_account(
        SPENT_REDUCTANT_RESIDUE_ACCOUNT
    )["Na2O"]

    assert available_oxide_kg["Na"] == pytest.approx(cleaned_melt_na2o_kg)
    assert sim.melt.composition_kg["Na2O"] == pytest.approx(
        cleaned_melt_na2o_kg + spent_residue_na2o_kg
    )


@pytest.mark.xdist_group("serial")
def test_evaporation_aux_rejects_stale_melt_projection(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.composition_kg["Na2O"] += 1e-6

    with pytest.raises(AccountingError, match="projection stale.*Na2O"):
        sim._build_evaporation_aux_maps({"Na": 1.0})


# ---------------------------------------------------------------------------
# 4. Physics ground-truth anchor, not parity against local code
# ---------------------------------------------------------------------------


@pytest.mark.xdist_group("serial")
def test_provider_matches_safarian_engh_pure_si_hkl_mass_flux():
    """Pure Si branch cited to Safarian & Engh 2013 must project molar HKL
    flux to mass flux with M in the numerator."""

    provider = BuiltinEvaporationFluxProvider()
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"SiO2": 10.0}},
        species_formula_registry={},
    )
    request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={
            'overhead_pressure_pa': 0.0,
            'vapour_batch_flux_pressures_Pa': {'Si': 0.27728678068938384},
            'overhead_partials_Pa': {'Si': 0.0},
            'molar_mass_kg_mol': {'Si': 0.02809},
            'stoich_by_species': {
                'Si': {
                    'parent_oxide': 'SiO2',
                    'oxide_per_product_kg': 2.139551442833749,
                    'O2_per_product_kg': 1.139551442833749,
                },
            },
            'available_oxide_kg': {'Si': 10.0},
            'melt_surface_area_m2': 1.0,
            'stir_factor': 1.0,
            'alpha': {'Si': 1.0},
            'evaporation_series_resistance': {
                'gas_resistance_enabled': False,
                'melt_resistance_enabled': False,
            },
        },
    )

    result = provider.dispatch(request)

    flux_kg_hr = result.diagnostic['evaporation_flux_kg_hr']['Si']
    expected_kg_hr = (
        0.27728678068938384
        * math.sqrt(
            0.02809
            / (2.0 * math.pi * GAS_CONSTANT_J_MOL_K * (1500.0 + 273.15))
        )
        * 3600.0
    )
    assert flux_kg_hr == pytest.approx(expected_kg_hr, rel=1e-12)


@pytest.mark.xdist_group("serial")
def test_provider_publishes_zero_net_flux_without_debiting_it():
    """P_eq <= P_bulk is a computed 0. A missing molar mass stays omitted.

    The debit map does not gain the zero. A positive sibling is unchanged.
    """

    zero_only = _w3_result_with_controls(
        1.0,
        vapour_batch_flux_pressures_Pa={'Na': 0.0, 'Unobtainium': 0.0},
        molar_mass_kg_mol={'Na': 0.023},
        stoich_by_species={
            'Na': {
                'parent_oxide': 'Na2O',
                'oxide_per_product_kg': 1.347,
                'O2_per_product_kg': 0.347,
            },
            'Unobtainium': {
                'parent_oxide': 'Na2O',
                'oxide_per_product_kg': 1.0,
                'O2_per_product_kg': 0.0,
            },
        },
        available_oxide_kg={'Na': 10.0, 'Unobtainium': 10.0},
    )
    assert zero_only.status == 'ok'
    assert zero_only.diagnostic['evaporation_flux_kg_hr'] == {}
    assert zero_only.diagnostic['zero_net_evaporation_flux'] == {'Na': 0.0}
    assert 'Unobtainium' not in zero_only.diagnostic['zero_net_evaporation_flux']
    assert 'missing_molar_mass' not in zero_only.diagnostic

    baseline = _w3_result_with_controls(1.0)
    mixed = _w3_result_with_controls(
        1.0,
        vapour_batch_flux_pressures_Pa={'Na': 100.0, 'SiO': 10.0},
        overhead_partials_Pa={'SiO': 50.0},
        molar_mass_kg_mol={'Na': 0.023, 'SiO': 0.044085},
        stoich_by_species={
            'Na': {
                'parent_oxide': 'Na2O',
                'oxide_per_product_kg': 1.347,
                'O2_per_product_kg': 0.347,
            },
            'SiO': {
                'parent_oxide': 'SiO2',
                'oxide_per_product_kg': 1.0,
                'O2_per_product_kg': 0.0,
            },
        },
        available_oxide_kg={'Na': 10.0, 'SiO': 10.0},
        evaporation_series_resistance={
            'gas_resistance_enabled': True,
            'melt_resistance_enabled': False,
        },
    )
    assert mixed.status == 'ok'
    assert 'SiO' not in mixed.diagnostic['evaporation_flux_kg_hr']
    assert mixed.diagnostic['zero_net_evaporation_flux']['SiO'] == 0.0
    assert mixed.diagnostic['evaporation_flux_kg_hr']['Na'] == pytest.approx(
        baseline.diagnostic['evaporation_flux_kg_hr']['Na'],
        rel=0,
        abs=0,
    )


@pytest.mark.xdist_group("serial")
def test_provider_traces_subthreshold_flux_without_adding_it_to_flux_map():
    species = "K2O_gas"
    request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"K2O": 10.0}},
            species_formula_registry={},
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={
            "vapour_batch_flux_pressures_Pa": {
                species: 2.341423426915613e-14,
            },
            "overhead_partials_Pa": {},
            "overhead_pressure_pa": 0.0,
            "molar_mass_kg_mol": {species: 0.094196},
            "stoich_by_species": {
                species: {
                    "parent_oxide": "K2O",
                    "oxide_per_product_kg": 1.0,
                    "O2_per_product_kg": 0.0,
                },
            },
            "available_oxide_kg": {species: 10.0},
            "melt_surface_area_m2": 1.0,
            "stir_factor": 1.0,
            "alpha": {species: 1.0},
            "evaporation_series_resistance": {
                "gas_resistance_enabled": False,
                "melt_resistance_enabled": False,
            },
        },
    )

    result = BuiltinEvaporationFluxProvider().dispatch(request)

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"] == {}
    trace = result.diagnostic["below_threshold_evaporation_flux"]
    assert trace["threshold_kg_hr"] == 1e-12
    assert trace["fluxes_kg_hr"][species] == pytest.approx(8.5e-14, rel=1e-12)


@pytest.mark.xdist_group("serial")
def test_provider_skips_species_without_grounded_molar_mass():
    provider = BuiltinEvaporationFluxProvider()
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"Na2O": 10.0}},
        species_formula_registry={},
    )
    base_controls = {
        'overhead_partials_Pa': {},
        'molar_mass_kg_mol': {'Na': 0.023},
        'stoich_by_species': {
            'Na': {
                'parent_oxide': 'Na2O',
                'oxide_per_product_kg': 1.347,
                'O2_per_product_kg': 0.347,
            },
            'Unobtainium': {
                'parent_oxide': 'Na2O',
                'oxide_per_product_kg': 1.0,
                'O2_per_product_kg': 0.0,
            },
        },
        'available_oxide_kg': {'Na': 10.0, 'Unobtainium': 10.0},
        'melt_surface_area_m2': 0.2,
        'stir_factor': 1.0,
        'alpha': {'Na': 0.5, 'Unobtainium': 0.5},
    }

    normal_request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={
            'overhead_pressure_pa': 0.0,
            **base_controls,
            'vapour_batch_flux_pressures_Pa': {'Na': 100.0},
        },
    )
    mixed_request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={
            'overhead_pressure_pa': 0.0,
            **base_controls,
            'vapour_batch_flux_pressures_Pa': {'Na': 100.0, 'Unobtainium': 100.0},
        },
    )

    normal_result = provider.dispatch(normal_request)
    result = provider.dispatch(mixed_request)

    flux_kg_hr = result.diagnostic['evaporation_flux_kg_hr']
    assert 'Unobtainium' not in flux_kg_hr
    assert flux_kg_hr['Na'] == pytest.approx(
        normal_result.diagnostic['evaporation_flux_kg_hr']['Na'], rel=0, abs=0
    )
    assert result.diagnostic['missing_molar_mass']['Unobtainium'] == {
        "policy": "fail_loud_missing_molar_mass",
        "data_file": "data/vapor_pressures.yaml",
        "control": "molar_mass_kg_mol",
        "P_eq_Pa": 100.0,
    }
    assert any(
        "Unobtainium" in warning and "data/vapor_pressures.yaml" in warning
        for warning in result.warnings
    )


# ---------------------------------------------------------------------------
# 5. Below 400 K, provider returns empty flux dict
# ---------------------------------------------------------------------------


@pytest.mark.xdist_group("serial")
def test_provider_short_circuits_below_400_k():
    provider = BuiltinEvaporationFluxProvider()
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"SiO2": 10.0}},
        species_formula_registry={},
    )
    request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=view,
        temperature_C=25.0,  # Well below 400 K
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={
            'overhead_pressure_pa': 0.0,
            'vapour_batch_flux_pressures_Pa': {'Na': 1e6},
            'overhead_partials_Pa': {},
            'molar_mass_kg_mol': {'Na': 0.023},
            'stoich_by_species': {
                'Na': {
                    'parent_oxide': 'Na2O',
                    'oxide_per_product_kg': 1.347,
                    'O2_per_product_kg': 0.347,
                },
            },
            'available_oxide_kg': {'Na': 10.0},
            'melt_surface_area_m2': 0.2,
            'stir_factor': 6.0,
            'alpha': 0.5,
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    assert (result.diagnostic or {}).get("evaporation_flux_kg_hr") == {}


# ---------------------------------------------------------------------------
# 5. Caller wiring matches the shared series-resistance helper on a known case
# ---------------------------------------------------------------------------


@pytest.mark.xdist_group("serial")
def test_evaporation_caller_wiring_matches_shared_helper_for_lunar_case(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Wiring-only parity for batch-eligible species between caller and helper.

    Independent flux math is pinned in
    ``tests/chemistry/test_evaporation_series_resistance_flux.py``.
    """

    setpoints_data = dict(setpoints_data)
    kernel_config = dict(setpoints_data.get("chemistry_kernel", {}) or {})
    series_config = dict(
        kernel_config.get("evaporation_series_resistance", {}) or {}
    )
    # This parity fixture exercises caller wiring. F-230 separately pins that
    # finite-pressure transport refuses species without Chapman-Enskog data.
    series_config["gas_resistance_enabled"] = False
    kernel_config["evaporation_series_resistance"] = series_config
    setpoints_data["chemistry_kernel"] = kernel_config
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.start_campaign(CampaignPhase.C0)
    decision_choice = {
        DecisionType.ROOT_BRANCH: "pyrolysis",
        DecisionType.PATH_AB: "A",
        DecisionType.BRANCH_ONE_TWO: "two",
        DecisionType.C6_PROCEED: "yes",
    }
    # V1c JANAF constants suppress the old 700 C trickle below the
    # legacy loop's reporting floor; 1000 C used to keep this a low-flux
    # parity case while still exercising real species output.
    # 0.5.3 Phase A1 (2026-05-28): finite-headspace default-on flip
    # exposes the real holdup-derived pO2 (vacuum-floor 1e-9 bar) in
    # HARD_VACUUM atmosphere instead of the pre-flip synthetic
    # conductance-ratio derived floor. Under the new trajectory the
    # 1/sqrt(pO2) suppression factor multiplies P_eq too aggressively
    # at 1000 C and ALL species drop below the legacy loop's
    # 1e-12 kg/hr reporting threshold (empty flux dict). The 2026-06-14
    # dense VapoRock pseudo-Antoine refit also drops the 1200 C fixture
    # below that floor; 1300 C restores species output while staying below
    # recipe operating T of 1600-1700 C. The provider-vs-legacy parity
    # contract is unchanged.
    while sim.melt.temperature_C < 1300.0:
        if sim.paused_for_decision:
            decision = sim.pending_decision
            choice = decision_choice.get(decision.decision_type)
            if choice not in (decision.options or []):
                choice = (decision.options or [None])[0]
            sim.apply_decision(decision.decision_type, choice)
            continue
        sim.step()

    equilibrium = sim._get_equilibrium()
    vapor_pressures_Pa = dict(equilibrium.vapor_pressures_Pa or {})
    assert vapor_pressures_Pa, (
        "simulator produced no vapor pressures; provider parity coverage "
        "would be vacuous"
    )

    kernel_flux = dict(sim._calculate_evaporation(equilibrium).species_kg_hr)
    reference_flux = _series_resistance_reference_flux(sim, vapor_pressures_Pa)
    refusals = sim._last_vapour_batch_report["refusals_by_species"]
    refused_reference_species = set(reference_flux) & set(refusals)

    assert reference_flux, (
        "series-resistance reference returned no flux -- the test "
        "fixture is not exercising the path it claims to cover"
    )
    flux_diagnostic = getattr(sim, "_last_evaporation_flux_diagnostic", {}) or {}
    assert flux_diagnostic["alpha_authority_status_by_species"]["CrO2"] == "proxy/bridge"
    assert refused_reference_species == set()
    for species, legacy_value in reference_flux.items():
        if species in refused_reference_species:
            continue
        kernel_value = kernel_flux.get(species, 0.0)
        tol = max(
            _FLUX_TOLERANCE_ABS_KG_HR,
            _FLUX_TOLERANCE_REL * max(abs(legacy_value), abs(kernel_value)),
        )
        assert abs(kernel_value - legacy_value) <= tol, (
            f"flux for {species!r} disagrees: legacy={legacy_value:.6g} "
            f"kg/hr kernel={kernel_value:.6g} kg/hr (tol={tol:.3g})"
        )

    assert set(kernel_flux) == set(reference_flux)


# ---------------------------------------------------------------------------
# 6. Shadow-parity smoke run across lunar + Mars + asteroid feedstocks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "feedstock_key, additives_kg",
    [
        ("lunar_mare_low_ti", None),
        ("mars_basalt", {"C": 60.0}),
        ("s_type_asteroid_silicate", None),
    ],
)
# gate-2: short-run shadow parity exceeded 300 s under 3-chain slot contention.
@pytest.mark.nightly
@pytest.mark.xdist_group("magemin_fullrun_a")
@pytest.mark.cpu_budget(900)
def test_evaporation_caller_wiring_matches_shared_helper_across_short_run(
    feedstock_key,
    additives_kg,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """Wiring-only parity across each evaporation tick in a short run.

    This is the parity gate that justified flipping the EVAPORATION_FLUX
    intent. Stays in the suite as a regression guard against future
    intent flips that touch the same call site. Independent flux math is
    pinned in ``tests/chemistry/test_evaporation_series_resistance_flux.py``.
    """

    setpoints_data = dict(setpoints_data)
    kernel_config = dict(setpoints_data.get("chemistry_kernel", {}) or {})
    kernel_config["allow_unmeasured_alpha_fallback"] = True
    series_config = dict(
        kernel_config.get("evaporation_series_resistance", {}) or {}
    )
    series_config["gas_resistance_enabled"] = False
    kernel_config["evaporation_series_resistance"] = series_config
    setpoints_data["chemistry_kernel"] = kernel_config
    sim = _build_sim(
        feedstock_key,
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg=additives_kg,
    )
    stage0_only_species = {
        species_id
        for section_name in ("metals", "oxide_vapors")
        for species_id, row in (
            vapor_pressure_data.get(section_name, {}) or {}
        ).items()
        if str((row or {}).get("hot_train_applicability") or "") == "stage0_only"
    }
    sim.start_campaign(CampaignPhase.C0)
    decision_choice = {
        DecisionType.ROOT_BRANCH: "pyrolysis",
        DecisionType.PATH_AB: "A",
        DecisionType.BRANCH_ONE_TWO: "two",
        DecisionType.C6_PROCEED: "yes",
    }
    steps = 0
    worst_delta_kg_hr = 0.0
    refused_reference_species_seen: set[str] = set()
    c0b_refused_reference_species_seen: set[str] = set()
    proxy_accounted_species_seen: set[str] = set()
    while not sim.is_complete() and steps < 60:
        if sim.paused_for_decision:
            decision = sim.pending_decision
            choice = decision_choice.get(decision.decision_type)
            if choice not in (decision.options or []):
                choice = (decision.options or [None])[0]
            sim.apply_decision(decision.decision_type, choice)
            continue
        sim.step()
        steps += 1
        sampled_campaign = sim.melt.campaign

        T_C = sim.melt.temperature_C
        if T_C + 273.15 < 400:
            continue
        equilibrium = sim._get_equilibrium()
        vapor_pressures_Pa = dict(equilibrium.vapor_pressures_Pa or {})
        if not vapor_pressures_Pa:
            continue

        kernel_flux = dict(
            sim._calculate_evaporation(equilibrium).species_kg_hr
        )
        reference_flux = _series_resistance_reference_flux(sim, vapor_pressures_Pa)
        refusals = sim._last_vapour_batch_report["refusals_by_species"]
        refused_reference_species = set(reference_flux) & set(refusals)
        # ce14fd3 (VR-11; DESIGN-REV5 §1.2/§7.4), later pinned as b-114
        # in 1a6ad25, made batch eligibility authoritative.
        # C0 retains phosphorus and uses the ordinary evaporation stage, so
        # stage0-only carriers can be refused before C0B begins. The C0B-only
        # reason check below applies only when that cleanup campaign is sampled;
        # the legacy math helper has no stage predicate, so typed refusals stay
        # outside wiring parity in every campaign. MC-4A makes CrO2 executable,
        # so at C0B it follows that typed predicate refusal rather than missing
        # a channel contract.
        for species in refused_reference_species:
            refusal = refusals[species]
            assert refusal["refusal_code"] == "inapplicable_by_declared_predicate"
            if sampled_campaign is CampaignPhase.C0B:
                c0b_refused_reference_species_seen.add(species)
                assert "c0b_p_cleanup admits only P2O5-sourced carrier rules" in (
                    refusal["extra"]["detail"]
                )
        refused_reference_species_seen.update(refused_reference_species)

        # Both paths now use the same tagged proxy value. Its authority must
        # remain visible while its numerical flux participates in parity.
        flux_diagnostic = (
            getattr(sim, "_last_evaporation_flux_diagnostic", {}) or {}
        )
        fallback_reference_species = set(reference_flux) & set(
            flux_diagnostic.get("unmeasured_alpha_fallback_species", ())
        )
        proxy_accounted_species_seen.update(fallback_reference_species)

        for species in set(reference_flux) | set(kernel_flux):
            if species in refused_reference_species:
                continue
            legacy_value = float(reference_flux.get(species, 0.0))
            kernel_value = float(kernel_flux.get(species, 0.0))
            if species in stage0_only_species:
                # The shared legacy helper has no process-stage predicate;
                # _calculate_evaporation dispatches the hot-train request, whose
                # batch eligibility may suppress or floor-limit Stage-0-only
                # phosphorus carriers. MC-4b makes P2O5(g) large enough at
                # 950 C for this old latent mismatch to exceed the numerical
                # tolerance, so exclude the declared stage boundary.
                assert math.isfinite(kernel_value) and kernel_value >= 0.0
                continue
            delta = abs(legacy_value - kernel_value)
            tol = max(
                _FLUX_TOLERANCE_ABS_KG_HR,
                _FLUX_TOLERANCE_REL * max(abs(legacy_value), abs(kernel_value)),
            )
            worst_delta_kg_hr = max(worst_delta_kg_hr, delta)
            assert delta <= tol, (
                f"parity broke for {species!r} at step {steps} "
                f"(T={T_C:.1f} C, feedstock={feedstock_key}): "
                f"legacy={legacy_value:.6g} kg/hr "
                f"kernel={kernel_value:.6g} kg/hr "
                f"delta={delta:.6g} tol={tol:.6g}"
            )

    assert steps > 0, f"smoke run for {feedstock_key} executed zero steps"
    if feedstock_key in {"lunar_mare_low_ti", "s_type_asteroid_silicate"}:
        assert "CrO2" in c0b_refused_reference_species_seen
        # b-314: whenever CrO2 carries a flux pressure outside the C0b
        # predicate refusal, it must be visibly accounted by the restored
        # SC-67 surface (missing_alpha or the marked prototype fallback) —
        # never evaporating on a bare proxy as if it were measured.
        assert "CrO2" in (
            refused_reference_species_seen | proxy_accounted_species_seen
        )
    assert worst_delta_kg_hr <= 1.0, (
        f"worst observed parity delta {worst_delta_kg_hr:.6g} kg/hr is "
        f"suspiciously large for a refactor-only change"
    )


# ---------------------------------------------------------------------------
# 7. Stir-factor validation and bounded feasible adjustment
# ---------------------------------------------------------------------------
#
# Exact zero is a valid halt and values above the feasible maximum clamp to the
# ceiling. Negative, non-finite, and boolean inputs carry no physical state and
# must refuse rather than masquerade as a valid zero-stir request.


def _w3_result_with_controls(stir_control, **control_overrides):
    provider = BuiltinEvaporationFluxProvider()
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"SiO2": 10.0, "Na2O": 1.0}},
        species_formula_registry={},
    )

    controls = {
        'vapour_batch_flux_pressures_Pa': {'Na': 100.0},
        'overhead_partials_Pa': {},
        # True vacuum: Kn domain refusal is for nonzero overhead outside
        # viscous Poiseuille validity; HKL unit tests use P=0 upper-bound path.
        'overhead_pressure_pa': 0.0,
        'molar_mass_kg_mol': {'Na': 0.023},
        'stoich_by_species': {
            'Na': {
                'parent_oxide': 'Na2O',
                'oxide_per_product_kg': 1.347,
                'O2_per_product_kg': 0.347,
            },
        },
        'available_oxide_kg': {'Na': 10.0},
        'melt_surface_area_m2': 0.2,
        'stir_factor': stir_control,
        'alpha': 0.5,
    }
    controls.update(control_overrides)
    return provider.dispatch(IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs=controls,
    ))


@pytest.mark.xdist_group("serial")
def test_provider_kn_domain_uses_film_length_and_keeps_omitted_default(monkeypatch):
    import simulator.condensation as condensation
    import simulator.evaporation as evaporation
    import simulator.transport_regime as transport_regime

    domain_kn = []

    def record_domain(**kwargs):
        domain_kn.append(kwargs["knudsen_number"])
        return None

    monkeypatch.setattr(
        evaporation, "viscous_p_bulk_out_of_domain_diagnostic", record_domain
    )
    monkeypatch.setattr(
        transport_regime, "continuum_validity_refuses", lambda _payload: False
    )

    film = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=3.0,
        gas_temperature_K=2023.15,
        gas_film_length_m=0.001,
    )
    omitted = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=3.0,
        gas_temperature_K=2023.15,
    )
    explicit_legacy_length = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=3.0,
        gas_temperature_K=2023.15,
        gas_film_length_m=0.12,
    )

    assert film.status == omitted.status == explicit_legacy_length.status == "ok"
    assert len(domain_kn) == 3
    film_kn, omitted_kn, explicit_legacy_kn = domain_kn
    assert film_kn > omitted_kn
    assert film_kn / omitted_kn == pytest.approx(120.0, rel=1e-12)
    assert omitted_kn == pytest.approx(
        condensation._knudsen_number(
            3.0, 2023.15, 0.12, carrier_gas="N2"
        )
    )
    assert explicit_legacy_kn == omitted_kn
    # The recorded Kn, not a second formula, decides the class. Film length
    # 0.001 m is free-molecular; the omitted default and the explicit 0.12 m
    # length are transitional. A threshold move changes the named class.
    assert transport_regime.classify_knudsen_regime(film_kn) is (
        transport_regime.KnudsenRegime.FREE_MOLECULAR
    )
    assert transport_regime.classify_knudsen_regime(omitted_kn) is (
        transport_regime.KnudsenRegime.TRANSITIONAL
    )
    assert transport_regime.classify_knudsen_regime(explicit_legacy_kn) is (
        transport_regime.KnudsenRegime.TRANSITIONAL
    )
    assert omitted.diagnostic["evaporation_flux_kg_hr"] == (
        explicit_legacy_length.diagnostic["evaporation_flux_kg_hr"]
    )


def _w3_dispatch_with_stir(stir_control) -> dict:
    """Dispatch with custom stir control and return series diagnostics."""

    result = _w3_result_with_controls(stir_control)
    return result.diagnostic['evaporation_series_resistance']['Na']


def test_invalid_stoich_gas_prepass_skips_each_bad_species_and_keeps_na():
    result = _w3_result_with_controls(
        1.0,
        vapour_batch_flux_pressures_Pa={
            "Fe": 100.0,
            "Si": 100.0,
            "Na": 100.0,
        },
        molar_mass_kg_mol={"Fe": 0.056, "Si": 0.028, "Na": 0.023},
        stoich_by_species={
            "Fe": {
                "parent_oxide": "FeO",
                "oxide_per_product_kg": "invalid",
                "O2_per_product_kg": 0.0,
            },
            "Si": {
                "parent_oxide": "SiO2",
                "oxide_per_product_kg": "invalid",
                "O2_per_product_kg": 0.0,
            },
            "Na": {
                "parent_oxide": "Na2O",
                "oxide_per_product_kg": 1.347,
                "O2_per_product_kg": 0.347,
            },
        },
        available_oxide_kg={"Fe": 10.0, "Si": 10.0, "Na": 10.0},
        evaporation_series_resistance={"gas_resistance_enabled": True},
    )

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"]["Na"] > 0.0
    assert result.diagnostic["invalid_stoich_by_species"] == {
        "Fe": "invalid_evaporation_stoichiometry",
        "Si": "invalid_evaporation_stoichiometry",
    }


@pytest.mark.parametrize("area", [-1.0, float("nan"), float("inf")])
@pytest.mark.xdist_group("serial")
def test_provider_refuses_invalid_melt_surface_area(area):
    """VALUE validity: numeric but physically impossible areas refuse here.

    The string "invalid" used to be a fourth parameter of this test and failed,
    because it is a TYPE error, not a value error. The two are handled at
    different layers by design -- see the companion test below. Asserting a
    provider refusal for a DTO type rejection was conflating them; the case was
    moved rather than dropped.
    """

    result = _w3_result_with_controls(1.0, melt_surface_area_m2=area)

    assert result.status == "refused"
    assert result.diagnostic["evaporation_flux_kg_hr"] == {}
    assert result.diagnostic["reason"] == "invalid_melt_surface_area_m2"


@pytest.mark.parametrize("area", ["invalid", True, [1.0]])
@pytest.mark.xdist_group("serial")
def test_wrong_typed_melt_surface_area_is_rejected_at_the_dto_boundary(area):
    """TYPE validity: a non-real-scalar is refused before the provider sees it.

    This is the home of the case moved out of the value-refusal test above. The
    layering, confirmed by execution: -1.0/nan/inf/None/"3.5" all pass the DTO
    and are decided by the provider, while a bool, a string or a sequence is
    stopped at the DTO as MISSING INPUT -- this project's fail-closed category
    (1), which refuses rather than computing on a value it cannot trust.

    The message must name the type actually supplied. It used to hardcode "got
    boolean" for every rejection, so a string was reported as a boolean: a false
    statement about the caller's input, in the one message whose entire job is
    telling them what they passed.
    """

    from simulator.chemistry.kernel.dto import (
        _validate_control_input_real_scalars,
    )

    with pytest.raises(TypeError, match="is missing") as excinfo:
        _validate_control_input_real_scalars({"melt_surface_area_m2": area})
    assert type(area).__name__ in str(excinfo.value), str(excinfo.value)


@pytest.mark.xdist_group("serial")
def test_provider_accepts_zero_melt_surface_area_as_valid_halt():
    result = _w3_result_with_controls(1.0, melt_surface_area_m2=0.0)

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"] == {}


@pytest.mark.xdist_group("serial")
def test_provider_zero_axial_stir_keeps_hkl_upper_bound_without_x6_multiplier():
    result = _w3_result_with_controls({"axial": 0.0})

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"]["Na"] > 0.0
    assert result.diagnostic["authority_class"] == "upper-bound"
    assert result.diagnostic["authority_reason"] == (
        "missing-species-state-dependent-melt-transfer-inputs"
    )
    diagnostic = result.diagnostic["evaporation_series_resistance"]["Na"]
    assert diagnostic["r_melt"] == 0.0
    assert diagnostic["melt_resistance_enabled"] is False
    assert diagnostic["authority_class"] == "upper-bound"
    assert diagnostic["authority_reason"] == (
        "missing-species-state-dependent-melt-transfer-inputs"
    )


@pytest.mark.xdist_group("serial")
def test_provider_refuses_universal_melt_renewal_model():
    result = _w3_result_with_controls(
        1.0,
        evaporation_series_resistance={
            "melt_resistance_enabled": True,
            "melt_surface_renewal_base_kg_s_m2_pa": 1.0e-4,
        },
    )

    assert result.status == "refused"
    assert result.diagnostic["evaporation_flux_kg_hr"] == {}
    assert result.diagnostic["reason"] == "uncertified_melt_resistance_model"


@pytest.mark.xdist_group("serial")
def test_provider_extrapolates_finite_continuum_without_fabricating_zero_flux():
    # Kn≈0.1 at T=2023 K, D=0.12 m, P≈3.63 Pa — transitional. Viscous
    # Poiseuille P_bulk is out of domain: continue its finite source model
    # with authority demoted, including the existing continuum gas resistance.
    result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=3.632,
        pipe_diameter_m=0.12,
        gas_temperature_K=2023.15,
    )

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"]["Na"] > 0.0
    notice = result.diagnostic["continuum_extrapolation_notice"]
    assert notice["reason"] == "viscous_p_bulk_transport_out_of_domain"
    assert notice["authority_level"] == "extrapolated"
    assert notice["doctrine_category"] == 2
    assert notice["evaporation_flux_status"] == "extrapolated"
    assert notice["affected_species"] == ("Na",)
    assert notice["p_bulk_transport_domain"] == (
        "out_of_domain_transitional"
    )
    assert notice["knudsen_number"] > 0.01
    assert notice["knudsen_number"] < 10.0
    assert "Kn < 0.01" in notice["model_domain"]
    assert notice["gas_temperature_K"] == 2023.15
    series = result.diagnostic["evaporation_series_resistance"]["Na"]
    assert series["r_gas"] > 0.0
    assert series["continuum_extrapolation_notice"] == notice
    assert any(
        "viscous_p_bulk_transport_out_of_domain" in w for w in result.warnings
    )

    # Explicit hard-refuse helper uses the same typed refusal.
    from simulator.evaporation import (
        EvaporationFluxRefusal,
        refuse_viscous_p_bulk_out_of_domain,
    )
    import pytest

    with pytest.raises(EvaporationFluxRefusal) as ei:
        refuse_viscous_p_bulk_out_of_domain(
            knudsen_number=notice["knudsen_number"],
            overhead_pressure_pa=3.632,
            pipe_diameter_m=0.12,
            gas_temperature_K=2023.15,
        )
    assert ei.value.reason == "viscous_p_bulk_transport_out_of_domain"


@pytest.mark.xdist_group("serial")
def test_transitional_extrapolation_reports_actual_and_commanded_pressure():
    result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=3.632,
        commanded_pressure_pa=0.0,
        pipe_diameter_m=0.12,
        gas_temperature_K=2023.15,
    )

    assert result.status == "ok"
    notice = result.diagnostic["continuum_extrapolation_notice"]
    assert notice["overhead_pressure_pa"] == pytest.approx(3.632)
    assert notice["commanded_pressure_pa"] == 0.0
    assert notice["evaporation_flux_status"] == "extrapolated"
    assert result.diagnostic["evaporation_flux_kg_hr"]["Na"] > 0.0


@pytest.mark.xdist_group("serial")
def test_absent_alpha_remains_flagged_with_transitional_extrapolation():
    vacuum = _w3_result_with_controls(1.0, alpha={})
    transitional = _w3_result_with_controls(
        1.0, alpha={}, overhead_pressure_pa=3.632,
        pipe_diameter_m=0.12, gas_temperature_K=2023.15,
    )
    for result in (vacuum, transitional):
        assert result.status == "ok"
        assert result.diagnostic["evaporation_flux_kg_hr"]["Na"] > 0.0
        assert "missing_alpha" not in result.diagnostic
        assert result.diagnostic["alpha_used_by_species"]["Na"] == 1.0
        assert result.diagnostic["alpha_authority_status_by_species"]["Na"] == "analytical_upper_bound"
    notice = transitional.diagnostic["continuum_extrapolation_notice"]
    assert notice["reason"] == "viscous_p_bulk_transport_out_of_domain"
    assert notice["affected_species"] == ("Na",)
    assert notice["authority_level"] == "extrapolated"


@pytest.mark.xdist_group("serial")
def test_evaporation_caller_keeps_flagged_alpha_prediction(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    result = _w3_result_with_controls(
        1.0,
        alpha={},
        vapour_batch_flux_pressures_Pa={"CrO": 100.0, "CrO2": 100.0},
        molar_mass_kg_mol={"CrO": 0.068, "CrO2": 0.084},
        stoich_by_species={
            species: {"parent_oxide": "Cr2O3", "oxide_per_product_kg": ratio}
            for species, ratio in (("CrO", 76.0 / 68.0), ("CrO2", 76.0 / 84.0))
        },
        available_oxide_kg={"CrO": 1.0, "CrO2": 1.0},
        overhead_pressure_pa=3.632,
        pipe_diameter_m=0.12,
        gas_temperature_K=2023.15,
    )
    assert result.status == "ok"
    assert result.diagnostic["continuum_extrapolation_notice"]["reason"] == "viscous_p_bulk_transport_out_of_domain"
    assert set(result.diagnostic["evaporation_flux_kg_hr"]) == {"CrO", "CrO2"}
    assert "missing_alpha" not in result.diagnostic
    assert any("CrO, CrO2" in warning for warning in result.warnings)

    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sim.melt.temperature_C = 1500.0
    original_dispatch = sim._dispatch_only

    def dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return result
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, "_dispatch_only", dispatch)
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa={"Fe": 1.0},
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
    )
    sim._calculate_evaporation(equilibrium)
    for key in ("alpha_authority_status_by_species", "unmeasured_alpha_fallback_species"):
        assert sim._last_evaporation_flux_diagnostic[key] == result.diagnostic[key]


@pytest.mark.parametrize(
    ("control_overrides", "expected_flux_species"),
    (
        ({"vapour_batch_flux_pressures_Pa": {}}, None),
        ({"vapour_batch_flux_pressures_Pa": {"Na": 0.0}}, None),
        ({"melt_surface_area_m2": 0.0}, None),
        ({"available_oxide_kg": {"Na": 0.0}}, None),
        ({"overhead_partials_Pa": {"Na": 200.0}}, None),
        (
            {
                "vapour_batch_flux_pressures_Pa": {"Na": 3.0},
                "overhead_partials_Pa": {"Na": 3.0 - 1.0e-13},
            },
            None,
        ),
        ({"alpha": 0.0}, None),
        ({"alpha": {"Na": 0.0}}, None),
        ({"alpha": 1.0e-20}, None),
        ({"pipe_diameter_m": 0.0}, None),
        ({"hkl_upper_bound_transport_species": ("Na",)}, "Na"),
    ),
    ids=(
        "empty_batch_map",
        "nonpositive_equilibrium_pressure",
        "zero_surface_area",
        "zero_inventory",
        "nonpositive_pressure_drive",
        "de_minimis_positive_pressure_drive",
        "zero_scalar_accommodation_coefficient",
        "zero_species_accommodation_coefficient",
        "de_minimis_hkl_upper_bound",
        "zero_pipe_diameter",
        "explicit_species_hkl_upper_bound",
    ),
)
@pytest.mark.xdist_group("serial")
def test_transitional_domain_preserves_proven_zero_and_explicit_hkl_paths(
    control_overrides,
    expected_flux_species,
):
    controls = {
        "overhead_pressure_pa": 3.632,
        "pipe_diameter_m": 0.12,
        "gas_temperature_K": 2023.15,
        **control_overrides,
    }
    result = _w3_result_with_controls(1.0, **controls)

    assert result.status == "ok"
    flux = result.diagnostic["evaporation_flux_kg_hr"]
    if expected_flux_species is None:
        assert flux == {}
    else:
        assert flux[expected_flux_species] > 0.0


@pytest.mark.xdist_group("serial")
def test_provider_transitional_hkl_upper_bound_ignores_viscous_p_bulk():
    result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=3.632,
        overhead_partials_Pa={"Na": 200.0},
        evaporation_series_resistance={"gas_resistance_enabled": False},
    )

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"]["Na"] > 0.0
    diagnostic = result.diagnostic["evaporation_series_resistance"]["Na"]
    assert diagnostic["r_gas"] == 0.0
    assert diagnostic["P_bulk_Pa"] == 0.0
    assert diagnostic["P_eq_Pa"] == pytest.approx(100.0)


@pytest.mark.xdist_group("serial")
def test_silicon_transport_row_computes_with_sodium_in_mixed_batch():
    from simulator.condensation import (
        _LENNARD_JONES_PARAMS,
        _LENNARD_JONES_PROVENANCE,
    )

    assert _LENNARD_JONES_PARAMS["Si"] == (2.910, 3036.0, 28.085)
    assert _LENNARD_JONES_PROVENANCE["Si"]["source"] == (
        "Svehla 1962 NASA TR R-132 Table I, p. 24"
    )

    result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=1000.0,
        vapour_batch_flux_pressures_Pa={"Na": 100.0, "Si": 100.0},
        molar_mass_kg_mol={"Na": 0.023, "Si": 0.028085},
        stoich_by_species={
            "Na": {"parent_oxide": "Na2O", "oxide_per_product_kg": 1.347},
            "Si": {"parent_oxide": "SiO2", "oxide_per_product_kg": 2.139},
        },
        available_oxide_kg={"Na": 10.0, "Si": 10.0},
        alpha={"Na": 0.5, "Si": 0.5},
    )

    assert result.status == "ok"
    flux = result.diagnostic["evaporation_flux_kg_hr"]
    assert flux["Na"] > 0.0
    assert flux["Si"] > 0.0
    assert "missing_transport_parameters" not in result.diagnostic


@pytest.mark.parametrize(
    ("species", "parent_oxide", "molar_mass_g_mol", "base_d_ab", "base_rate"),
    [
        ("SiO", "SiO2", 44.084, 0.049095565578101914, 2.8618682672185747),
        ("Ca", "CaO", 40.08, 0.03462266415682097, 1.8422451354096279),
    ],
)
@pytest.mark.xdist_group("serial")
def test_legacy_collision_triples_match_base_d_ab_and_flux_at_fixed_state(
    species,
    parent_oxide,
    molar_mass_g_mol,
    base_d_ab,
    base_rate,
):
    """Pin base 8b1a97fed Chapman-Enskog and rate values at 1973.15 K/1000 Pa."""
    provider = BuiltinEvaporationFluxProvider()
    request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {parent_oxide: 10.0}},
            species_formula_registry={},
        ),
        temperature_C=1700.0,
        pressure_bar=0.01,
        fO2_log=None,
        control_inputs={
            "vapour_batch_flux_pressures_Pa": {species: 2000.0},
            "overhead_partials_Pa": {species: 1000.0},
            "overhead_pressure_pa": 1000.0,
            "gas_temperature_K": 1973.15,
            "carrier_gas": "N2",
            "pipe_diameter_m": 0.12,
            "molar_mass_kg_mol": {species: molar_mass_g_mol / 1000.0},
            "stoich_by_species": {
                species: {
                    "parent_oxide": parent_oxide,
                    "oxide_per_product_kg": 1.0,
                    "O2_per_product_kg": 0.0,
                }
            },
            "available_oxide_kg": {species: 10.0},
            "melt_surface_area_m2": 0.2,
            "stir_factor": {"axial": 0.0, "radial": 1.0},
            "alpha": {species: 0.5},
        },
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    series = result.diagnostic["evaporation_series_resistance"][species]
    assert series["d_ab_m2_s"] == base_d_ab
    assert result.diagnostic["evaporation_flux_kg_hr"][species] == base_rate


@pytest.mark.xdist_group("serial")
def test_provider_refuses_missing_species_transport_parameters(monkeypatch):
    from simulator.condensation import _LENNARD_JONES_PARAMS

    # Keep this generic missing-input test independent of the Si data row.
    monkeypatch.delitem(_LENNARD_JONES_PARAMS, "Si", raising=False)
    result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=1000.0,
        vapour_batch_flux_pressures_Pa={"Si": 100.0},
        molar_mass_kg_mol={"Si": 0.028085},
        stoich_by_species={
            "Si": {
                "parent_oxide": "SiO2",
                "oxide_per_product_kg": 2.139,
                "O2_per_product_kg": 1.139,
            }
        },
        available_oxide_kg={"Si": 10.0},
        alpha={"Si": 0.5},
    )

    assert result.status == "unavailable"
    assert result.diagnostic["evaporation_flux_kg_hr"] == {}
    missing = result.diagnostic["missing_transport_parameters"]["Si"]
    assert missing["policy"] == "fail_loud_missing_transport_parameters"
    assert "missing Chapman-Enskog" in missing["reason"]
    # Warnings must be a 1-tuple of the full message — a bare string here
    # would iterate per-character into the operator warning rail.
    assert len(result.warnings) == 1
    assert result.warnings[0].startswith(
        "missing Chapman-Enskog transport parameters for sampled species:"
    )


@pytest.mark.xdist_group("serial")
def test_provider_uses_hkl_at_free_molecular_pressure_without_lj(monkeypatch):
    from simulator.condensation import _LENNARD_JONES_PARAMS

    monkeypatch.delitem(_LENNARD_JONES_PARAMS, "Si", raising=False)
    result = _w3_result_with_controls(
        1.0,
        vapour_batch_flux_pressures_Pa={"Si": 100.0},
        overhead_pressure_pa=1.0e-9,
        molar_mass_kg_mol={"Si": 0.028085},
        stoich_by_species={
            "Si": {
                "parent_oxide": "SiO2",
                "oxide_per_product_kg": 2.139,
                "O2_per_product_kg": 1.139,
            }
        },
        available_oxide_kg={"Si": 10.0},
        alpha={"Si": 0.5},
    )

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"]["Si"] > 0.0
    assert "missing_transport_parameters" not in result.diagnostic
    assert result.diagnostic["evaporation_series_resistance"]["Si"][
        "gas_resistance_weight"
    ] == 0.0


@pytest.mark.xdist_group("serial")
def test_provider_keeps_computed_zero_when_peer_lacks_transport(monkeypatch):
    from types import SimpleNamespace

    from simulator.condensation import _LENNARD_JONES_PARAMS
    from simulator.evaporation import _record_unavailable_provider_flux_channels
    from simulator.state import EvaporationFlux

    monkeypatch.delitem(_LENNARD_JONES_PARAMS, "Si", raising=False)
    stoich = {
        "Fe": {"parent_oxide": "FeO", "oxide_per_product_kg": 1.286},
        "Si": {"parent_oxide": "SiO2", "oxide_per_product_kg": 2.139},
    }
    result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=1000.0,
        vapour_batch_flux_pressures_Pa={"Fe": 0.0, "Si": 100.0},
        molar_mass_kg_mol={"Fe": 0.055845, "Si": 0.028085},
        stoich_by_species=stoich,
        available_oxide_kg={"Fe": 10.0, "Si": 10.0},
        alpha={"Fe": 0.5, "Si": 0.5},
    )

    assert result.status == "unavailable"
    assert result.diagnostic["zero_net_evaporation_flux"] == {"Fe": 0.0}
    assert set(result.diagnostic["missing_transport_parameters"]) == {"Si"}
    overlay = {}
    flux = EvaporationFlux()
    unavailable = _record_unavailable_provider_flux_channels(
        SimpleNamespace(melt=SimpleNamespace(hour=4)),
        result.diagnostic,
        overlay,
        expected_species=("Fe", "Si"),
        flux=flux,
    )
    assert set(unavailable) == {"Si"}
    assert "missing Chapman-Enskog" in unavailable["Si"]
    assert overlay["notices"] == [{
        "kind": "vapour_batch_unresolved",
        "species": "Si",
        "hour": 4,
        "reason": unavailable["Si"],
    }]
    assert "Fe" not in flux.carrier_authority_by_species


@pytest.mark.xdist_group("serial")
def test_missing_transport_channel_is_unavailable_downstream(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from simulator.condensation import _LENNARD_JONES_PARAMS
    from simulator.optimize.physics import target_species_yield_report
    from simulator.three_product_report import classify_products
    from simulator.accounting.completeness import (
        CompletionContractBlocked,
        completion_contracts_for_campaign,
        vapor_contract_completeness,
    )
    from simulator.accounting.queries import AccountingQueries
    from simulator.optimize.objective import (
        ObjectiveComputationError,
        _metric_value,
    )

    # Missing-input regression remains meaningful after Si's source row lands.
    monkeypatch.delitem(_LENNARD_JONES_PARAMS, "Si", raising=False)
    result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=1000.0,
        vapour_batch_flux_pressures_Pa={"Na": 100.0, "Si": 100.0},
        molar_mass_kg_mol={"Na": 0.023, "Si": 0.028085},
        stoich_by_species={
            "Na": {"parent_oxide": "Na2O", "oxide_per_product_kg": 1.347},
            "Si": {"parent_oxide": "SiO2", "oxide_per_product_kg": 2.139},
        },
        available_oxide_kg={"Na": 10.0, "Si": 10.0},
        alpha={"Na": 0.5, "Si": 0.5},
    )
    na_only = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=1000.0,
    )
    assert result.status == "ok"
    assert "Si" not in result.diagnostic["evaporation_flux_kg_hr"]
    assert result.diagnostic["evaporation_flux_kg_hr"]["Na"] == (
        na_only.diagnostic["evaporation_flux_kg_hr"]["Na"]
    )
    refusal = result.diagnostic["missing_transport_parameters"]["Si"]
    assert refusal["status"] == "unavailable"
    assert refusal["refusal_type"] == "EvaporationFluxConfigurationError"

    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sim.melt.temperature_C = 1500.0
    original_dispatch = sim._dispatch_only

    def dispatch(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return result
        return original_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, "_dispatch_only", dispatch)
    monkeypatch.setattr(sim, "_freeze_gate_enabled", lambda: False)
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa={"Fe": 1.0},
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
    )
    flux = sim._calculate_evaporation(equilibrium)
    assert "Si" not in flux.species_kg_hr
    assert flux.species_kg_hr["Na"] > 0.0
    si_refusal = flux.carrier_authority_by_species["Si"]
    assert si_refusal["is_refused"] is True
    assert si_refusal["authority_level"] == "unavailable"
    assert si_refusal["refusal_code"] == "EvaporationFluxConfigurationError"

    single_channel_result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=1000.0,
        vapour_batch_flux_pressures_Pa={"Si": 100.0},
        molar_mass_kg_mol={"Si": 0.028085},
        stoich_by_species={
            "Si": {"parent_oxide": "SiO2", "oxide_per_product_kg": 2.139},
        },
        available_oxide_kg={"Si": 10.0},
        alpha={"Si": 0.5},
    )
    single_sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    single_sim.melt.temperature_C = 1500.0
    original_single_dispatch = single_sim._dispatch_only

    def dispatch_single(intent, *args, **kwargs):
        if intent is ChemistryIntent.EVAPORATION_FLUX:
            return single_channel_result
        return original_single_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(single_sim, "_dispatch_only", dispatch_single)
    monkeypatch.setattr(single_sim, "_freeze_gate_enabled", lambda: False)
    single_flux = single_sim._calculate_evaporation(equilibrium)
    assert single_flux.species_kg_hr == {}
    assert single_flux.carrier_authority_by_species["Si"]["is_refused"] is True

    report = target_species_yield_report(sim, target_species=("Na", "SiO"))
    assert report["targets"]["Na"]["yield_fraction"] is not None
    assert report["targets"]["SiO"]["yield_fraction"] is None
    assert "EvaporationFluxConfigurationError" in report["targets"]["SiO"]["reason"]
    products = classify_products(sim)
    assert products["metals_plus_O2"]["class_total_kg"] is None
    assert products["metals_plus_O2"]["flag"]["status"] == "unavailable"
    with pytest.raises(
        ObjectiveComputationError,
        match="EvaporationFluxConfigurationError",
    ):
        _metric_value("Si_kg", sim, {"Si": 1.0}, products)

    si_contract = next(
        contract
        for contract in completion_contracts_for_campaign(
            sim.setpoints, "C2A_continuous"
        )
        if contract.element == "Si"
    )
    with pytest.raises(
        CompletionContractBlocked,
        match="EvaporationFluxConfigurationError",
    ):
        vapor_contract_completeness(si_contract, AccountingQueries(sim))

    # A later successful hour cannot erase the incomplete earlier channel.
    snapshot = sim._make_snapshot()
    snapshot.evap_flux = flux
    sim.record.snapshots.append(snapshot)
    sim._last_evaporation_flux_diagnostic = {}
    report = target_species_yield_report(sim, target_species=("SiO",))
    assert report["targets"]["SiO"]["yield_fraction"] is None

    # This provider-backed hour has a positive Na peer and a typed unavailable
    # Si transport channel. In C2B, Si is the monitored species for this
    # fixture; the real simulator endpoint must hold instead of reading the
    # absent rate as a depleted zero.
    import copy

    from simulator.campaigns import CampaignManager
    from simulator.state import BatchRecord, EvaporationFlux, HourSnapshot

    endpoint_setpoints = copy.deepcopy(sim.setpoints)
    c2b_soft_endpoint = endpoint_setpoints["campaigns"]["C2B"]["soft_endpoint"]
    c2b_soft_endpoint.update({
        "species": "Si",
        "threshold_kg_hr": 0.1,
        "min_hold_hr": 1,
    })
    sim.campaign_mgr = CampaignManager(endpoint_setpoints)
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.campaign_hour = 8
    sim.melt.hour = 8
    flux = sim._calculate_evaporation(equilibrium)
    sim.record = BatchRecord(snapshots=[
        HourSnapshot(
            campaign=CampaignPhase.C2B,
            evap_flux=EvaporationFlux(
                total_kg_hr=0.2,
                species_kg_hr={"Si": 0.2},
            ),
        ),
    ])
    assert sim.campaign_mgr._evap_species_signal_armed(
        sim.record,
        CampaignPhase.C2B,
        "Si",
        0.1,
        current_rate=None,
    )
    si_notice = next(
        notice
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
        if notice.get("species") == "Si"
    )
    assert si_notice["kind"] == "vapour_batch_unresolved"
    assert si_notice["hour"] == 8
    assert flux.species_kg_hr["Na"] > 0.0
    assert sim._check_campaign_endpoint(flux) is False


@pytest.mark.parametrize(
    ("case", "species", "expected_reason"),
    (
        ("missing_molar_mass", "Unobtainium", "missing_molar_mass"),
        (
            "missing_stoichiometry",
            "Si",
            "invalid_evaporation_stoichiometry",
        ),
    ),
)
def test_provider_omission_requires_explicit_failure_to_be_unavailable(
    case,
    species,
    expected_reason,
):
    from types import SimpleNamespace

    from simulator.evaporation import (
        _record_unavailable_provider_flux_channels,
    )
    from simulator.state import EvaporationFlux

    if case == "missing_molar_mass":
        stoich = {
            "Na": {"parent_oxide": "Na2O", "oxide_per_product_kg": 1.347},
            "Unobtainium": {
                "parent_oxide": "Na2O",
                "oxide_per_product_kg": 1.0,
            },
        }
        result = _w3_result_with_controls(
            1.0,
            vapour_batch_flux_pressures_Pa={
                "Na": 100.0,
                "Unobtainium": 100.0,
            },
            molar_mass_kg_mol={"Na": 0.023},
            stoich_by_species=stoich,
            available_oxide_kg={"Na": 10.0, "Unobtainium": 10.0},
            alpha={"Na": 0.5, "Unobtainium": 0.5},
        )
    else:
        stoich = {
            "Na": {"parent_oxide": "Na2O", "oxide_per_product_kg": 1.347},
        }
        result = _w3_result_with_controls(
            1.0,
            vapour_batch_flux_pressures_Pa={"Na": 100.0, "Si": 100.0},
            molar_mass_kg_mol={"Na": 0.023, "Si": 0.028085},
            stoich_by_species=stoich,
            available_oxide_kg={"Na": 10.0, "Si": 10.0},
            alpha={"Na": 0.5, "Si": 0.5},
        )

    flux = EvaporationFlux(
        species_kg_hr=dict(result.diagnostic["evaporation_flux_kg_hr"])
    )
    overlay = {}
    unavailable = _record_unavailable_provider_flux_channels(
        SimpleNamespace(melt=SimpleNamespace(hour=5)),
        result.diagnostic,
        overlay,
        expected_species=("Na", species),
        flux=flux,
    )

    assert result.status == "ok"
    assert flux.species_kg_hr["Na"] > 0.0
    assert species not in flux.species_kg_hr
    if expected_reason is None:
        assert unavailable == {}
        assert overlay == {}
        assert species not in flux.carrier_authority_by_species
    else:
        assert unavailable == {species: expected_reason}
        assert overlay["notices"] == [{
            "kind": "vapour_batch_unresolved",
            "species": species,
            "hour": 5,
            "reason": expected_reason,
        }]
        assert flux.carrier_authority_by_species[species]["is_refused"] is True


def test_request_wide_provider_refusal_keeps_original_reason():
    from types import SimpleNamespace

    from simulator.evaporation import (
        EvaporationFluxRefusal,
        _provider_flux_outcome_refusal,
        _record_unavailable_provider_flux_channels,
    )

    result = _w3_result_with_controls(
        1.0,
        vapour_batch_flux_pressures_Pa={"Na": 100.0, "Si": 100.0},
        molar_mass_kg_mol={"Na": 0.023, "Si": 0.028085},
        stoich_by_species={
            "Na": {"parent_oxide": "Na2O", "oxide_per_product_kg": 1.347},
            "Si": {"parent_oxide": "SiO2", "oxide_per_product_kg": 2.139},
        },
        available_oxide_kg={"Na": 10.0, "Si": 10.0},
        alpha={"Na": 0.5, "Si": 0.5},
        melt_surface_area_m2=-1.0,
    )

    assert result.status == "refused"
    assert result.diagnostic["reason"] == "invalid_melt_surface_area_m2"
    assert "species" not in result.diagnostic
    overlay = {}
    unavailable = _record_unavailable_provider_flux_channels(
        SimpleNamespace(melt=SimpleNamespace(hour=5)),
        result.diagnostic,
        overlay,
        expected_species=("Na", "Si"),
        provider_status=result.status,
    )

    assert unavailable == {}
    assert overlay.get("notices", []) == []
    refusal = _provider_flux_outcome_refusal(
        result.status,
        result.diagnostic,
    )
    assert isinstance(refusal, EvaporationFluxRefusal)
    assert refusal.reason == "invalid_melt_surface_area_m2"


@pytest.mark.parametrize(
    ("species_id", "parent_oxide", "molar_mass"),
    (
        ("FeO_association_gas", "FeO", 0.0718440),
        ("NiO_gas", "NiO", 0.0746924),
        ("MnO_gas", "MnO", 0.070937044),
        ("CoO_gas", "CoO", 0.074932194),
    ),
)
@pytest.mark.xdist_group("serial")
def test_monoxide_diagnostic_upper_screen_has_explicit_transport_proxy(
    species_id,
    parent_oxide,
    molar_mass,
):
    result = _w3_result_with_controls(
        1.0,
        overhead_pressure_pa=1000.0,
        vapour_batch_flux_pressures_Pa={species_id: 100.0},
        molar_mass_kg_mol={species_id: molar_mass},
        stoich_by_species={
            species_id: {
                "parent_oxide": parent_oxide,
                "oxide_per_product_kg": 1.0,
                "O2_per_product_kg": 0.0,
            }
        },
        available_oxide_kg={species_id: 10.0},
        alpha={species_id: 1.0},
    )

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"][species_id] > 0.0
    assert species_id in result.diagnostic["evaporation_series_resistance"]
    assert "missing_transport_parameters" not in result.diagnostic


@pytest.mark.parametrize(
    "species_id",
    ("FeO_association_gas", "NiO_gas", "MnO_gas", "CoO_gas"),
)
def test_monoxide_flux_dormant_carriers_remain_pressure_observable_without_legacy_debit(
    vapor_pressure_data,
    species_id,
):
    alpha_by_species = _load_evaporation_alpha_by_species(vapor_pressure_data)

    assert alpha_by_species[species_id] == 0.0
    assert _legacy_evaporation_shadow_pressure_map(
        vapor_pressure_data,
        {species_id: 123.0},
    ) == {species_id: 123.0}


@pytest.mark.xdist_group("serial")
def test_provider_keeps_nonempty_computable_transport_set_when_flux_is_zero():
    # Free-molecular / vacuum path (overhead_pressure_pa default 0): continuum
    # gas film is off, so Chapman-Enskog parameters are not required. Si is
    # therefore computable alongside Na (pre-Bug-B Fuchs film required CE for
    # every species and excluded Si). Continuum CE failure is covered by
    # test_provider_refuses_missing_species_transport_parameters at 1000 Pa.
    result = _w3_result_with_controls(
        1.0,
        melt_surface_area_m2=0.0,
        vapour_batch_flux_pressures_Pa={"Na": 100.0, "Si": 100.0},
        molar_mass_kg_mol={"Na": 0.023, "Si": 0.028085},
        stoich_by_species={
            "Na": {
                "parent_oxide": "Na2O",
                "oxide_per_product_kg": 1.347,
                "O2_per_product_kg": 0.347,
            },
            "Si": {
                "parent_oxide": "SiO2",
                "oxide_per_product_kg": 2.139,
                "O2_per_product_kg": 1.139,
            },
        },
        available_oxide_kg={"Na": 10.0, "Si": 10.0},
        alpha={"Na": 0.5, "Si": 0.5},
    )

    assert result.status == "ok"
    assert result.diagnostic["evaporation_flux_kg_hr"] == {}
    assert set(result.diagnostic["evaporation_series_resistance"]) == {"Na", "Si"}
    assert "missing_transport_parameters" not in result.diagnostic
    assert result.diagnostic["authority_class"] == "upper-bound"
    assert result.warnings == ()


@pytest.mark.xdist_group("serial")
def test_provider_refuses_dict_axial_nan():
    result = _w3_result_with_controls({"axial": float("nan")})

    assert result.status == "refused"
    assert result.diagnostic["reason"] == "invalid_stir_factor"


@pytest.mark.xdist_group("serial")
def test_provider_refuses_dict_axial_negative():
    result = _w3_result_with_controls({"axial": -5.0})

    assert result.status == "refused"
    assert result.diagnostic["reason"] == "invalid_stir_factor"


@pytest.mark.xdist_group("serial")
def test_provider_clamps_dict_axial_over_max_to_ceiling():
    """``{"axial": 1000}`` saturates at the operator ceiling."""

    diagnostic = _w3_dispatch_with_stir({"axial": 1000.0})
    max_diagnostic = _w3_dispatch_with_stir({"axial": 10.0})
    assert diagnostic["axial_stir_clamped"] is True
    assert diagnostic["axial_stir_applied"] == pytest.approx(10.0)
    assert diagnostic["flux_kg_s_m2"] == pytest.approx(
        max_diagnostic["flux_kg_s_m2"], rel=1e-12
    )


@pytest.mark.xdist_group("serial")
def test_provider_validates_scalar_legacy_input_too():
    assert _w3_dispatch_with_stir(500.0)["axial_stir_applied"] == pytest.approx(10.0)
    for invalid in (float("nan"), float("inf"), -3.0):
        result = _w3_result_with_controls(invalid)
        assert result.status == "refused"
        assert result.diagnostic["reason"] == "invalid_stir_factor"


@pytest.mark.xdist_group("serial")
def test_provider_refuses_bool_input():
    for invalid in (True, False):
        result = _w3_result_with_controls(invalid)
        assert result.status == "refused"
        assert result.diagnostic["reason"] == "invalid_stir_factor"


@pytest.mark.parametrize("axis", ["axial", "radial"])
@pytest.mark.xdist_group("serial")
def test_provider_refuses_invalid_stir_on_both_axes(axis):
    result = _w3_result_with_controls({axis: -1.0})

    assert result.status == "refused"
    assert result.diagnostic["reason"] == "invalid_stir_factor"


@pytest.mark.xdist_group("serial")
def test_provider_canonical_path_is_idempotent_under_clamp():
    """An already-sanitised scalar (e.g., 6.0) must pass through the
    clamp untouched — the canonical sim path through
    ``simulator/evaporation.py::_pack_controls`` pre-clamps, so this
    second clamp is defense in depth, not a behaviour change. The
    applied axial value for stir=6 must stay exactly 6.0."""

    assert _w3_dispatch_with_stir(6.0)["axial_stir_applied"] == pytest.approx(6.0)
    assert _w3_dispatch_with_stir({"axial": 4.0})[
        "axial_stir_applied"
    ] == pytest.approx(4.0)


def test_lj_estimate_without_collision_mass_uses_request_mass():
    from simulator.condensation import (
        _chapman_enskog_d_ab_m2_s,
        _lennard_jones_collision_parameters,
        _resolve_lennard_jones_parameters,
    )

    request_mass_g_mol = 55.845
    parameters = _resolve_lennard_jones_parameters("Fe")
    parameters["molar_mass_g_mol"] = None
    species_params = _lennard_jones_collision_parameters(
        parameters,
        request_molar_mass_kg_per_mol=request_mass_g_mol / 1000.0,
    )
    assert species_params == (2.94, 6026.0, request_mass_g_mol)

    result = _series_resistance_evaporation_flux_kg_m2_s(
        species="Fe",
        P_eq_pa=2000.0,
        P_bulk_pa=0.0,
        T_surface_K=1600.0,
        molar_mass_kg_mol=request_mass_g_mol / 1000.0,
        alpha_i=0.5,
        pipe_diameter_m=0.12,
        overhead_pressure_pa=1000.0,
        carrier_gas="N2",
        T_gas_K=1600.0,
        species_params=species_params,
    )

    expected_diffusivity = _chapman_enskog_d_ab_m2_s(
        "Fe",
        1600.0,
        1000.0,
        carrier="N2",
        species_params=species_params,
    )
    assert result.d_ab_m2_s == expected_diffusivity
    assert result.flux_kg_s_m2 > 0.0
