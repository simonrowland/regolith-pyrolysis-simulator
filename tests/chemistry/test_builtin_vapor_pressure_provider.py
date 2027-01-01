"""Tests for the BuiltinVaporPressureProvider — first intent flip of
\\goal BUILTIN-ENGINE-EXTRACTION (#7).

Covers:

* Unit: the provider returns the same vapor pressures as the legacy
  :meth:`EquilibriumMixin._internal_analytical_equilibrium` for a known composition + T.
* Unit: the kernel filter actually scopes the provider's account view to
  the single declared account (``process.cleaned_melt``).
* Unit: capability profile declares ``VAPOR_PRESSURE`` only and is
  authoritative for it.
* Shadow parity: across a multi-step simulation run on lunar + Mars +
  asteroid feedstocks, the legacy ``_internal_analytical_equilibrium`` and the kernel
  dispatch agree species-by-species within 1e-9 Pa (relative + absolute
  floor). This is the parity gate that justified the flip; it stays in
  the suite as a regression guard against future intent flips that touch
  the same call site.
"""

from __future__ import annotations

import copy
import math
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from engines.antoine import _antoine_skip_notices_for_omitted_species
from engines.builtin import vapor_pressure as vapor_pressure_module
from engines.builtin._common import composition_wt_pct_from_account_view
from engines.builtin.vapor_pressure import (
    BuiltinVaporPressureProvider,
    VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG,
    VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_STATUS,
    VaporPressureComputationError,
    VaporPressureRangeError,
    _ELLINGHAM_THERMO,
    reconstructed_vapor_pressure_authority_limit,
    require_antoine_source_certified_temperature,
)
from simulator.equilibrium import EquilibriumMixin
from simulator.accounting.exceptions import AccountingError
from simulator.accounting.ledger import AtomLedger
from simulator.chemistry.ellingham_thermo import (
    ELLINGHAM_AUTHORITY_LIMIT_FLAG,
    ELLINGHAM_RECONSTRUCTED_AUTHORITY_FLAG,
    ellingham_delta_g_kj_per_mol_o2,
    ellingham_fit_extrapolation,
    ellingham_fit_range_K,
    ellingham_segment_for_temperature,
)
from simulator.chemistry import ellingham_graph
from simulator.chemistry import melt_activity
from simulator.chemistry.melt_activity import (
    MELT_OXIDE_ACTIVITY_COEFFICIENTS,
    MELT_OXIDE_IDEAL_ASSERTION_TIER,
    MELT_OXIDE_IDEAL_SOLUTION_MODEL,
    MELT_OXIDE_TABLE_GAMMA_MODEL,
    melt_oxide_activity,
    single_cation_mole_fractions,
    table_gamma_effective,
)
from simulator.chemistry.kernel import (
    ChemistryIntent,
    ChemistryKernel,
    IntentRequest,
    ProviderRegistry,
)
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.fe_redox import kress91_ferrous_feo_activity
from simulator.state import CampaignPhase, DecisionType
from tests.chemistry.conftest import _build_sim


_VP_TOLERANCE_REL = 1e-9
_VP_TOLERANCE_ABS_PA = 3e-7
_CA_RANGE_EXTRAPOLATION_T_K = 1713.0

# ---------------------------------------------------------------------------
# Ellingham flat-table provenance pins.
#
# Production ``ELLINGHAM_THERMO`` / ``_ELLINGHAM_THERMO`` is a multi-source
# keying/stoichiometry table. Authoritative dG(T) lives on
# ``ELLINGHAM_FIT_SEGMENTS``. This suite freezes each source group separately
# so (a) an undeclared new row fails the union equality, and (b) each row's
# source is readable at the assert site rather than being pasted into a
# misnamed "JANAF" mirror.
#
# Tuple shape: (dH_f kJ/mol_O2, dS_f kJ/(mol*K)/mol_O2, n_M, n_ox).
# ---------------------------------------------------------------------------

# Pin: v1c high-T linear refit of Chase 1998 NIST-JANAF 4th multiphase rows
# (Na-014, K-012, Fe-020, Cr-014, Mg-008, Ca-027, Al-096, O-043/Ti, Si, Mn-008
# era flat compatibility). Mn's *segmented* dG authority later moved onto a
# Pankratz primary-refit in ELLINGHAM_FIT_SEGMENTS; the flat row here remains
# the legacy Mn(l) keying tuple.
_V1C_JANAF_ELLINGHAM_ROWS: dict[str, tuple[float, float, float, float]] = {
    "Na": (-1135.130, -0.537417, 4, 2),
    "K": (-975.838, -0.520580, 4, 2),
    "Fe": (-538.946, -0.125272, 2, 2),
    "Cr": (-748.076, -0.168676, 4 / 3, 2 / 3),
    "Mg": (-1342.444, -0.336009, 2, 2),
    "Ca": (-1285.155, -0.222295, 2, 2),
    "Al": (-1126.073, -0.218805, 4 / 3, 2 / 3),
    "Ti": (-939.632, -0.177149, 1, 1),
    "Si": (-910.940, -0.182400, 1, 1),
    "Mn": (-794.540, -0.165650, 2, 2),
}

# Pin: t-006 / REF-058 Mah & Pankratz 1976 USBM Bulletin 668 NiO(s) formation
# table (Ni(s,l)+1/2 O2 = NiO(s), per-O2 conversion). Not JANAF; not CEA
# (NiO condensed is absent from the in-repo CEA extract).
_USBM_B668_ELLINGHAM_ROWS: dict[str, tuple[float, float, float, float]] = {
    "Ni": (-465.852, -0.167751, 2, 2),
}

# Pin: t-548 (326cca7) CEA primary-refit flat keying rows. Coefficients are
# the rounded mid-window ELLINGHAM_FIT_SEGMENTS pieces (endpoint-continuous
# linear fits through true NASA-9 CEA ΔG at segment endpoints). Source:
# data/literature/extracts/nasa-cea-thermo.yaml (McBride/Zehe/Gordon NASA
# TP-2002-211556 thermo.inp). Re-derived 2026-08-09 in
# docs-private/research/2026-08-09-b156-ellingham-mirror/.
#   Zr: Zr(b)+O2->ZrO2(II) 1445–2125 K piece
#   P:  (4/5)P(L)+O2->(1/5)P4O10(L) 1100–1650 K piece
#   Rb: 4 Rb(g)+O2->2 Rb2O(L) 1512.5–1650 K piece
#   Cs: 4 Cs(g)+O2->2 Cs2O(L) 1375–1650 K piece
_T548_CEA_PRIMARY_ELLINGHAM_ROWS: dict[str, tuple[float, float, float, float]] = {
    "Zr": (-1080.503, -0.173901, 1, 1),
    "Rb": (-852.249, -0.449638, 4, 2),
    "Cs": (-873.813, -0.458111, 4, 2),
    "P": (-584.140, -0.171105, 4 / 5, 1 / 5),
}

# Union of every declared source pin. Must equal production exactly: a new
# production row without a pin here, or a pin without a production row, fails.
_DECLARED_ELLINGHAM_PROVENANCE: dict[str, tuple[float, float, float, float]] = {
    **_V1C_JANAF_ELLINGHAM_ROWS,
    **_USBM_B668_ELLINGHAM_ROWS,
    **_T548_CEA_PRIMARY_ELLINGHAM_ROWS,
}


def test_ellingham_table_matches_declared_provenance():
    """No row enters production ELLINGHAM_THERMO without a declared, pinned source.

    Groups are frozen per source (v1c JANAF / USBM B668 / t-548 CEA primary).
    Their union must equal the production flat table exactly so provenance
    drift is visible at the assert site and an undeclared row still fails.
    """
    # Groups must be pairwise-disjoint — a species in two pins is a bug in
    # the freeze, not an allowed multi-source claim at this layer.
    janaf_keys = set(_V1C_JANAF_ELLINGHAM_ROWS)
    usbm_keys = set(_USBM_B668_ELLINGHAM_ROWS)
    cea_keys = set(_T548_CEA_PRIMARY_ELLINGHAM_ROWS)
    assert janaf_keys.isdisjoint(usbm_keys)
    assert janaf_keys.isdisjoint(cea_keys)
    assert usbm_keys.isdisjoint(cea_keys)
    assert janaf_keys | usbm_keys | cea_keys == set(_DECLARED_ELLINGHAM_PROVENANCE)

    assert _ELLINGHAM_THERMO == _DECLARED_ELLINGHAM_PROVENANCE
    assert EquilibriumMixin._ELLINGHAM_THERMO == _DECLARED_ELLINGHAM_PROVENANCE


@pytest.mark.parametrize(
    (
        "species",
        "fit_range_max_K",
        "expected_1600C",
        "expected_1800C",
        "expected_1900C",
    ),
    [
        # Na-013 liquid ΔfG rows (kJ/mol Na2O): 1800/1900 K
        # -95.974/-72.614; 2000/2100 K -49.488/-26.582;
        # 2100/2200 K -26.582/-3.886. Interpolate at the Celsius-derived
        # temperatures, then double onto the per-O2 reaction basis.
        ("Na", 3000.0, -157.772320, -65.464522, -19.959752),
        ("K", 2000.0, -9.06, 84.50, 131.26),
        ("Fe", 2600.0, -310.43, -289.09, -278.42),
        ("Mn", 2600.0, -484.25, -451.12, -434.56),
        ("Cr", 2600.0, -431.82, -397.96, -379.93),
        ("Si", 2600.0, -575.46, -537.21, -518.08),
    ],
)
def test_cf2lite_janaf_mbar_species_match_extended_anchor_window(
    species: str,
    fit_range_max_K: float,
    expected_1600C: float,
    expected_1800C: float,
    expected_1900C: float,
) -> None:
    # CF-2-lite anchors: NIST-JANAF/Chase 1998 table IDs cited in
    # simulator.chemistry.ellingham_thermo. Values are copied here so this is
    # an external-anchor check, not helper self-parity.
    assert ellingham_fit_range_K(species)[1] == pytest.approx(fit_range_max_K)
    assert ellingham_delta_g_kj_per_mol_o2(
        species,
        1600.0 + 273.15,
    ) == pytest.approx(expected_1600C, abs=0.02)
    assert ellingham_delta_g_kj_per_mol_o2(
        species,
        1800.0 + 273.15,
    ) == pytest.approx(expected_1800C, abs=0.02)
    assert ellingham_delta_g_kj_per_mol_o2(
        species,
        1900.0 + 273.15,
    ) == pytest.approx(expected_1900C, abs=0.02)


def test_cf2lite_ellingham_segments_use_phase_correct_high_t_basis() -> None:
    assert "Fe(gamma)" in ellingham_segment_for_temperature("Fe", 1600.0).phase_basis
    assert "Fe(delta)" in ellingham_segment_for_temperature("Fe", 1800.0).phase_basis
    assert "Fe(l)" in ellingham_segment_for_temperature("Fe", 1873.15).phase_basis
    assert "Si(s)" in ellingham_segment_for_temperature("Si", 1600.0).phase_basis
    assert "Si(l)" in ellingham_segment_for_temperature("Si", 1873.15).phase_basis
    assert "Mn(l)" in ellingham_segment_for_temperature("Mn", 1873.15).phase_basis
    assert "Cr(s)" in ellingham_segment_for_temperature("Cr", 2129.0).phase_basis
    assert "Cr(l)" in ellingham_segment_for_temperature("Cr", 2131.0).phase_basis
    assert ellingham_delta_g_kj_per_mol_o2("Cr", 2190.0) == pytest.approx(
        -376.818710,
        abs=1e-6,
    )

    extrapolation = ellingham_fit_extrapolation(
        1000.0,
        species="Mn",
        consumer="test",
    )
    assert extrapolation is not None
    assert extrapolation["authority_flag"] == ELLINGHAM_AUTHORITY_LIMIT_FLAG


# ---------------------------------------------------------------------------
# 1. Capability profile
# ---------------------------------------------------------------------------


def test_provider_declares_only_vapor_pressure_intent(vapor_pressure_data):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    profile = provider.capability_profile()

    assert profile.intents == frozenset({ChemistryIntent.VAPOR_PRESSURE})
    assert profile.is_authoritative_for == frozenset(
        {ChemistryIntent.VAPOR_PRESSURE}
    )
    # No other intent is authorised.
    for intent in ChemistryIntent:
        if intent is ChemistryIntent.VAPOR_PRESSURE:
            assert profile.is_authoritative(intent)
        else:
            assert not profile.is_authoritative(intent)


def test_provider_declares_only_cleaned_melt_account(vapor_pressure_data):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    profile = provider.capability_profile()
    assert profile.declared_accounts == frozenset({"process.cleaned_melt"})


def test_builtin_and_fallback_use_shared_gas_evaluator(
    monkeypatch,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.chemistry import openvapour

    original_evaluator = openvapour.evaluate_gas_row_Pa

    def species_by_row_identity(data):
        species_by_id = {}
        for section in ("metals", "oxide_vapors"):
            for species, row in (data.get(section, {}) or {}).items():
                species_by_id[id(row)] = species
                for key in (
                    "liquid_oxide_standard_reaction",
                    "gas_rail_standard_reaction",
                ):
                    nested = row.get(key)
                    if isinstance(nested, dict):
                        species_by_id[id(nested)] = species
        return species_by_id

    evaluations_by_species = {}

    def record_evaluation(row, *args, **kwargs):
        evaluation = original_evaluator(row, *args, **kwargs)
        evaluation = evaluation._replace(
            pressure_Pa=evaluation.pressure_Pa * 1.000001
        )
        species = getattr(row, "species_id", None)
        if species is None:
            species = provider_species_by_id.get(id(row))
        assert species is not None, f"unmatched gas row {row!r}"
        evaluations_by_species.setdefault(species, []).append(
            evaluation.pressure_Pa
        )
        return evaluation

    def assert_pressures_are_shared(published):
        for species, pressure in published.items():
            candidates = evaluations_by_species.get(species, ())
            assert candidates, f"{species} was published without a row evaluation"
            assert float(pressure) in candidates, (
                f"{species}: published {pressure!r}, evaluator returned "
                f"{candidates!r}"
            )

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    provider_species_by_id = species_by_row_identity(
        provider._vapor_pressure_data
    )
    monkeypatch.setattr(openvapour, "evaluate_gas_row_Pa", record_evaluation)
    requests = (
        (_request_for_oxide_at_T_K("Na2O", 1800.0), {"Na"}),
        (_mg_vapor_request_at_T_K(1800.0), {"Mg"}),
        (_ca_range_extrapolation_request(), {"Ca"}),
        (_si_only_vapor_request_at_T_K(1900.0), {"SiO"}),
        (_request_for_oxide_at_T_K("Cr2O3", 1800.0), {"CrO2"}),
    )
    evaluated_rails = set()
    for request, expected_species in requests:
        evaluations_by_species.clear()
        result = provider.dispatch(request)
        assert_pressures_are_shared(
            result.diagnostic["vapor_pressures_Pa"]
        )
        evaluated_rails.update(evaluations_by_species)
        assert expected_species & evaluations_by_species.keys()
    assert {"Na", "Mg", "Ca", "SiO", "CrO2"} <= evaluated_rails

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.temperature_C = 1500.0
    provider_species_by_id = species_by_row_identity(sim.vapor_pressures)
    evaluations_by_species.clear()
    fallback = sim._internal_analytical_equilibrium()
    assert_pressures_are_shared(fallback.vapor_pressures_Pa)

    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    alphamelts = AlphaMELTSBackend()
    alphamelts._vapor_pressure_table = {
        "K": {
            "fit_target": "pseudo_psat_backsolved_from_vaporock",
            "residual_dex": 1.4,
            "confidence_tier": "low",
            "antoine": {"A": 5.0, "B": 0.0, "C": 0.0},
        },
    }
    provider_species_by_id = species_by_row_identity(
        {"metals": alphamelts._vapor_pressure_table}
    )
    evaluations_by_species.clear()
    alphamelts_pressures = alphamelts._activities_times_antoine(
        1600.0,
        {"K2O": 0.5},
        {"K2O": 1.0},
    )
    assert_pressures_are_shared(alphamelts_pressures)


def test_alphamelts_legacy_reference_keeps_log10_308_ceiling():
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend

    backend = AlphaMELTSBackend()
    backend._vapor_pressure_table = {
        "K": {
            "fit_target": "pseudo_psat_backsolved_from_vaporock",
            "residual_dex": 1.4,
            "confidence_tier": "low",
            "antoine": {"A": 308.1, "B": 0.0, "C": 0.0},
        },
    }

    assert backend._activities_times_antoine(
        1600.0,
        {"K2O": 0.5},
        {"K2O": 1.0},
    ) == {}


@pytest.mark.parametrize("caller", ("provider", "equilibrium"))
def test_gas_evaluator_rejects_overflowing_oxygen_factor_for_legacy_callers(
    caller,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    legacy_data = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data))
    row = legacy_data["oxide_vapors"]["SiO"]
    row["pO2_exponent"] = -1000.0
    row["pO2_reference_bar"] = 1.0

    if caller == "provider":
        provider = BuiltinVaporPressureProvider(legacy_data)
        request = _request_for_oxide_at_T_K("SiO2", 1800.0)
        with pytest.raises(
            vapor_pressure_module.VaporPressureComputationError,
            match=(
                r"vapor_pressure_nonfinite: species=SiO "
                r"field=P_eq_pO2 value=inf"
            ),
        ) as provider_error:
            provider.dispatch(request)
        assert isinstance(
            provider_error.value,
            vapor_pressure_module.VaporPressureComputationError,
        )
        assert isinstance(provider_error.value, OverflowError)
        assert str(provider_error.value) == (
            "vapor_pressure_nonfinite: species=SiO "
            "field=P_eq_pO2 value=inf"
        )
        return

    sim = _build_sim(
        "lunar_mare_low_ti",
        legacy_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.vapor_pressures = legacy_data
    sim.melt.temperature_C = 1800.0 - 273.15
    with pytest.raises(OverflowError) as equilibrium_error:
        sim._internal_analytical_equilibrium()
    assert type(equilibrium_error.value) is OverflowError
    assert equilibrium_error.value.args == (34, "Result too large")
    assert str(equilibrium_error.value) == "(34, 'Result too large')"


def test_standard_reaction_product_overflow_keeps_exact_base_error_type(
    vapor_pressure_data,
    monkeypatch,
):
    from engines.builtin.vapor_pressure import VaporPressureComputationError
    from simulator import equilibrium as equilibrium_module
    from simulator.chemistry.melt_activity import MeltOxideActivity
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    legacy_data = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data))
    row = legacy_data["metals"]["K"]
    row["fit_target"] = "standard_reaction_term"
    row["antoine"] = {"A": 100.0, "B": 0.0, "C": 0.0}
    row["pO2_exponent"] = -30.0
    row["pO2_reference_bar"] = 1.0
    legacy_data["metals"] = {"K": row}
    legacy_data["oxide_vapors"] = {}

    def unit_activity(oxide, *args, **kwargs):
        return MeltOxideActivity(
            parent_oxide=oxide,
            single_cation_component=oxide,
            gamma=1.0,
            x_single_cation=1.0,
            activity=1.0,
            citation="typed multiplication overflow regression",
        )

    monkeypatch.setattr(
        equilibrium_module, "melt_oxide_activity", unit_activity
    )
    model = _LegacyInternalAnalyticalModel(
        legacy_data,
        melt=_SingleOxideMelt("K2O", temperature_K=1800.0),
    )

    with pytest.raises(VaporPressureComputationError) as error:
        model._internal_analytical_equilibrium()

    assert type(error.value) is VaporPressureComputationError
    assert str(error.value) == (
        "vapor_pressure_nonfinite: species=K "
        "field=P_effective_pO2 value=inf"
    )


def _half_activity(parent_oxide, *args, **kwargs):
    from simulator.chemistry.melt_activity import MeltOxideActivity

    return MeltOxideActivity(
        parent_oxide=parent_oxide,
        single_cation_component=parent_oxide,
        gamma=1.0,
        x_single_cation=0.5,
        activity=0.5,
        citation="final product overflow regression",
    )


@pytest.mark.parametrize(
    ("caller", "oxygen_power", "expected"),
    [
        ("provider", -1000.0, "P_eq_standard_reaction value=nan"),
        ("provider", 0.0, "P_eq_standard_reaction value=inf"),
        ("equilibrium", -1000.0, "P_effective_activity value=inf"),
        ("equilibrium", 0.0, "P_effective_activity value=inf"),
        ("equilibrium", "bad", "P_effective_activity value=inf"),
    ],
)
def test_standard_reaction_product_check_order(
    caller,
    oxygen_power,
    expected,
    vapor_pressure_data,
    monkeypatch,
):
    from simulator import equilibrium
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    legacy_data = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data))
    row = legacy_data["metals"]["K"]
    row["fit_target"] = "standard_reaction_term"
    row["antoine"] = {"A": 308.0, "B": 0.0, "C": 0.0}
    row["oxide_activity_exponent"] = -2.0
    row["pO2_exponent"] = oxygen_power
    row["pO2_reference_bar"] = 1.0e-30
    legacy_data["metals"] = {"K": row}
    legacy_data["oxide_vapors"] = {}

    monkeypatch.setattr(
        vapor_pressure_module, "_high_t_activity_for_parent", _half_activity
    )
    monkeypatch.setattr(equilibrium, "melt_oxide_activity", _half_activity)

    with pytest.raises(
        vapor_pressure_module.VaporPressureComputationError
    ) as error:
        if caller == "provider":
            BuiltinVaporPressureProvider(legacy_data).dispatch(
                _request_for_oxide_at_T_K("K2O", 1800.0)
            )
        else:
            _LegacyInternalAnalyticalModel(
                legacy_data, melt=_SingleOxideMelt("K2O", temperature_K=1800.0)
            )._internal_analytical_equilibrium()

    assert type(error.value) is vapor_pressure_module.VaporPressureComputationError
    assert str(error.value) == (
        "vapor_pressure_nonfinite: species=K "
        f"field={expected}"
    )


@pytest.mark.parametrize(
    ("valid_range", "include_valid_temperature", "expected_range_text"),
    (
        ([1000, 1700], False, "[1000, 1700]"),
        ([1000, 1700], True, "[1000, 1700]"),
        ((1000, 1700), False, "(1000, 1700)"),
    ),
    ids=("valid-range-only", "both-range-fields", "tuple-range"),
)
def test_equilibrium_oxide_vapor_keeps_base_range_metadata(
    vapor_pressure_data,
    monkeypatch,
    valid_range,
    include_valid_temperature,
    expected_range_text,
):
    from simulator import equilibrium as equilibrium_module
    from simulator.chemistry.melt_activity import MeltOxideActivity
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    legacy_data = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data))
    row = legacy_data["oxide_vapors"]["SiO"]
    row["valid_range_K"] = valid_range
    if include_valid_temperature:
        row["valid_temperature_K"] = [1000, 2000]
    legacy_data["metals"] = {}
    legacy_data["oxide_vapors"] = {"SiO": row}

    def unit_activity(oxide, *args, **kwargs):
        return MeltOxideActivity(
            parent_oxide=oxide,
            single_cation_component=oxide,
            gamma=1.0,
            x_single_cation=1.0,
            activity=1.0,
            citation="base range metadata regression",
        )

    monkeypatch.setattr(
        equilibrium_module, "melt_oxide_activity", unit_activity
    )
    result = _LegacyInternalAnalyticalModel(
        legacy_data,
        melt=_SingleOxideMelt("SiO2", temperature_K=1800.0),
    )._internal_analytical_equilibrium()

    expected_warning = (
        "SiO oxide-vapor Antoine fit extrapolated beyond "
        f"valid_range_K {expected_range_text} at 1800.00 K"
    )
    assert expected_warning in result.warnings
    assert result.vapor_pressures_source["SiO"].startswith(
        "builtin_extrapolation_limited"
    )
    notice = result.diagnostics["extrapolated_beyond_valid_range_K"]["SiO"]
    assert notice["reason"] == "out_of_domain_marked"
    assert notice["valid_range_K"] == (1000.0, 1700.0)


@pytest.mark.parametrize("range_key", ["valid_range_K", "valid_temperature_K"])
@pytest.mark.parametrize("rail", ("oxide-vapor", "liquid-oxide", "gas-rail"))
def test_provider_legacy_rails_keep_base_valid_range_selection(
    vapor_pressure_data,
    monkeypatch,
    rail,
    range_key,
):
    from simulator.chemistry.melt_activity import MeltOxideActivity
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    legacy_data = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data))

    def unit_activity(parent_oxide, *args, **kwargs):
        return MeltOxideActivity(
            parent_oxide=parent_oxide,
            single_cation_component=parent_oxide,
            gamma=1.0,
            x_single_cation=1.0,
            activity=1.0,
            citation="legacy range metadata regression",
        )

    monkeypatch.setattr(
        vapor_pressure_module, "_high_t_activity_for_parent", unit_activity
    )
    if rail == "oxide-vapor":
        species = "SiO"
        parent_oxide = "SiO2"
        row = legacy_data["oxide_vapors"][species]
        reaction = row
        legacy_data["metals"] = {}
        legacy_data["oxide_vapors"] = {species: row}
        request = _request_for_oxide_at_T_K(parent_oxide, 1800.0)
    elif rail == "liquid-oxide":
        species = "Al"
        parent_oxide = "Al2O3"
        row = legacy_data["metals"][species]
        reaction = row["liquid_oxide_standard_reaction"]
        legacy_data["metals"] = {species: row}
        legacy_data["oxide_vapors"] = {}
        request = _request_for_oxide_at_T_K(parent_oxide, 1800.0)
    else:
        species = "Mg"
        parent_oxide = "MgO"
        row = legacy_data["metals"][species]
        reaction = row["gas_rail_standard_reaction"]
        reaction["status"] = "active"
        reaction["authoritative"] = True
        row.pop(vapor_pressure_module.RECONSTRUCTED_VAPOR_PRESSURE_SEGMENT_KEY, None)
        legacy_data["metals"] = {species: row}
        legacy_data["oxide_vapors"] = {}
        request = _mg_vapor_request_at_T_K(1800.0)

    reaction.pop("valid_range_K", None)
    reaction["valid_temperature_K"] = [1000, 2000]
    reaction[range_key] = [1000, 1700]
    extrapolated = range_key == "valid_range_K"
    result = BuiltinVaporPressureProvider(legacy_data).dispatch(request)

    assert result.status == "ok"
    assert any(
        warning.startswith(f"{species} ")
        and "valid_range_K [1000, 1700]" in warning
        for warning in result.warnings
    ) is extrapolated
    source = result.diagnostic["vapor_pressures_source"][species]
    assert ("extrapolated_beyond_valid_range_K" in source) is extrapolated


@pytest.mark.parametrize("caller", ["provider", "equilibrium"])
def test_scalar_sidecar_range_fails_before_reference_overflow(
    vapor_pressure_data, caller
):
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    row = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data)["metals"]["Al"])
    reaction = row["liquid_oxide_standard_reaction"]
    reaction["valid_range_K"] = 1700
    reaction["antoine"] = {"A": 400.0, "B": 0.0, "C": 0.0}
    data = {"metals": {"Al": row}, "oxide_vapors": {}}
    with pytest.raises(TypeError, match="object of type 'int' has no len"):
        if caller == "provider":
            BuiltinVaporPressureProvider(data).dispatch(
                _request_for_oxide_at_T_K("Al2O3", 1800.0)
            )
        else:
            _LegacyInternalAnalyticalModel(
                data, melt=_SingleOxideMelt("Al2O3", temperature_K=1800.0)
            )._internal_analytical_equilibrium()


def test_provider_ignores_malformed_sidecar_range_before_reference_overflow(
    vapor_pressure_data,
):
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    legacy_data = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data))
    row = legacy_data["metals"]["Al"]
    reaction = row["liquid_oxide_standard_reaction"]
    reaction["valid_range_K"] = ["bad", 1700]
    reaction["antoine"] = {"A": 400.0, "B": 0.0, "C": 0.0}
    legacy_data["metals"] = {"Al": row}
    legacy_data["oxide_vapors"] = {}
    provider = BuiltinVaporPressureProvider(legacy_data)

    with pytest.raises(
        vapor_pressure_module.VaporPressureNumericalOverflowError,
        match=(
            r"species=Al field=P_reference_liquid_oxide_"
            r"standard_reaction_Pa log_pressure=400\.0"
        ),
    ) as error:
        provider.dispatch(_request_for_oxide_at_T_K("Al2O3", 1800.0))

    assert type(error.value) is vapor_pressure_module.VaporPressureNumericalOverflowError


def test_gas_evaluator_preserves_missing_compiled_status_values():
    from types import SimpleNamespace

    from simulator.chemistry.openvapour import evaluate_gas_row_Pa

    class CompiledRow:
        activity_exponent = 0.0
        pO2_exponent = 0.0
        oxygen_fugacity_channel = None

        def evaluate(self, _temperature_K, **_kwargs):
            return SimpleNamespace(
                pressure_pa=1.0,
                out_of_range=False,
                status=None,
                acquisition_flag=None,
                extrapolation_notice=None,
            )

    result = evaluate_gas_row_Pa(
        CompiledRow(),
        1500.0,
        activity_callback=lambda: 1.0,
        oxygen_channels_bar={},
        reference_pressure_kind="compiled_catalog",
    )
    assert result.status is None
    assert result.acquisition_flag is None


def test_gas_evaluator_reports_reference_pressure_kind():
    from simulator.chemistry.openvapour import evaluate_gas_row_Pa

    row = {"species": "Mg", "antoine": {"A": 1.0, "B": 0.0, "C": 0.0}}
    standard = evaluate_gas_row_Pa(
        row,
        1000.0,
        activity_callback=lambda: 1.0,
        oxygen_channels_bar={},
        reference_pressure_Pa=100000.0,
        reference_pressure_kind="standard_pressure",
        species="Mg",
    )
    antoine = evaluate_gas_row_Pa(
        row,
        1000.0,
        activity_callback=lambda: 1.0,
        oxygen_channels_bar={},
        reference_pressure_kind="antoine",
        species="Mg",
    )

    assert standard.reference_pressure_kind == "standard_pressure"
    assert antoine.reference_pressure_kind == "antoine"

    with pytest.raises(TypeError, match="reference_pressure_kind"):
        evaluate_gas_row_Pa(
            row,
            1000.0,
            activity_callback=lambda: 1.0,
            oxygen_channels_bar={},
        )


@pytest.mark.parametrize("temperature_K", [0.0, -1.0, math.nan, math.inf])
def test_gas_evaluator_refuses_nonpositive_or_nonfinite_temperature(temperature_K):
    from simulator.chemistry.openvapour import (
        GasRowReferencePressureRefusal,
        evaluate_gas_row_Pa,
    )

    with pytest.raises(
        GasRowReferencePressureRefusal,
        match="temperature_K must be finite and positive",
    ):
        evaluate_gas_row_Pa(
            {"species": "Mg", "antoine": {"A": 1.0, "B": 0.0, "C": 0.0}},
            temperature_K,
            activity_callback=lambda: 1.0,
            oxygen_channels_bar={},
            reference_pressure_kind="antoine",
            species="Mg",
        )


@pytest.mark.parametrize(
    ("reference_bar", "expected_pressure_Pa"),
    [(None, 10.0), ("", 10.0), ("0", 1.0e31), (0.0, 10.0)],
    ids=("null", "empty", "numeric-string-zero", "numeric-zero"),
)
def test_legacy_gas_evaluator_preserves_oxygen_reference_coercion_and_floor(
    reference_bar, expected_pressure_Pa
):
    from simulator.chemistry.openvapour import evaluate_gas_row_Pa

    result = evaluate_gas_row_Pa(
        {
            "species": "Mg",
            "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
            "pO2_exponent": 1.0,
            "pO2_reference_bar": reference_bar,
        },
        1000.0,
        activity_callback=lambda: 1.0,
        oxygen_channels_bar={"pO2": 0.1},
        reference_pressure_kind="antoine",
        species="Mg",
    )

    assert result.pressure_Pa == pytest.approx(expected_pressure_Pa)


@pytest.mark.parametrize("temperature_K", [0.0, -1.0, math.nan, math.inf])
def test_compiled_gas_evaluator_preserves_catalog_temperature_error_type(
    vapor_pressure_data, temperature_K
):
    from simulator.chemistry.openvapour import evaluate_gas_row_Pa
    from simulator.vapour_rail.catalog import CatalogCompileError

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    compiled_row = provider._vapour_rail_catalog.evaluator_for_hot_train("SiO")

    with pytest.raises(
        CatalogCompileError, match="temperature_K must be finite and positive"
    ):
        evaluate_gas_row_Pa(
            compiled_row,
            temperature_K,
            activity_callback=lambda: 1.0,
            oxygen_channels_bar={"transport_headspace": 1.0e-9},
            reference_pressure_kind="compiled_catalog",
            species="SiO",
        )


def test_provider_legacy_k_standard_reaction_keeps_reference_overflow_field(
    vapor_pressure_data, monkeypatch,
):
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view
    from simulator.chemistry.melt_activity import MeltOxideActivity

    legacy_data = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data))
    legacy_data["metals"]["K"]["antoine"] = {
        "A": 400.0,
        "B": 0.0,
        "C": 0.0,
    }

    def low_activity(parent_oxide, *args, **kwargs):
        return MeltOxideActivity(
            parent_oxide=parent_oxide,
            single_cation_component=parent_oxide,
            gamma=1.0,
            x_single_cation=1e-10,
            activity=1e-10,
            citation="low-activity overflow regression",
        )

    monkeypatch.setattr(
        vapor_pressure_module, "_high_t_activity_for_parent", low_activity
    )
    provider = BuiltinVaporPressureProvider(legacy_data)

    with pytest.raises(
        vapor_pressure_module.VaporPressureNumericalOverflowError,
        match=r"species=K field=P_reference_Pa log_pressure=400\.0",
    ) as reference_error:
        provider.dispatch(_request_for_oxide_at_T_K("K2O", 1500.0))
    assert type(reference_error.value) is (
        vapor_pressure_module.VaporPressureNumericalOverflowError
    )
    assert str(reference_error.value) == (
        "vapor_pressure_numerical_overflow: species=K "
        "field=P_reference_Pa log_pressure=400.0"
    )


@pytest.mark.parametrize(
    (
        "rail",
        "species",
        "parent_oxide",
        "field",
        "base_behavior",
        "candidate_behavior",
    ),
    (
        (
            "equilibrium-standard",
            "K",
            "K2O",
            "P_reference_Pa",
            "VaporPressureNumericalOverflowError: field=P_reference_Pa log_pressure=400.0",
            "VaporPressureNumericalOverflowError: field=P_reference_Pa log_pressure=400.0",
        ),
        (
            "equilibrium-liquid-oxide",
            "Al",
            "Al2O3",
            "P_reference_liquid_oxide_standard_reaction_Pa",
            "VaporPressureNumericalOverflowError: "
            "field=P_reference_liquid_oxide_standard_reaction_Pa log_pressure=400.0",
            "VaporPressureNumericalOverflowError: "
            "field=P_reference_liquid_oxide_standard_reaction_Pa log_pressure=400.0",
        ),
        (
            "equilibrium-oxide-vapor",
            "SiO",
            "SiO2",
            "P_sat",
            "VaporPressureNumericalOverflowError: field=P_sat log_pressure=400.0",
            "VaporPressureNumericalOverflowError: field=P_sat log_pressure=400.0",
        ),
        (
            "provider-liquid-oxide",
            "Al",
            "Al2O3",
            "P_reference_liquid_oxide_standard_reaction_Pa",
            "VaporPressureNumericalOverflowError: "
            "field=P_reference_liquid_oxide_standard_reaction_Pa log_pressure=400.0",
            "VaporPressureNumericalOverflowError: "
            "field=P_reference_liquid_oxide_standard_reaction_Pa log_pressure=400.0",
        ),
        (
            "provider-gas-rail",
            "Mg",
            "MgO",
            "P_reference_gas_rail_standard_reaction_Pa",
            "VaporPressureNumericalOverflowError: "
            "field=P_reference_gas_rail_standard_reaction_Pa log_pressure=400.0",
            "VaporPressureNumericalOverflowError: "
            "field=P_reference_gas_rail_standard_reaction_Pa log_pressure=400.0",
        ),
        (
            "equilibrium-condensed-metal",
            "Al",
            "Al2O3",
            "P_reference_Pa",
            "VaporPressureNumericalOverflowError: field=P_reference_Pa log_pressure=400.0",
            "VaporPressureNumericalOverflowError: field=P_reference_Pa log_pressure=400.0",
        ),
        (
            "provider-condensed-metal",
            "Al",
            "Al2O3",
            "P_reference_Pa",
            "VaporPressureNumericalOverflowError: field=P_reference_Pa log_pressure=400.0",
            "VaporPressureNumericalOverflowError: field=P_reference_Pa log_pressure=400.0",
        ),
        (
            "equilibrium-oxide-vapor-bad-exponent",
            "SiO",
            "SiO2",
            "P_sat",
            "VaporPressureNumericalOverflowError: field=P_sat log_pressure=400.0",
            "VaporPressureNumericalOverflowError: field=P_sat log_pressure=400.0",
        ),
        (
            "equilibrium-gas-rail-bad-exponent",
            "Mg",
            "MgO",
            "P_reference_gas_rail_standard_reaction_Pa",
            "VaporPressureNumericalOverflowError: "
            "field=P_reference_gas_rail_standard_reaction_Pa log_pressure=400.0",
            "VaporPressureNumericalOverflowError: "
            "field=P_reference_gas_rail_standard_reaction_Pa log_pressure=400.0",
        ),
    ),
)
def test_low_activity_reference_overflow_matches_base_order_on_each_rail(
    vapor_pressure_data,
    monkeypatch,
    rail,
    species,
    parent_oxide,
    field,
    base_behavior,
    candidate_behavior,
):
    """Base reference errors precede activity/exponent handling on each rail."""
    from engines.builtin.vapor_pressure import VaporPressureNumericalOverflowError
    from simulator import equilibrium as equilibrium_module
    from simulator.chemistry.melt_activity import MeltOxideActivity
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    legacy_data = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data))
    coefficients = {"A": 400.0, "B": 0.0, "C": 0.0}
    expected = (
        f"vapor_pressure_numerical_overflow: species={species} "
        f"field={field} log_pressure=400.0"
    )

    activity_value = (
        1.0 if rail == "equilibrium-gas-rail-bad-exponent" else 1e-10
    )

    def low_activity(oxide, *args, **kwargs):
        return MeltOxideActivity(
            parent_oxide=oxide,
            single_cation_component=oxide,
            gamma=1.0,
            x_single_cation=activity_value,
            activity=activity_value,
            citation="reference-before-activity regression",
        )

    if rail == "equilibrium-standard":
        row = legacy_data["metals"][species]
        row["fit_target"] = "standard_reaction_term"
        row["antoine"] = coefficients
        legacy_data["metals"] = {species: row}
        legacy_data["oxide_vapors"] = {}
    elif rail == "equilibrium-liquid-oxide":
        row = legacy_data["metals"][species]
        row["fit_target"] = "pure_component_psat"
        row["liquid_oxide_standard_reaction"] = {
            **(row.get("liquid_oxide_standard_reaction") or {}),
            "antoine": coefficients,
        }
        legacy_data["metals"] = {species: row}
        legacy_data["oxide_vapors"] = {}
    elif rail in (
        "equilibrium-oxide-vapor",
        "equilibrium-oxide-vapor-bad-exponent",
    ):
        row = legacy_data["oxide_vapors"][species]
        row["antoine"] = coefficients
        if rail.endswith("bad-exponent"):
            row["oxide_activity_exponent"] = "bad"
        legacy_data["metals"] = {}
        legacy_data["oxide_vapors"] = {species: row}
    elif rail == "provider-liquid-oxide":
        row = legacy_data["metals"][species]
        row["fit_target"] = "pure_component_psat"
        row["liquid_oxide_standard_reaction"] = {
            **(row.get("liquid_oxide_standard_reaction") or {}),
            "antoine": coefficients,
        }
        legacy_data["metals"] = {species: row}
        legacy_data["oxide_vapors"] = {}
    elif rail in (
        "equilibrium-condensed-metal",
        "provider-condensed-metal",
    ):
        row = legacy_data["metals"][species]
        row["fit_target"] = "pure_component_psat"
        row["antoine"] = coefficients
        row["pure_component_antoine"] = coefficients
        row.pop("liquid_oxide_standard_reaction", None)
        row.pop("gas_rail_standard_reaction", None)
        row.pop(
            vapor_pressure_module.RECONSTRUCTED_VAPOR_PRESSURE_SEGMENT_KEY,
            None,
        )
        legacy_data["metals"] = {species: row}
        legacy_data["oxide_vapors"] = {}
    elif rail == "equilibrium-gas-rail-bad-exponent":
        row = legacy_data["metals"][species]
        row["fit_target"] = "pure_component_psat"
        row.pop(
            vapor_pressure_module.RECONSTRUCTED_VAPOR_PRESSURE_SEGMENT_KEY,
            None,
        )
        row["gas_rail_standard_reaction"] = {
            **(row.get("gas_rail_standard_reaction") or {}),
            "status": "active",
            "authoritative": True,
            "antoine": coefficients,
            "oxide_activity_exponent": "bad",
        }
        legacy_data["metals"] = {species: row}
        legacy_data["oxide_vapors"] = {}
    else:
        row = legacy_data["metals"][species]
        row["fit_target"] = "pure_component_psat"
        row.pop(
            vapor_pressure_module.RECONSTRUCTED_VAPOR_PRESSURE_SEGMENT_KEY,
            None,
        )
        row["gas_rail_standard_reaction"] = {
            **(row.get("gas_rail_standard_reaction") or {}),
            "status": "active",
            "authoritative": True,
            "antoine": coefficients,
        }
        legacy_data["metals"] = {species: row}
        legacy_data["oxide_vapors"] = {}

    if rail.startswith("equilibrium-"):
        monkeypatch.setattr(
            equilibrium_module, "melt_oxide_activity", low_activity
        )
        model = _LegacyInternalAnalyticalModel(
            legacy_data,
            melt=_SingleOxideMelt(parent_oxide, temperature_K=1800.0),
        )
        evaluate = model._internal_analytical_equilibrium
    else:
        monkeypatch.setattr(
            vapor_pressure_module, "_high_t_activity_for_parent", low_activity
        )
        provider = BuiltinVaporPressureProvider(legacy_data)
        if rail == "provider-gas-rail":
            evaluate = lambda: provider.dispatch(
                _mg_vapor_request_at_T_K(1800.0)
            )
        else:
            evaluate = lambda: provider.dispatch(
                _request_for_oxide_at_T_K(parent_oxide, 1800.0)
            )

    with pytest.raises(VaporPressureNumericalOverflowError) as error:
        evaluate()
    # The base raised this exact typed overflow before the activity skip;
    # preserve its exception type, payload and OverflowError catchability.
    assert type(error.value) is VaporPressureNumericalOverflowError
    assert isinstance(error.value, OverflowError)
    assert str(error.value) == expected
    observed = (
        f"{type(error.value).__name__}: "
        f"field={str(error.value).split('field=', 1)[1]}"
    )
    assert observed == base_behavior
    assert observed == candidate_behavior


def test_t622_request_and_builtin_provider_share_one_domain_policy_callable() -> None:
    from simulator.vapour_rail import request as request_module
    from simulator.vapour_rail.domain_policy import declared_domain_transition

    assert vapor_pressure_module.declared_domain_transition is declared_domain_transition
    assert request_module.declared_domain_transition is declared_domain_transition


def _ca_range_extrapolation_request() -> IntentRequest:
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"CaO": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=_CA_RANGE_EXTRAPOLATION_T_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )


def _mg_vapor_request_at_T_K(temperature_K: float) -> IntentRequest:
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"MgO": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )


def _mn_vapor_request_at_T_K(temperature_K: float) -> IntentRequest:
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"MnO": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )


def _co_vapor_request_at_T_K(temperature_K: float) -> IntentRequest:
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"CoO": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )


def _request_for_oxide_at_T_K(oxide: str, temperature_K: float) -> IntentRequest:
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {oxide: 1.0}},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )


def _set_antoine_a(coefficients, a_value):
    if a_value is None:
        coefficients.pop("A", None)
    else:
        coefficients["A"] = a_value


class _RepeatedItems(dict):
    def items(self):
        yield from super().items()
        yield from super().items()


def _assert_antoine_skip_notice(
    warnings,
    *,
    species: str,
    site: str,
    reason: str,
    temperature_K: float,
) -> None:
    expected = (
        "antoine_species_skipped: "
        f"species={species} site={site} reason={reason} "
        f"temperature_K={temperature_K:.3f}"
    )
    assert warnings.count(expected) == 1


def _assert_antoine_skip_or_finite_intercept_pressure(
    result,
    *,
    species: str,
    site: str,
    a_value: float | None,
    reason: str,
    temperature_K: float,
) -> None:
    diagnostic = getattr(result, "diagnostic", None)
    pressures = (
        diagnostic["vapor_pressures_Pa"]
        if diagnostic is not None
        else result.vapor_pressures_Pa
    )
    if a_value is None:
        _assert_antoine_skip_notice(
            result.warnings,
            species=species,
            site=site,
            reason=reason,
            temperature_K=temperature_K,
        )
        assert species not in pressures
        return

    assert a_value <= 0.0
    assert species in pressures
    assert math.isfinite(float(pressures[species])) and pressures[species] > 0.0
    assert not any(
        notice.startswith(
            f"antoine_species_skipped: species={species} site={site} "
        )
        for notice in result.warnings
    )


@pytest.mark.parametrize(
    "pressure",
    (0.0, -1.0, float("nan"), float("inf"), None),
    ids=("zero", "negative", "nan", "infinity", "unavailable"),
)
def test_antoine_skip_notice_requires_finite_positive_resolved_pressure(
    pressure,
) -> None:
    notice = (
        "antoine_species_skipped: species=Fe "
        "site=equilibrium.internal_analytical.metal_antoine "
        "reason=missing_antoine_A temperature_K=2250.000"
    )

    assert _antoine_skip_notices_for_omitted_species(
        [notice],
        {"Fe": pressure},
    ) == [notice]


def test_antoine_skip_notice_is_removed_for_finite_positive_resolved_pressure():
    notice = (
        "antoine_species_skipped: species=Fe "
        "site=equilibrium.internal_analytical.metal_antoine "
        "reason=missing_antoine_A temperature_K=2250.000"
    )

    assert _antoine_skip_notices_for_omitted_species(
        [notice],
        {"Fe": 1.0},
    ) == []


@pytest.mark.parametrize(
    ("a_value", "reason"),
    ((None, "missing_antoine_A"), (-1.0, "nonpositive_antoine_A")),
    ids=("missing-A", "nonpositive-A"),
)
def test_builtin_provider_reports_skipped_metal_antoine_A(
    vapor_pressure_data, a_value, reason
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    row = data["metals"]["Na"]
    row["fit_target"] = "pure_component_psat"
    row.pop("pure_component_antoine", None)
    row["antoine"] = {"B": 0.0, "C": 0.0}
    _set_antoine_a(row["antoine"], a_value)

    provider = BuiltinVaporPressureProvider(data)
    provider._vapour_rail_catalog = None
    result = provider.dispatch(_request_for_oxide_at_T_K("Na2O", 900.0))

    _assert_antoine_skip_or_finite_intercept_pressure(
        result,
        species="Na",
        site="builtin_vapor_pressure.metal_antoine",
        a_value=a_value,
        reason=reason,
        temperature_K=900.0,
    )


@pytest.mark.parametrize(
    ("a_value", "reason"),
    ((None, "missing_antoine_A"), (-1.0, "nonpositive_antoine_A")),
    ids=("missing-A", "nonpositive-A"),
)
def test_builtin_provider_reports_skipped_liquid_oxide_antoine_A(
    vapor_pressure_data, a_value, reason
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    block = data["metals"]["Al"]["liquid_oxide_standard_reaction"]
    block["antoine"] = {"B": 0.0, "C": 0.0}
    _set_antoine_a(block["antoine"], a_value)

    provider = BuiltinVaporPressureProvider(data)
    provider._vapour_rail_catalog = None
    result = provider.dispatch(_request_for_oxide_at_T_K("Al2O3", 1800.0))

    _assert_antoine_skip_or_finite_intercept_pressure(
        result,
        species="Al",
        site="builtin_vapor_pressure.liquid_oxide_antoine",
        a_value=a_value,
        reason=reason,
        temperature_K=1800.0,
    )


@pytest.mark.parametrize(
    ("a_value", "reason"),
    ((None, "missing_antoine_A"), (-1.0, "nonpositive_antoine_A")),
    ids=("missing-A", "nonpositive-A"),
)
def test_builtin_provider_reports_skipped_gas_rail_antoine_A(
    vapor_pressure_data, a_value, reason
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    block = data["metals"]["Ca"]["gas_rail_standard_reaction"]
    block["status"] = "active"
    block["authoritative"] = True
    block["antoine"] = {"B": 0.0, "C": 0.0}
    _set_antoine_a(block["antoine"], a_value)

    provider = BuiltinVaporPressureProvider(data)
    provider._vapour_rail_catalog = None
    result = provider.dispatch(_request_for_oxide_at_T_K("CaO", 1800.0))

    _assert_antoine_skip_or_finite_intercept_pressure(
        result,
        species="Ca",
        site="builtin_vapor_pressure.gas_rail_antoine",
        a_value=a_value,
        reason=reason,
        temperature_K=1800.0,
    )


@pytest.mark.parametrize(
    ("a_value", "reason"),
    ((None, "missing_antoine_A"), (-1.0, "nonpositive_antoine_A")),
    ids=("missing-A", "nonpositive-A"),
)
def test_builtin_provider_reports_skipped_oxide_vapor_antoine_A(
    vapor_pressure_data, a_value, reason
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    row = data["oxide_vapors"]["SiO"]
    row["antoine"] = {"B": 0.0, "C": 0.0}
    _set_antoine_a(row["antoine"], a_value)

    provider = BuiltinVaporPressureProvider(data)
    provider._vapour_rail_catalog = None
    result = provider.dispatch(_request_for_oxide_at_T_K("SiO2", 1900.0))

    _assert_antoine_skip_or_finite_intercept_pressure(
        result,
        species="SiO",
        site="builtin_vapor_pressure.oxide_vapor_antoine",
        a_value=a_value,
        reason=reason,
        temperature_K=1900.0,
    )


def test_builtin_provider_skips_three_parameter_oxide_vapor_missing_C(
    vapor_pressure_data,
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    row = data["oxide_vapors"]["SiO"]
    row["antoine"] = {
        "A": 5.0,
        "B": 1000.0,
        "runtime_form": "log10(P_Pa) = A - B / (T_K + C)",
    }

    provider = BuiltinVaporPressureProvider(data)
    provider._vapour_rail_catalog = None
    result = provider.dispatch(_request_for_oxide_at_T_K("SiO2", 1900.0))

    _assert_antoine_skip_notice(
        result.warnings,
        species="SiO",
        site="builtin_vapor_pressure.oxide_vapor_antoine",
        reason="missing_antoine_C",
        temperature_K=1900.0,
    )
    assert "SiO" not in result.diagnostic["vapor_pressures_Pa"]


def test_builtin_provider_deduplicates_repeated_antoine_skip_in_one_result(
    vapor_pressure_data,
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    row = data["oxide_vapors"]["SiO"]
    row["antoine"] = {"B": 0.0, "C": 0.0}
    data["oxide_vapors"] = _RepeatedItems({"SiO": row})

    provider = BuiltinVaporPressureProvider(data)
    provider._vapour_rail_catalog = None
    result = provider.dispatch(_request_for_oxide_at_T_K("SiO2", 1900.0))

    notice = (
        "antoine_species_skipped: species=SiO "
        "site=builtin_vapor_pressure.oxide_vapor_antoine "
        "reason=missing_antoine_A temperature_K=1900.000"
    )
    assert result.warnings.count(notice) == 1
    assert "SiO" not in result.diagnostic["vapor_pressures_Pa"]


@pytest.mark.parametrize(
    ("species_id", "request_factory", "out_of_domain_K", "in_domain_K"),
    (
        ("MnO_gas", _mn_vapor_request_at_T_K, 1400.0, 1800.0),
        ("CoO_gas", _co_vapor_request_at_T_K, 2100.0, 1800.0),
    ),
)
def test_t622_builtin_provider_retains_flagged_ood_evaluation(
    vapor_pressure_data,
    species_id,
    request_factory,
    out_of_domain_K,
    in_domain_K,
) -> None:
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)

    refused = provider.dispatch(request_factory(out_of_domain_K))
    transition = refused.diagnostic["extrapolated_beyond_valid_range_K"][
        species_id
    ]
    assert transition["reason"] == "outside_declared_evaluator_domain"
    assert transition["authority_level"] == "extrapolated"
    assert transition["certified_band"]["temperature_K"]
    assert refused.diagnostic["vapor_pressures_Pa"][species_id] > 0

    accepted = provider.dispatch(request_factory(in_domain_K))
    assert species_id in accepted.diagnostic["vapor_pressures_Pa"]
    assert species_id not in accepted.diagnostic["extrapolated_beyond_valid_range_K"]


class _CaOnlyMelt:
    temperature_C = _CA_RANGE_EXTRAPOLATION_T_K - 273.15
    p_total_mbar = 1e-3

    def composition_wt_pct(self):
        return {"CaO": 100.0}


class _MgOnlyMelt:
    def __init__(self, temperature_K: float):
        self.temperature_C = temperature_K - 273.15
        self.p_total_mbar = 1e-3

    def composition_wt_pct(self):
        return {"MgO": 100.0}


class _MnOnlyMelt:
    temperature_C = 2000.0 - 273.15
    p_total_mbar = 1e-3

    def composition_wt_pct(self):
        return {"MnO": 100.0}


class _AlOnlyMelt:
    temperature_C = 1800.0 - 273.15
    p_total_mbar = 1e-3

    def composition_wt_pct(self):
        return {"Al2O3": 100.0}


class _MnAboveNbpMelt:
    temperature_C = 2400.0 - 273.15
    p_total_mbar = 1e-3

    def composition_wt_pct(self):
        return {"MnO": 100.0}


class _FeOnlyHighTMelt:
    temperature_C = 1600.0
    p_total_mbar = 1e-3
    melt_fO2_log = -9.0

    def composition_wt_pct(self):
        return {"FeO": 100.0}


class _FeBeyondEllinghamMelt:
    temperature_C = 2250.0 - 273.15
    p_total_mbar = 1e-3
    melt_fO2_log = -9.0

    def composition_wt_pct(self):
        return {"FeO": 100.0}


class _SiOnlyMelt:
    temperature_C = 1900.0 - 273.15
    p_total_mbar = 1e-3

    def composition_wt_pct(self):
        return {"SiO2": 100.0}


def _si_only_vapor_request_at_T_K(temperature_K: float) -> IntentRequest:
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"SiO2": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        # Pin legacy gamma for these arithmetic/source-label fixtures; omitted now selects OpenIMCC above the cap.
        control_inputs={"pO2_bar": 1e-9, "high_t_melt_activity": "constant_gamma"},
    )


def _si_only_transport_redox_request(
    *,
    transport_pO2_bar: float,
    intrinsic_fO2_log: float,
) -> IntentRequest:
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"SiO2": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=_SiOnlyMelt.temperature_C,
        pressure_bar=1e-6,
        fO2_log=-8.0,
        control_inputs={
            "pO2_bar": transport_pO2_bar,
            "intrinsic_fO2_log": intrinsic_fO2_log,
        },
    )


def _fe_redox_request(
    *,
    species_formula_registry,
    intrinsic_fO2_log: float | None,
    fO2_log: float | None = -9.0,
) -> IntentRequest:
    controls = {"pO2_bar": 1e-9}
    if intrinsic_fO2_log is not None:
        controls["intrinsic_fO2_log"] = intrinsic_fO2_log
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {
                    "SiO2": 5.0,
                    "MgO": 1.0,
                    "CaO": 1.0,
                    "Al2O3": 1.0,
                    "FeO": 1.0,
                    "Fe2O3": 0.5,
                }
            },
            species_formula_registry=species_formula_registry,
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=fO2_log,
        control_inputs=controls,
    )


_COMPOSITION_SENSITIVITY_BASE_MOL = {
    "SiO2": 1.0,
    "Al2O3": 0.2,
    "CaO": 0.2,
    "Na2O": 0.05,
    "K2O": 0.05,
    "MgO": 0.4,
    "FeO": 0.3,
}

_DEMARIA_12022_WT_PCT = {
    "SiO2": 44.5,
    "TiO2": 1.5,
    "Al2O3": 13.5,
    "FeO": 16.5,
    "MgO": 9.0,
    "CaO": 11.0,
    "Na2O": 0.36,
    "K2O": 0.068,
    "MnO": 0.20,
    "P2O5": 0.10,
    "Cr2O3": 0.35,
}

_DEMARIA_12022_PO2_TABLE_ATM = {
    1396.0: 5.54e-9,
    1475.0: 4.96e-8,
}


def _demaria_12022_log10_po2_bar(temperature_K: float) -> float:
    """Log-linear interpolation of DeMaria 1971 Table 1 O2 pressures."""

    lo_T, hi_T = sorted(_DEMARIA_12022_PO2_TABLE_ATM)
    lo_log = math.log10(_DEMARIA_12022_PO2_TABLE_ATM[lo_T] * 1.01325)
    hi_log = math.log10(_DEMARIA_12022_PO2_TABLE_ATM[hi_T] * 1.01325)
    return lo_log + (float(temperature_K) - lo_T) * (hi_log - lo_log) / (
        hi_T - lo_T
    )


def _wt_pct_to_mol_account(wt_pct: dict[str, float]) -> dict[str, float]:
    from simulator.state import MOLAR_MASS

    return {
        oxide: float(wt) / MOLAR_MASS[oxide] * 1000.0
        for oxide, wt in wt_pct.items()
        if wt > 0.0
    }


def _composition_sensitivity_request(
    account_mol: dict[str, float],
) -> IntentRequest:
    return IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": dict(account_mol)},
            species_formula_registry={},
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=-9.0,
        control_inputs={
            "pO2_bar": 1e-3,
            "intrinsic_fO2_log": -9.0,
        },
    )


def _alkali_activity_pressure_samples(provider, parent_oxide: str):
    samples = []
    for parent_moles in (1.0 / 6.0, 0.5):
        account = {"SiO2": 1.0, parent_oxide: parent_moles}
        activity = melt_oxide_activity(
            parent_oxide,
            account,
            temperature_K=1773.15,
        )
        assert activity is not None
        result = provider.dispatch(_composition_sensitivity_request(account))
        samples.append((activity, result.diagnostic["vapor_pressures_Pa"]))
    return samples


@pytest.mark.parametrize(
    "oxide,species",
    [
        ("Na2O", "Na"),
        ("K2O", "K"),
        ("MgO", "Mg"),
        ("FeO", "Fe"),
        ("SiO2", "SiO"),
    ],
)
def test_runtime_p_eq_numerator_moves_with_parent_oxide_composition(
    vapor_pressure_data,
    oxide,
    species,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    low_account = dict(_COMPOSITION_SENSITIVITY_BASE_MOL)
    high_account = dict(_COMPOSITION_SENSITIVITY_BASE_MOL)
    low_account[oxide] *= 0.25
    high_account[oxide] *= 4.0

    low_result = provider.dispatch(_composition_sensitivity_request(low_account))
    high_result = provider.dispatch(_composition_sensitivity_request(high_account))
    low_diag = low_result.diagnostic or {}
    high_diag = high_result.diagnostic or {}
    low_p_eq = low_diag["vapor_pressures_Pa"][species]
    high_p_eq = high_diag["vapor_pressures_Pa"][species]
    low_provenance = low_diag["vapor_pressure_numerator_provenance"][species]
    high_provenance = high_diag["vapor_pressure_numerator_provenance"][species]

    assert high_p_eq > low_p_eq
    assert low_provenance["P_eq_Pa"] == pytest.approx(low_p_eq)
    assert high_provenance["P_eq_Pa"] == pytest.approx(high_p_eq)
    assert high_provenance["activity_factor"] > low_provenance["activity_factor"]
    assert high_provenance["pressure_kind"] == "effective_equilibrium"


@pytest.mark.parametrize(
    "parent_oxide,monatomic_species,composite_species",
    [
        ("Na2O", "Na", "Na2"),
        ("Na2O", "Na", "Na2O_gas"),
        ("K2O", "K", "K2"),
        ("K2O", "K", "K2O_gas"),
    ],
    ids=("na2", "na2o-gas", "k2", "k2o-gas"),
)
def test_alkali_composite_pressure_uses_parent_activity(
    vapor_pressure_data,
    parent_oxide,
    monatomic_species,
    composite_species,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    (low_activity, low_pressures), (high_activity, high_pressures) = (
        _alkali_activity_pressure_samples(provider, parent_oxide)
    )

    assert high_activity.activity == pytest.approx(2.0 * low_activity.activity)
    assert high_activity.thermodynamic_parent_activity() == pytest.approx(
        4.0 * low_activity.thermodynamic_parent_activity()
    )
    assert low_pressures[composite_species] / high_pressures[
        composite_species
    ] == pytest.approx(
        low_activity.thermodynamic_parent_activity()
        / high_activity.thermodynamic_parent_activity()
    )
    assert low_pressures[monatomic_species] / high_pressures[
        monatomic_species
    ] == pytest.approx(low_activity.activity / high_activity.activity)


@pytest.mark.parametrize(
    "parent_oxide,monatomic_species,composite_species",
    [
        ("Na2O", "Na", "Na2"),
        ("Na2O", "Na", "Na2O_gas"),
        ("K2O", "K", "K2"),
        ("K2O", "K", "K2O_gas"),
    ],
    ids=("na2", "na2o-gas", "k2", "k2o-gas"),
)
def test_alkali_gas_exchange_ratio_is_independent_of_melt_composition(
    vapor_pressure_data,
    parent_oxide,
    monatomic_species,
    composite_species,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    (_, low_pressures), (_, high_pressures) = _alkali_activity_pressure_samples(
        provider,
        parent_oxide,
    )

    low_ratio = low_pressures[composite_species] / low_pressures[
        monatomic_species
    ] ** 2
    high_ratio = high_pressures[composite_species] / high_pressures[
        monatomic_species
    ] ** 2
    assert low_ratio == pytest.approx(high_ratio, rel=1e-10)


def test_gas_rail_authority_status_selects_the_same_graph_rail(
    vapor_pressure_data,
):
    status_cases = (
        (None, True),
        ("", True),
        ("dormant", False),
        ("dormant_non_authoritative", False),
        ("inactive", False),
        ("inactive_dormant", False),
        ("inactive_provenance_only", False),
        ("status_bearing_non_authoritative", False),
        ("non_authoritative", False),
        ("provenance_only", False),
        ("dormant_future", False),
        ("DORMANT ", False),
        ("authoritative: False", False),
        ("active", True),
    )

    def data_with_gas_rail_status(status):
        data = copy.deepcopy(vapor_pressure_data)
        gas_rail = data["metals"]["Mg"]["gas_rail_standard_reaction"]
        gas_rail.pop("authoritative", None)
        for key in ("status", "runtime_disposition", "authority_status"):
            gas_rail.pop(key, None)
        if status == "authoritative: False":
            gas_rail["authoritative"] = False
        elif status is not None:
            gas_rail["status"] = status
        return data

    def graph_pressure(data):
        return ellingham_graph.effective_equilibrium_pressure_Pa(
            "Mg",
            1773.15,
            1e-3,
            vapor_pressure_data=data,
            a_oxide=0.5,
        )

    authoritative_pressure = graph_pressure(data_with_gas_rail_status("active"))
    fallback_pressure = graph_pressure(data_with_gas_rail_status("dormant"))
    assert authoritative_pressure != fallback_pressure

    for status, expected_authority in status_cases:
        data = data_with_gas_rail_status(status)
        gas_rail = data["metals"]["Mg"]["gas_rail_standard_reaction"]

        assert vapor_pressure_module._gas_rail_block_is_authoritative(
            gas_rail
        ) is expected_authority
        assert graph_pressure(data) == (
            authoritative_pressure if expected_authority else fallback_pressure
        )


def test_mg_high_t_uses_gas_fugacity_after_te_gas_rail_demotion(
    vapor_pressure_data,
):
    """b-147: TE gas_rail demoted; high-T Mg uses JANAF gas_fugacity Pref_GF."""
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    account = dict(_COMPOSITION_SENSITIVITY_BASE_MOL)
    request = _composition_sensitivity_request(account)
    result = provider.dispatch(request)
    diagnostic = result.diagnostic or {}

    gas_rail = vapor_pressure_data["metals"]["Mg"]["gas_rail_standard_reaction"]
    assert gas_rail.get("status") == "dormant_non_authoritative"
    assert gas_rail.get("authoritative") is False

    provenance = diagnostic["vapor_pressure_numerator_provenance"]["Mg"]
    assert provenance["metal_standard_state"] == "gas"
    assert provenance["pressure_rail"] == "gas_fugacity"
    assert "P_reference_Antoine_Pa" not in provenance
    assert "gas_standard_fugacity" in provenance["source_label"]
    # activity_factor already folds a_oxide * fO2 stoichiometry for gas_fugacity.
    assert provenance["P_eq_Pa"] == pytest.approx(
        provenance["P_standard_Pa"] * provenance["activity_factor"],
        rel=1e-9,
    )
    assert provenance["P_eq_Pa"] > 0.0


def test_ellingham_graph_mg_matches_pref_gf_after_te_gas_rail_demotion(
    vapor_pressure_data,
):
    """b-147: graph path uses Pref_GF; dormant TE Pref_GR must not be selected."""
    temperature_K = 1773.15
    pO2_bar = 1e-3
    a_oxide = 0.5
    import math as _math
    from simulator.chemistry.ellingham_thermo import (
        ellingham_segment_for_temperature,
    )

    # Expected: JANAF gas-metal Pref_GF * a * (pO2/pO2_ref)^n
    seg = ellingham_segment_for_temperature("Mg", temperature_K)
    assert "Mg(g)" in seg.phase_basis
    dG = seg.delta_g_kJ_per_mol_O2(temperature_K)
    R = 8.314462618
    P0 = vapor_pressure_module.ELLINGHAM_STANDARD_PRESSURE_PA
    P_ref_gf = P0 * _math.exp(dG * 1000.0 / (R * temperature_K)) ** (
        1.0 / seg.n_M
    )
    expected = P_ref_gf * (a_oxide ** 1.0) * (pO2_bar / 1.0) ** (-0.5)
    pressure = ellingham_graph.effective_equilibrium_pressure_Pa(
        "Mg",
        temperature_K,
        pO2_bar,
        vapor_pressure_data=vapor_pressure_data,
        a_oxide=a_oxide,
    )
    # rel=1e-5: graph and closed-form Pref_GF share the same segments; residual
    # is float/root path, not Pref_GR class (~0.5 dex).
    assert pressure == pytest.approx(expected, rel=1e-5)

    # Dormant TE Pref_GR path must differ (was low by ~0.54 dex).
    P_ref_gr = float.fromhex("0x1.f220419cf2c66p-22")
    gr_path = P_ref_gr * (a_oxide ** 1.0) * (pO2_bar / 1.0) ** (-0.5)
    assert abs(_math.log10(pressure / gr_path)) > 0.3


def test_condensed_basis_ellingham_pressure_uses_raoult_psat(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    account = dict(_COMPOSITION_SENSITIVITY_BASE_MOL)
    request = _composition_sensitivity_request(account)
    result = provider.dispatch(request)
    diagnostic = result.diagnostic or {}

    provenance = diagnostic["vapor_pressure_numerator_provenance"]["Fe"]
    root = provenance["raw_metal_activity_root"]
    assert provenance["metal_standard_state"] == "condensed"
    assert provenance["pressure_rail"] == "condensed_raoult_psat"
    assert provenance["P_eq_Pa"] == pytest.approx(
        min(root, 1.0) * provenance["P_reference_Antoine_Pa"]
    )


def test_neutral_total_pressure_does_not_change_vapor_equilibrium_peq(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    account = _wt_pct_to_mol_account(_DEMARIA_12022_WT_PCT)
    pressure_sweep_bar = (1e-12, 1e-6, 0.005, 0.01, 0.015, 1.0)
    p_eq_by_pressure: dict[float, dict[str, float]] = {}

    for pressure_bar in pressure_sweep_bar:
        request = IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=ProviderAccountView(
                accounts={"process.cleaned_melt": account},
                species_formula_registry={},
            ),
            temperature_C=1300.0,
            pressure_bar=pressure_bar,
            fO2_log=-9.0,
            control_inputs={"pO2_bar": 1e-9, "intrinsic_fO2_log": -9.0},
        )
        result = provider.dispatch(request)
        vapor_pressures = result.diagnostic["vapor_pressures_Pa"]
        p_eq_by_pressure[pressure_bar] = {
            species: vapor_pressures[species]
            for species in ("Fe", "SiO", "Na")
        }

    # Kress91 pressure terms stay inside pressure-sensitive redox splits;
    # neutral pN2 overhead is transport only and must not perturb
    # equilibrium/activity P_eq.
    reference = p_eq_by_pressure[pressure_sweep_bar[0]]
    for pressure_bar in pressure_sweep_bar[1:]:
        assert p_eq_by_pressure[pressure_bar] == reference


def test_grounded_melt_activity_coefficients_match_single_cation_sources():
    expected = {
        "Na2O": ("NaO0.5", 1.0e-3),
        "K2O": ("KO0.5", 3.5e-5),
        "CaO": ("CaO", 1.2e-2),
        "Al2O3": ("AlO1.5", 0.322),
        "SiO2": ("SiO2", 1.0),
        "TiO2": ("TiO2", 1.60),
        "Cr2O3": ("CrO1.5", 31.1),
        "MgO": ("MgO", 1.0),
        "MnO": ("MnO", 1.90),
    }

    for parent_oxide, (component, gamma) in expected.items():
        coeff = MELT_OXIDE_ACTIVITY_COEFFICIENTS[parent_oxide]
        assert coeff.single_cation_component == component
        assert coeff.gamma == pytest.approx(gamma)
        assert "DOI" in coeff.citation
    k_coeff = MELT_OXIDE_ACTIVITY_COEFFICIENTS["K2O"]
    assert k_coeff.valid_range_K == (1500.0, 1500.0)
    assert k_coeff.anchor_T_K == pytest.approx(1500.0)
    assert "DeMaria" in k_coeff.citation
    na_coeff = MELT_OXIDE_ACTIVITY_COEFFICIENTS["Na2O"]
    assert na_coeff.valid_range_K == (1673.0, 1673.0)
    assert na_coeff.anchor_T_K == pytest.approx(1673.0)


def test_k_standard_reaction_term_reconstructs_liquid_ko05_source_rows(
    vapor_pressure_data,
):
    row = vapor_pressure_data["metals"]["K"]
    coeff = row["antoine"]
    reaction = row["reaction"]

    assert row["fit_target"] == "standard_reaction_term"
    assert reaction["formula"] == "KO0.5(l) -> K(g) + 0.25 O2(g)"
    assert "Lamoreaux & Hildenbrand 1984 Tables 2/4" in reaction["basis"]
    assert "10.1063/1.555706" in reaction["basis"]
    assert row["oxide_activity_exponent"] == pytest.approx(1.0)
    assert row["pO2_exponent"] == pytest.approx(-0.25)

    for source_row in reaction["source_table_values"]:
        temperature_K = source_row["T_K"]
        fit_log10_p_pa = coeff["A"] - coeff["B"] / (
            temperature_K + coeff["C"]
        )
        assert fit_log10_p_pa == pytest.approx(
            source_row["fit_log10_P_K_ref_Pa"],
            abs=1e-6,
        )
        assert fit_log10_p_pa == pytest.approx(
            source_row["log10_P_K_ref_Pa"],
            abs=0.001,
        )

    assert reaction["fit_residual_dex"]["max_abs"] == pytest.approx(
        0.000223,
        abs=1e-6,
    )
    heldout = reaction["heldout_demaria_comparison"]
    assert heldout[2]["T_K"] == pytest.approx(1428.571429)
    assert heldout[2]["residual_dex_model_minus_demaria"] == pytest.approx(
        1.241499,
        abs=1e-6,
    )


def test_k_wall_condensation_uses_pure_component_sidecar(vapor_pressure_data):
    row = vapor_pressure_data["metals"]["K"]

    runtime_coeff, runtime_block = vapor_pressure_module.vapor_pressure_antoine_coefficients(
        row,
        temperature_K=1429.0,
    )
    wall_coeff, wall_block = vapor_pressure_module.wall_condensation_antoine_coefficients(
        row,
        temperature_K=1429.0,
    )

    assert runtime_block == "antoine"
    assert wall_block == "pure_component_antoine"
    assert runtime_coeff is row["antoine"]
    assert wall_coeff is row["pure_component_antoine"]


def test_cro2_wall_condensation_has_no_pure_component_proxy(
    vapor_pressure_data,
):
    row = vapor_pressure_data["oxide_vapors"]["CrO2"]

    runtime_coeff, runtime_block = vapor_pressure_module.vapor_pressure_antoine_coefficients(
        row,
        temperature_K=1523.15,
    )
    wall_coeff, wall_block = vapor_pressure_module.wall_condensation_antoine_coefficients(
        row,
        temperature_K=1523.15,
    )

    assert runtime_block == "antoine"
    assert runtime_coeff == {}
    assert wall_block == "pure_component_antoine"
    assert wall_coeff == {}


def test_sodium_saturation_replaces_the_retired_antoine_pole(
    vapor_pressure_data,
):
    from engines.builtin.sodium_saturation import sodium_saturation_pressure

    row = vapor_pressure_data["metals"]["Na"]
    assert "pure_component_antoine" not in row
    for temperature_K in (313.15, 400.0):
        result = sodium_saturation_pressure(
            row["pure_component_saturation"], temperature_K
        )
        assert math.isfinite(result.pressure_pa) and result.pressure_pa > 0.0
        assert result.authority == "extrapolated"


def test_pure_segment_selector_projection_pins(vapor_pressure_data, monkeypatch):
    """Pin the segment gate's projected log pressure at its selector callers."""

    projected: list[float] = []
    original_isfinite = vapor_pressure_module.math.isfinite

    def capture_isfinite(value):
        projected.append(value)
        return original_isfinite(value)

    # The retired Na Antoine pole is a flagged Browning-Potter pressure.
    # Do not put that call under the isfinite patch: the wall selector no
    # longer evaluates a sodium Antoine row.
    from engines.builtin.sodium_saturation import sodium_saturation_pressure

    na = vapor_pressure_data["metals"]["Na"]
    pole_adjacent_K = math.nextafter(416.372, math.inf)
    saturation = sodium_saturation_pressure(
        na["pure_component_saturation"], pole_adjacent_K
    )
    assert math.isfinite(saturation.pressure_pa) and saturation.pressure_pa > 0.0
    assert saturation.authority == "extrapolated"

    monkeypatch.setattr(vapor_pressure_module.math, "isfinite", capture_isfinite)

    # Runtime selection uses the source-tabulated Mg pure-component fit.
    mg = vapor_pressure_data["metals"]["Mg"]
    runtime_coeff, runtime_block = (
        vapor_pressure_module.vapor_pressure_antoine_coefficients(
            mg, temperature_K=1000.0
        )
    )
    assert runtime_coeff is mg["pure_component_antoine"]
    assert runtime_block == "pure_component_antoine"
    assert projected[-1].hex() == "0x1.979335d55b860p+1"

    # The real selector path also rejects a finite projection whose implied
    # pressure exceeds the existing 10**308 policy limit.
    overflow_row = {
        "fit_target": "pure_component_psat",
        "pure_component_antoine": {"A": 10.0, "B": -300.0, "C": 0.0},
        "antoine": {"A": 1.0, "B": 0.0, "C": 0.0},
    }
    runtime_coeff, runtime_block = (
        vapor_pressure_module.vapor_pressure_antoine_coefficients(
            overflow_row, temperature_K=1.0
        )
    )
    assert runtime_coeff is overflow_row["antoine"]
    assert runtime_block == "antoine"
    assert projected[-1].hex() == "0x1.3600000000000p+8"


@pytest.mark.parametrize("temperature_K", [400.0, 410.0])
def test_sodium_provider_omits_nonphysical_pole_branch(
    vapor_pressure_data,
    temperature_K,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"Na2O": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    assert "Na" not in result.diagnostic["vapor_pressures_Pa"]


def test_phosphorus_hot_train_scope_survives_compatibility_projection(
    vapor_pressure_data,
):
    oxide_vapors = vapor_pressure_data["oxide_vapors"]
    for carrier in ("PO", "PO2", "P2", "P4", "P4O6", "P4O10"):
        assert oxide_vapors[carrier]["hot_train_applicability"] == "stage0_only"

    # 2026-08-05 b-133 adjudication: the P2O5_gas tombstone is RESTORED
    # (the MC-4 wave-1B reactivation was wrong); the exact-key tombstone
    # survives the compatibility projection into retired_tombstones.
    assert "P2O5_gas" not in oxide_vapors
    legacy_locations = [
        name
        for name, section in vapor_pressure_data.items()
        if isinstance(section, dict) and "P2O5_gas" in section
    ]
    assert legacy_locations == ["retired_tombstones"]
    retired = vapor_pressure_data["retired_tombstones"]["P2O5_gas"]
    assert retired["hot_train_applicability"] == "not_applicable"


def test_compiled_p_carrier_provenance_records_intrinsic_melt_fo2(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data.catalog_payload)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {"P2O5": 0.01, "SiO2": 0.99}
            },
            species_formula_registry={},
        ),
        temperature_C=1400.0,
        pressure_bar=1e-6,
        control_inputs={
            "pO2_bar": 1e-2,
            "intrinsic_fO2_log": -11.0,
            "process_phase": "stage0",
        },
    )

    result = provider.dispatch(request)
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["PO"]

    assert result.status == "ok"
    assert provenance["pO2_bar"] == pytest.approx(1e-11)
    assert provenance["oxygen_fugacity_channel"] == "intrinsic_melt"


def test_demaria_1971_k_validation_case_uses_measured_table1_po2(
    vapor_pressure_data,
):
    account = _wt_pct_to_mol_account(_DEMARIA_12022_WT_PCT)
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    temperature_K = 1429.0
    measured_po2_bar = 10.0 ** _demaria_12022_log10_po2_bar(temperature_K)
    measured_p_k_pa = (10.0 ** -8.8) * 101_325.0

    def modeled_p_k(pO2_bar: float) -> float:
        request = IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=ProviderAccountView(
                accounts={"process.cleaned_melt": account},
                species_formula_registry={},
            ),
            temperature_C=temperature_K - 273.15,
            pressure_bar=1e-6,
            control_inputs={
                "pO2_bar": pO2_bar,
                "intrinsic_fO2_log": math.log10(pO2_bar),
            },
        )
        return provider.dispatch(request).diagnostic["vapor_pressures_Pa"]["K"]

    modeled_measured_po2 = modeled_p_k(measured_po2_bar)
    modeled_floor_po2 = modeled_p_k(1e-9)
    residual_dex = math.log10(modeled_measured_po2 / measured_p_k_pa)
    floor_delta_dex = math.log10(modeled_floor_po2 / modeled_measured_po2)

    assert math.log10(measured_po2_bar) == pytest.approx(-7.853, abs=0.002)
    # Constant table gamma (no T*/T scaling); residual matches the
    # DeMaria-held-out constant-gamma baseline.
    assert residual_dex == pytest.approx(1.241, abs=0.005)
    assert abs(residual_dex) > 1.0
    assert floor_delta_dex == pytest.approx(0.288, abs=0.005)


def test_single_cation_mole_fraction_uses_mol_ledger_not_wt_proxy():
    account = {"Na2O": 0.25, "SiO2": 1.0, "Al2O3": 0.25}

    fractions = single_cation_mole_fractions(account)
    activity = melt_oxide_activity("Na2O", account)

    assert fractions["Na2O"] == pytest.approx(0.25)
    assert fractions["Al2O3"] == pytest.approx(0.25)
    assert fractions["SiO2"] == pytest.approx(0.5)
    assert activity is not None
    expected_gamma = table_gamma_effective(1.0e-3, 0.25)
    assert expected_gamma == pytest.approx(1.0e-3)
    assert activity.effective_gamma == pytest.approx(expected_gamma)
    assert activity.activity == pytest.approx(expected_gamma * 0.25)
    assert activity.activity_model == MELT_OXIDE_TABLE_GAMMA_MODEL


@pytest.mark.parametrize("oxide", ["Cr2O3", "MnO", "TiO2", "Na2O", "P2O5"])
def test_melt_activity_normalizes_pure_raoultian_component_to_unity(oxide):
    activity = melt_oxide_activity(oxide, {oxide: 1.0})

    assert activity is not None
    assert activity.x_single_cation == pytest.approx(1.0)
    assert activity.activity == pytest.approx(1.0)
    provenance = activity.provenance()
    assert provenance["melt_oxide_activity_reference_state"] == (
        "single_cation_Raoultian_pure_liquid_reference"
    )
    if oxide == "P2O5":
        assert provenance["melt_parent_oxide_activity"] == pytest.approx(
            activity.thermodynamic_parent_activity()
        )
        assert "melt_oxide_activity_authority_status" in provenance
    else:
        assert "melt_parent_oxide_activity" not in provenance
        assert "melt_oxide_activity_authority_status" not in provenance
    assert "melt_oxide_parent_formula" not in provenance
    assert "melt_oxide_gamma_valid_range_K" not in provenance


@pytest.mark.parametrize("oxide", ["Cr2O3", "MnO", "TiO2", "Na2O"])
def test_melt_activity_is_continuous_into_pure_raoultian_endpoint(oxide):
    near_pure = melt_oxide_activity(
        oxide,
        {},
        cation_mol_fraction={oxide: 1.0 - 1.0e-9},
    )
    pure = melt_oxide_activity(oxide, {oxide: 1.0})

    assert near_pure is not None and pure is not None
    assert near_pure.activity == pytest.approx(1.0, abs=2.0e-9)
    assert pure.activity == pytest.approx(1.0)
    assert abs(pure.activity - near_pure.activity) < 2.0e-9


def test_melt_activity_uses_constant_table_gamma_for_mixed_melts():
    activity = melt_oxide_activity("Cr2O3", {"Cr2O3": 0.01, "SiO2": 0.99})

    assert activity is not None
    assert activity.x_single_cation == pytest.approx(0.019801980198019802)
    # Mid-range: constant table gamma (no pseudo-binary (1-X)^2 curvature).
    expected_gamma = table_gamma_effective(31.1, activity.x_single_cation)
    assert expected_gamma == pytest.approx(31.1)
    assert activity.effective_gamma == pytest.approx(expected_gamma)
    assert activity.activity == pytest.approx(
        expected_gamma * activity.x_single_cation
    )
    assert activity.activity_model == MELT_OXIDE_TABLE_GAMMA_MODEL


def test_k_table_gamma_is_temperature_independent_but_domain_labeled():
    """Constant-gamma path: numeric a is T-independent; domain status still labels OOD.

    The reverted pseudo-binary T*/T scaling must not move mid-range activity.
    anchor_T_K remains for b-121 domain authority only.
    """

    fractions = {"K2O": 0.01, "SiO2": 0.99}
    cold = melt_oxide_activity(
        "K2O", {}, cation_mol_fraction=fractions, temperature_K=1350.0
    )
    anchor = melt_oxide_activity(
        "K2O", {}, cation_mol_fraction=fractions, temperature_K=1500.0
    )
    hot = melt_oxide_activity(
        "K2O", {}, cation_mol_fraction=fractions, temperature_K=1950.0
    )
    pure_hot = melt_oxide_activity(
        "K2O", {}, cation_mol_fraction={"K2O": 1.0}, temperature_K=1950.0
    )

    assert cold is not None and anchor is not None and hot is not None
    # No T*/T scaling: same mid-range activity at every T.
    assert cold.activity == pytest.approx(anchor.activity)
    assert hot.activity == pytest.approx(anchor.activity)
    assert pure_hot is not None
    assert pure_hot.activity == pytest.approx(1.0)
    assert hot.provenance()["gamma_domain_authority"]["authority_status"] == (
        "out_of_gamma_domain"
    )
    assert cold.provenance()["gamma_domain_authority"]["authority_status"] == (
        "out_of_gamma_domain"
    )
    assert anchor.provenance()["gamma_domain_authority"]["authority_status"] == (
        "in_domain"
    )


def test_melt_activity_endmember_shell_is_local_only():
    """Continuity shell must not move lunar mid-range; pure endmember stays continuous."""

    lunar_ca = melt_oxide_activity(
        "CaO", {}, cation_mol_fraction={"CaO": 0.1156}
    )
    assert lunar_ca is not None
    assert lunar_ca.effective_gamma == pytest.approx(0.012)
    assert lunar_ca.activity == pytest.approx(0.012 * 0.1156)

    # Just inside the shell floor (X=0.99): still exact table gamma.
    at_floor = melt_oxide_activity(
        "Cr2O3", {}, cation_mol_fraction={"Cr2O3": 0.99}
    )
    assert at_floor is not None
    assert at_floor.effective_gamma == pytest.approx(31.1)
    assert at_floor.activity == pytest.approx(31.1 * 0.99)

    # Deep in shell: continuous into pure (no 31.1x cliff).
    near = melt_oxide_activity(
        "Cr2O3", {}, cation_mol_fraction={"Cr2O3": 1.0 - 1.0e-9}
    )
    pure = melt_oxide_activity("Cr2O3", {"Cr2O3": 1.0})
    assert near is not None and pure is not None
    assert near.activity == pytest.approx(1.0, abs=2.0e-9)
    assert pure.activity == pytest.approx(1.0)
    # Pre-continuity cliff magnitude: gamma*X at near-pure was ~31.1.
    assert abs(near.activity - 31.1 * (1.0 - 1.0e-9)) > 30.0


def test_missing_gamma_row_is_explicit_status_bearing_ideal_assertion():
    activity = melt_oxide_activity(
        "Fe2O3", {"Fe2O3": 0.25, "SiO2": 0.75}, temperature_K=1873.15
    )

    assert activity is not None
    assert activity.activity_model == MELT_OXIDE_IDEAL_SOLUTION_MODEL
    assert activity.evidence_tier == MELT_OXIDE_IDEAL_ASSERTION_TIER
    assert activity.warning is not None
    assert "declared_ideal_solution_activity_assertion" in activity.warning
    assert activity.provenance()["melt_oxide_activity_warning"] == activity.warning


def test_metal_vapor_activity_gamma_is_linear_for_alkalis_and_refractory_species(
    vapor_pressure_data,
    monkeypatch,
):
    account = {
        "SiO2": 1.0,
        "Na2O": 0.08,
        "K2O": 0.08,
        "TiO2": 0.08,
        "Cr2O3": 0.04,
        "MgO": 0.4,
    }
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": dict(account)},
            species_formula_registry={},
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=-9.0,
        control_inputs={"pO2_bar": 1.0, "intrinsic_fO2_log": -9.0},
    )
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)

    grounded = provider.dispatch(request).diagnostic
    grounded_pressures = grounded["vapor_pressures_Pa"]
    grounded_provenance = grounded["vapor_pressure_numerator_provenance"]

    idealized = dict(MELT_OXIDE_ACTIVITY_COEFFICIENTS)
    for oxide in ("Na2O", "K2O", "TiO2", "Cr2O3"):
        idealized[oxide] = replace(idealized[oxide], gamma=1.0)
    monkeypatch.setattr(
        melt_activity,
        "MELT_OXIDE_ACTIVITY_COEFFICIENTS",
        idealized,
    )
    ideal_pressures = provider.dispatch(request).diagnostic["vapor_pressures_Pa"]

    assert ideal_pressures["Na"] / grounded_pressures["Na"] == pytest.approx(
        1.0 / grounded_provenance["Na"]["melt_oxide_effective_gamma"],
        rel=1e-9,
    )
    assert ideal_pressures["K"] / grounded_pressures["K"] == pytest.approx(
        1.0 / grounded_provenance["K"]["melt_oxide_effective_gamma"],
        rel=1e-9,
    )
    assert grounded_pressures["Cr"] / ideal_pressures["Cr"] == pytest.approx(
        grounded_provenance["Cr"]["melt_oxide_effective_gamma"],
        rel=1e-9,
    )
    assert grounded_provenance["Na"]["melt_oxide_activity"] == pytest.approx(
        grounded_provenance["Na"]["melt_oxide_effective_gamma"]
        * grounded_provenance["Na"]["melt_oxide_X_single_cation"]
    )
    assert grounded_provenance["Na"]["alphamelts_cross_check_status"] == (
        "inconclusive_no_activities"
    )

    ti_request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": dict(account)},
            species_formula_registry={},
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=-9.0,
        control_inputs={"pO2_bar": 1e-9, "intrinsic_fO2_log": -9.0},
    )
    monkeypatch.setattr(
        melt_activity,
        "MELT_OXIDE_ACTIVITY_COEFFICIENTS",
        MELT_OXIDE_ACTIVITY_COEFFICIENTS,
    )
    ti_grounded = provider.dispatch(ti_request).diagnostic["vapor_pressures_Pa"]
    monkeypatch.setattr(
        melt_activity,
        "MELT_OXIDE_ACTIVITY_COEFFICIENTS",
        idealized,
    )
    ti_ideal = provider.dispatch(ti_request).diagnostic["vapor_pressures_Pa"]
    assert ti_grounded["Ti"] / ti_ideal["Ti"] == pytest.approx(
        grounded_provenance["Ti"]["melt_oxide_effective_gamma"],
        rel=1e-9,
    )


def test_sio_pure_limit_uses_single_cation_activity_reference_pressure(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    request = _si_only_vapor_request_at_T_K(1923.15)

    result = provider.dispatch(request)
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["SiO"]

    assert result.diagnostic["activities"]["SiO"] == pytest.approx(1.0)
    assert provenance["activity_factor"] == pytest.approx(1.0)
    assert result.diagnostic["vapor_pressures_Pa"]["SiO"] == pytest.approx(
        provenance["P_reference_Antoine_Pa"]
    )


def test_sio_standard_reaction_term_matches_source_thermochemistry(
    vapor_pressure_data,
):
    sio_row = vapor_pressure_data["oxide_vapors"]["SiO"]
    # Independently regenerated from VapoRock's JANAF SiO/O2 multi-interval
    # Shomate terms plus ThermoEngine v1.0 liquid-SiO2 mu0 over the full
    # process envelope. Source values are test anchors, not values calculated
    # from the runtime Antoine coefficients.
    source_points = (
        (1400.0, -6.904421868),
        (1500.0, -4.953131396),
        (1600.0, -3.250905047),
        (1700.0, -1.753948057),
        (1800.0, -0.427731189),
        (1900.0, 0.754969595),
        (2000.0, 1.815905539),
        (2100.0, 2.772661024),
        (2200.0, 3.639609037),
        (2273.15, 4.223822537),
    )

    assert sio_row["fit_target"] == "standard_reaction_term"
    assert sio_row["confidence_tier"] == "moderate"
    assert sio_row["valid_range_K"] == [1400, 2273.15]
    reaction = sio_row["reaction"]
    assert reaction["formula"] == "SiO2(l) -> SiO(g) + 0.5 O2(g)"
    assert "JANAF SiO(g)/O2(g)" in reaction["basis"]
    assert "ThermoEngine v1.0" in reaction["basis"]
    assert reaction["fit_residual_dex"]["max_abs"] == pytest.approx(0.001630)

    coeff = sio_row["antoine"]
    assert reaction["source_table_log10_P_ref_Pa"] == [
        list(point) for point in source_points
    ]
    for temperature_K, source_log10_p_ref in source_points:
        fit_log10_p_ref = coeff["A"] - coeff["B"] / (
            temperature_K + coeff["C"]
        )
        assert fit_log10_p_ref == pytest.approx(source_log10_p_ref, abs=0.002)

    # In-domain sanity: 2023.15 K reproduces the ~111 Pa standard-term anchor.
    heldout = reaction["heldout_2023_15_K"]
    fit_2023 = coeff["A"] - coeff["B"] / (2023.15 + coeff["C"])
    assert fit_2023 == pytest.approx(heldout["fit_log10_P_ref_Pa"], abs=1e-6)
    assert 10.0 ** fit_2023 == pytest.approx(heldout["fit_P_ref_Pa"], rel=1e-6)
    assert heldout["fit_P_ref_Pa"] == pytest.approx(110.8, abs=0.1)


def test_mg_gas_standard_pressure_rises_with_temperature(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)

    low = provider.dispatch(_mg_vapor_request_at_T_K(1700.0))
    high = provider.dispatch(_mg_vapor_request_at_T_K(1900.0))

    assert high.diagnostic["vapor_pressures_Pa"]["Mg"] > (
        low.diagnostic["vapor_pressures_Pa"]["Mg"]
    )
    # b-147: high-T path is JANAF gas_fugacity (TE gas_rail dormant).
    assert high.diagnostic["vapor_pressure_numerator_provenance"]["Mg"][
        "pressure_rail"
    ] == "gas_fugacity"


def test_na_standard_reaction_term_reconstructs_liquid_nao05_source_rows(
    vapor_pressure_data,
):
    """K-style live recon: L&H NaO0.5 source rows reconstruct with recon_err ≈ 0."""

    row = vapor_pressure_data["metals"]["Na"]
    coeff = row["antoine"]
    reaction = row["reaction"]

    assert row["fit_target"] == "standard_reaction_term"
    assert reaction["formula"] == "NaO0.5(l) -> Na(g) + 0.25 O2(g)"
    assert "Lamoreaux & Hildenbrand 1984 Tables 2/4" in reaction["basis"]
    assert "10.1063/1.555706" in reaction["basis"]
    assert row["oxide_activity_exponent"] == pytest.approx(1.0)
    assert row["pO2_exponent"] == pytest.approx(-0.25)
    assert "declared_compensation" not in row
    assert "pressure_bracket" not in row
    assert row["coherent_pair"]["gamma"] == pytest.approx(1.0e-3)
    assert row["shadow_bracket"]["status"] == "status_bearing_non_authoritative"
    assert row["shadow_bracket"]["full_vaporock_Pa"] == pytest.approx(0.002032)

    for source_row in reaction["source_table_values"]:
        temperature_K = source_row["T_K"]
        fit_log10_p_pa = coeff["A"] - coeff["B"] / (
            temperature_K + coeff["C"]
        )
        assert fit_log10_p_pa == pytest.approx(
            source_row["fit_log10_P_Na_ref_Pa"],
            abs=1e-6,
        )
        assert fit_log10_p_pa == pytest.approx(
            source_row["log10_P_Na_ref_Pa"],
            abs=0.001,
        )

    assert reaction["fit_residual_dex"]["max_abs"] == pytest.approx(
        0.000118,
        abs=1e-6,
    )
    heldout = reaction["heldout_demaria_comparison"]
    anchor = next(r for r in heldout if r["sample"] == "12022" and r["T_K"] == 1429.0)
    assert anchor["residual_dex_model_minus_demaria"] == pytest.approx(
        -0.3527,
        abs=1e-3,
    )
    assert all(r.get("partial_melt") is True for r in heldout)


def test_na_coherent_pair_and_constant_gamma_golden(
    vapor_pressure_data,
):
    """t-383 coherent pair: L&H standard_reaction_term + constant table gamma."""

    na_row = vapor_pressure_data["metals"]["Na"]
    assert na_row["authority_class"] == "uncertified"
    assert na_row["fit_target"] == "standard_reaction_term"
    assert na_row["pseudo_antoine_status"] == "inactive_provenance_only"
    assert na_row["coherent_pair"]["standard"] == (
        "lamoreaux_hildenbrand_1984_liquid_nao0_5"
    )
    assert na_row["shadow_bracket"]["full_vaporock_Pa"] == pytest.approx(0.002032)

    account = _wt_pct_to_mol_account(_DEMARIA_12022_WT_PCT)
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    temperature_K = 1429.0
    pO2_bar = 10.0 ** _demaria_12022_log10_po2_bar(temperature_K)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": account},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={
            "pO2_bar": pO2_bar,
            "intrinsic_fO2_log": math.log10(pO2_bar),
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    diagnostic = result.diagnostic or {}

    # Golden tooth: constant table gamma on L&H Pref (P UP vs retired Chase).
    p_na = diagnostic["vapor_pressures_Pa"]["Na"]
    assert p_na == pytest.approx(0.035201224843865266, rel=1e-9)
    # Sign story: UP vs retired Chase pin 0.02684167312949837 (+0.118 dex).
    assert p_na > 0.02684167312949837

    provenance = diagnostic["vapor_pressure_numerator_provenance"]["Na"]
    assert provenance["authority_class"] == "uncertified"
    assert provenance["pseudo_antoine_status"] == "inactive_provenance_only"
    assert provenance["pressure_rail"] == "liquid_oxide_standard_reaction"
    assert provenance["pO2_exponent"] == pytest.approx(-0.25)
    assert provenance["shadow_bracket"]["full_vaporock_Pa"] == pytest.approx(
        0.002032
    )
    # 1429 K is outside gamma_domain_K=[1673,1673] → DRIFT-HIGH suffix.
    assert diagnostic["vapor_pressures_source"]["Na"] == (
        "builtin_authoritative:standard_reaction_term:out_of_gamma_domain"
    )

    species_authority = diagnostic["species_authority"]["Na"]
    assert species_authority["authority_class"] == "uncertified"
    assert species_authority["coherent_pair"]["gamma"] == pytest.approx(1.0e-3)
    assert species_authority["shadow_bracket"]["status"] == (
        "status_bearing_non_authoritative"
    )


def test_demaria_1971_na_heldout_per_sample_residuals(
    vapor_pressure_data,
):
    """Per-sample DeMaria binding; residuals reported inside pre-registered σ at anchor.

    The misbound 1538 K / flat-1396-K-pO2 / 3.2e-2 Pa cross-sample gap pin is
    deleted (t-383 Step 2/3). Residuals are never fitted away (ADR-001).
    """

    account = _wt_pct_to_mol_account(_DEMARIA_12022_WT_PCT)
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    temperature_K = 1429.0
    pO2_bar = 10.0 ** _demaria_12022_log10_po2_bar(temperature_K)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": account},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={
            "pO2_bar": pO2_bar,
            "intrinsic_fO2_log": math.log10(pO2_bar),
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    p_na = result.diagnostic["vapor_pressures_Pa"]["Na"]
    # Extract line_anchor_1429K for 12022 circles (upper line).
    measured_p_na = 7.93e-2
    residual_dex = math.log10(p_na / measured_p_na)
    # Pre-registered digitization σ = 0.30 dex/pt; anchor residual near that band.
    assert residual_dex == pytest.approx(-0.3527, abs=0.01)
    assert abs(residual_dex) < 0.40
    # fO2 slope −0.25 preserved (monatomic ν).
    p_floor = 1e-9
    request_floor = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": account},
            species_formula_registry={},
        ),
        temperature_C=temperature_K - 273.15,
        pressure_bar=1e-6,
        control_inputs={
            "pO2_bar": p_floor,
            "intrinsic_fO2_log": math.log10(p_floor),
        },
    )
    p_na_floor = provider.dispatch(request_floor).diagnostic[
        "vapor_pressures_Pa"
    ]["Na"]
    slope = math.log10(p_na_floor / p_na) / math.log10(p_floor / pO2_bar)
    assert slope == pytest.approx(-0.25, abs=1e-6)


def test_sio_authority_class_emitted_with_authoritative_source_label(
    vapor_pressure_data,
):
    """SiO: machine-readable authority_class demotes builtin_authoritative source."""

    sio_row = vapor_pressure_data["oxide_vapors"]["SiO"]
    assert sio_row["authority_class"] == "uncertified"

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(_si_only_vapor_request_at_T_K(1900.0))
    assert result.status == "ok"
    diagnostic = result.diagnostic or {}

    source = diagnostic["vapor_pressures_source"]["SiO"]
    assert source.startswith("builtin_authoritative:")
    assert "standard_reaction_term" in source

    provenance = diagnostic["vapor_pressure_numerator_provenance"]["SiO"]
    assert provenance["authority_class"] == "uncertified"
    species_authority = diagnostic["species_authority"]["SiO"]
    assert species_authority["authority_class"] == "uncertified"
    # Fail-open tooth: source token alone is not certification.
    assert source != "certified"
    assert "authority_class" in provenance


def test_pairing_metals_authority_class_emitted(
    vapor_pressure_data,
):
    """Ca/Mg/Al/Ti/Cr/Mn pairing rails: authority_class on every changed metal."""

    pairing = ("Ca", "Mg", "Al", "Ti", "Cr", "Mn")
    for species in pairing:
        assert vapor_pressure_data["metals"][species]["authority_class"] == (
            "uncertified"
        )

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    # 2000 K hits Mg/Ca gas rails and Al/Cr/Mn liquid-oxide rails; Ti needs
    # its liquid-oxide band start (1941 K).
    account = {
        "SiO2": 1.0,
        "MgO": 0.4,
        "CaO": 0.3,
        "Al2O3": 0.2,
        "TiO2": 0.1,
        "Cr2O3": 0.05,
        "MnO": 0.05,
    }
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": account},
            species_formula_registry={},
        ),
        temperature_C=2000.0 - 273.15,
        pressure_bar=1e-6,
        control_inputs={
            "pO2_bar": 1e-9,
            "intrinsic_fO2_log": -9.0,
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    diagnostic = result.diagnostic or {}
    sources = diagnostic["vapor_pressures_source"]
    provenance = diagnostic["vapor_pressure_numerator_provenance"]
    species_authority = diagnostic["species_authority"]

    emitted = [sp for sp in pairing if sp in provenance]
    assert emitted, "expected at least one pairing metal pressure entry"
    for species in emitted:
        source = sources[species]
        assert source.startswith("builtin_authoritative:"), species
        assert provenance[species]["authority_class"] == "uncertified", species
        assert species_authority[species]["authority_class"] == "uncertified", (
            species
        )


def test_cro2_non_authoritative_class_survives_authoritative_provider_label(
    vapor_pressure_data,
):
    """CrO2 standard-reaction term remains explicitly non-authoritative."""

    cro2_row = vapor_pressure_data["oxide_vapors"]["CrO2"]
    assert cro2_row["authority_class"] == "analytical_non_authoritative"
    assert cro2_row["valid_range_K"] == [1400.0, 2273.15]

    provider = BuiltinVaporPressureProvider(vapor_pressure_data.catalog_payload)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"Cr2O3": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1800.0 - 273.15,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    diagnostic = result.diagnostic or {}

    source = diagnostic["vapor_pressures_source"]["CrO2"]
    assert source.startswith("builtin_authoritative:")
    assert "standard_reaction_term" in source
    provenance = diagnostic["vapor_pressure_numerator_provenance"]["CrO2"]
    assert provenance["authority_class"] == "analytical_non_authoritative"
    assert diagnostic["species_authority"]["CrO2"]["authority_class"] == (
        "analytical_non_authoritative"
    )


def test_fe_degraded_authority_class_and_typed_degraded_flag(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """Fe degraded path: authority_class + typed degraded_activity_basis flag."""

    fe_row = vapor_pressure_data["metals"]["Fe"]
    assert fe_row["authority_class"] == "uncertified"
    assert fe_row["pseudo_antoine_status"] == "inactive_dormant"

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    no_channel = _fe_redox_request(
        species_formula_registry=sim.species_formula_registry,
        intrinsic_fO2_log=None,
        fO2_log=-4.0,
    )
    result = provider.dispatch(no_channel)
    assert result.status == "ok"
    diagnostic = result.diagnostic or {}

    source = diagnostic["vapor_pressures_source"]["Fe"]
    assert source.startswith("builtin_authoritative:")
    provenance = diagnostic["vapor_pressure_numerator_provenance"]["Fe"]
    # Typed degraded flag class (feo_weight_fraction) + matrix authority class.
    assert provenance["degraded_activity_basis"] == "feo_weight_fraction"
    assert provenance["activity_basis"] == "feo_weight_fraction"
    assert provenance["authority_class"] == "uncertified"
    assert diagnostic["species_authority"]["Fe"]["authority_class"] == (
        "uncertified"
    )
    assert fe_row.get("pseudo_antoine_status") == "inactive_dormant"
    assert any(
        "degraded_activity_basis=feo_weight_fraction" in warning
        for warning in result.warnings
    )


class _LegacyInternalAnalyticalModel(EquilibriumMixin):
    def __init__(self, vapor_pressure_data, melt=None):
        self.vapor_pressures = vapor_pressure_data
        self.melt = melt or _CaOnlyMelt()

    def _commanded_pO2_bar(self):
        return 1e-9

    def _compute_intrinsic_melt_fO2(self):
        return -9.0


class _SingleOxideMelt:
    def __init__(self, oxide: str, *, temperature_K: float):
        self._oxide = oxide
        self.temperature_C = temperature_K - 273.15
        self.p_total_mbar = 1e-3
        self.melt_fO2_log = -9.0
        self.fO2_log = -9.0
        self.oxygen_reservoir = None

    def composition_wt_pct(self):
        return {self._oxide: 100.0}


@pytest.mark.parametrize(
    ("a_value", "reason"),
    ((None, "missing_antoine_A"), (-1.0, "nonpositive_antoine_A")),
    ids=("missing-A", "nonpositive-A"),
)
def test_equilibrium_reports_skipped_metal_antoine_A(
    vapor_pressure_data, a_value, reason
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    row = data["metals"]["Fe"]
    row["fit_target"] = "pure_component_psat"
    row["interval_required"] = False
    row.pop("liquid_oxide_standard_reaction", None)
    row.pop("gas_rail_standard_reaction", None)
    row["pure_component_antoine"] = {"B": 0.0, "C": 0.0}
    _set_antoine_a(row["pure_component_antoine"], a_value)
    row["antoine"] = dict(row["pure_component_antoine"])

    result = _LegacyInternalAnalyticalModel(
        data,
        melt=_FeOnlyHighTMelt(),
    )._internal_analytical_equilibrium()

    _assert_antoine_skip_or_finite_intercept_pressure(
        result,
        species="Fe",
        site="equilibrium.internal_analytical.metal_antoine",
        a_value=a_value,
        reason=reason,
        temperature_K=1873.15,
    )


@pytest.mark.parametrize(
    ("a_value", "reason"),
    ((None, "missing_antoine_A"), (-1.0, "nonpositive_antoine_A")),
    ids=("missing-A", "nonpositive-A"),
)
def test_equilibrium_reports_skipped_liquid_oxide_antoine_A(
    vapor_pressure_data, a_value, reason
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    block = data["metals"]["Al"]["liquid_oxide_standard_reaction"]
    block["antoine"] = {"B": 0.0, "C": 0.0}
    _set_antoine_a(block["antoine"], a_value)

    result = _LegacyInternalAnalyticalModel(
        data,
        melt=_AlOnlyMelt(),
    )._internal_analytical_equilibrium()

    _assert_antoine_skip_or_finite_intercept_pressure(
        result,
        species="Al",
        site="equilibrium.internal_analytical.liquid_oxide_antoine",
        a_value=a_value,
        reason=reason,
        temperature_K=1800.0,
    )


@pytest.mark.parametrize(
    ("a_value", "reason"),
    ((None, "missing_antoine_A"), (-1.0, "nonpositive_antoine_A")),
    ids=("missing-A", "nonpositive-A"),
)
def test_equilibrium_reports_skipped_gas_rail_antoine_A(
    vapor_pressure_data, a_value, reason
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    block = data["metals"]["Mg"]["gas_rail_standard_reaction"]
    block["status"] = "active"
    block["authoritative"] = True
    block["antoine"] = {"B": 0.0, "C": 0.0}
    _set_antoine_a(block["antoine"], a_value)

    result = _LegacyInternalAnalyticalModel(
        data,
        melt=_MgOnlyMelt(1800.0),
    )._internal_analytical_equilibrium()

    _assert_antoine_skip_or_finite_intercept_pressure(
        result,
        species="Mg",
        site="equilibrium.internal_analytical.gas_rail_antoine",
        a_value=a_value,
        reason=reason,
        temperature_K=1800.0,
    )


@pytest.mark.parametrize(
    ("a_value", "reason"),
    ((None, "missing_antoine_A"), (-1.0, "nonpositive_antoine_A")),
    ids=("missing-A", "nonpositive-A"),
)
def test_equilibrium_reports_skipped_oxide_vapor_antoine_A(
    vapor_pressure_data, a_value, reason
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    row = data["oxide_vapors"]["SiO"]
    row["antoine"] = {"B": 0.0, "C": 0.0}
    _set_antoine_a(row["antoine"], a_value)

    result = _LegacyInternalAnalyticalModel(
        data,
        melt=_SiOnlyMelt(),
    )._internal_analytical_equilibrium()

    _assert_antoine_skip_or_finite_intercept_pressure(
        result,
        species="SiO",
        site="equilibrium.internal_analytical.oxide_vapor_antoine",
        a_value=a_value,
        reason=reason,
        temperature_K=1900.0,
    )


@pytest.mark.parametrize(
    "rail",
    ("metal", "liquid_oxide", "gas_rail", "oxide_vapor"),
)
def test_equilibrium_raises_public_error_for_invalid_antoine_coefficients(
    vapor_pressure_data, rail
) -> None:
    data = copy.deepcopy(vapor_pressure_data)
    coefficients = {"A": float("inf"), "B": 0.0, "C": 0.0}
    if rail == "metal":
        row = data["metals"]["Fe"]
        row["fit_target"] = "pure_component_psat"
        row["interval_required"] = False
        row.pop("liquid_oxide_standard_reaction", None)
        row.pop("gas_rail_standard_reaction", None)
        row["pure_component_antoine"] = coefficients
        row["antoine"] = dict(coefficients)
        model = _LegacyInternalAnalyticalModel(data, melt=_FeOnlyHighTMelt())
    elif rail == "liquid_oxide":
        data["metals"]["Al"]["liquid_oxide_standard_reaction"][
            "antoine"
        ] = coefficients
        model = _LegacyInternalAnalyticalModel(data, melt=_AlOnlyMelt())
    elif rail == "gas_rail":
        block = data["metals"]["Mg"]["gas_rail_standard_reaction"]
        block["status"] = "active"
        block["authoritative"] = True
        block["antoine"] = coefficients
        model = _LegacyInternalAnalyticalModel(data, melt=_MgOnlyMelt(1800.0))
    else:
        data["oxide_vapors"]["SiO"]["antoine"] = coefficients
        model = _LegacyInternalAnalyticalModel(data, melt=_SiOnlyMelt())

    with pytest.raises(VaporPressureComputationError):
        model._internal_analytical_equilibrium()


def test_legacy_sio_continues_below_reference(vapor_pressure_data, monkeypatch):
    model = _LegacyInternalAnalyticalModel(vapor_pressure_data, melt=_SiOnlyMelt())
    monkeypatch.setattr(model, "_vacuum_floor_bar", lambda: 1.3e-12)
    answers = {}
    for oxygen in (1.3e-12, 1e-9):
        monkeypatch.setattr(model, "_headspace_transport_pO2_bar", lambda: oxygen)
        answers[oxygen] = model._internal_analytical_equilibrium().vapor_pressures_Pa["SiO"]
    # Fixed source/temperature: the SiO reaction's -1/2 oxygen exponent must
    # continue below the reference, independently of the simulated body floor.
    assert answers[1.3e-12] / answers[1e-9] == pytest.approx((1.3e-12 / 1e-9) ** -0.5)


def test_legacy_internal_analytical_oxide_antoine_pressure_pin(
    vapor_pressure_data,
):
    result = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_SiOnlyMelt(),
    )._internal_analytical_equilibrium()

    assert result.vapor_pressures_Pa["SiO"].hex() == "0x1.6adedc06bbbddp+2"


def test_active_gas_rail_antoine_pressure_pins(vapor_pressure_data):
    temperature_K = 1800.0
    for species, oxide, expected_legacy, expected_reference in (
        (
            "Mg",
            "MgO",
            "0x1.efe4942a447a5p-6",
            "0x1.00ed0517db95cp-20",
        ),
        (
            "Ca",
            "CaO",
            "0x1.b812a1f81f513p-20",
            "0x1.c80294cd9e503p-35",
        ),
    ):
        data = copy.deepcopy(vapor_pressure_data)
        gas_rail = data["metals"][species]["gas_rail_standard_reaction"]
        gas_rail["status"] = "active"
        gas_rail["authoritative"] = True
        legacy_melt = (
            _MgOnlyMelt(temperature_K)
            if species == "Mg"
            else _CaOnlyMelt()
        )
        legacy_melt.temperature_C = temperature_K - 273.15
        legacy = _LegacyInternalAnalyticalModel(
            data,
            melt=legacy_melt,
        )._internal_analytical_equilibrium()
        assert legacy.vapor_pressures_Pa[species].hex() == expected_legacy

        request = IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=ProviderAccountView(
                accounts={"process.cleaned_melt": {oxide: 1.0}},
                species_formula_registry={},
            ),
            temperature_C=temperature_K - 273.15,
            pressure_bar=1e-6,
            control_inputs={"pO2_bar": 1e-9},
        )
        provider = BuiltinVaporPressureProvider(data).dispatch(request)
        provenance = provider.diagnostic[
            "vapor_pressure_numerator_provenance"
        ][species]
        assert provenance["P_reference_Antoine_Pa"].hex() == (
            expected_reference
        )


def test_metal_antoine_range_extrapolation_is_diagnostic(
    vapor_pressure_data,
):
    assert vapor_pressure_data["metals"]["Ca"]["valid_range_K"] == [1115, 1757]
    assert (
        vapor_pressure_data["metals"]["Ca"]["pure_component_antoine"]["valid_range_K"]
        == [1254, 1712]
    )
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)

    result = provider.dispatch(_ca_range_extrapolation_request())

    assert result.status == "ok"
    legacy = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_CaOnlyMelt(),
    )._internal_analytical_equilibrium()
    assert legacy.vapor_pressures_Pa["Ca"].hex() == "0x1.a2f3f64f221b0p-15"
    ca_reference = result.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Ca"]["P_reference_Antoine_Pa"]
    assert ca_reference.hex() == "0x1.811d48ae3e8dbp+16"
    assert result.diagnostic["vapor_pressures_Pa"]["Ca"] > 0.0
    assert result.diagnostic["vapor_pressures_Pa"]["Ca"].hex() == (
        "0x1.a2f3f64f221b0p-15"
    )
    extrapolation = result.diagnostic[
        "extrapolated_beyond_valid_range_K"
    ]["Ca"]
    assert extrapolation["temperature_K"] == pytest.approx(
        _CA_RANGE_EXTRAPOLATION_T_K
    )
    assert tuple(extrapolation["valid_range_K"]) == (1254.0, 1712.0)
    assert any(
        "Ca metal Antoine fit extrapolated beyond valid_range_K" in warning
        for warning in result.warnings
    )


def test_fe_pure_component_antoine_provider_pressure_pin(vapor_pressure_data):
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"FeO": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1650.0 - 273.15,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )

    result = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(request)
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["Fe"]

    assert provenance["P_reference_Antoine_Pa"].hex() == (
        "0x1.9d58c589d10a1p-1"
    )
    assert result.diagnostic["vapor_pressures_Pa"]["Fe"].hex() == (
        "0x1.1f0c7cf66d4d7p-3"
    )


def test_mg_reconstructed_bridge_derivation_and_declared_bounds(
    vapor_pressure_data,
):
    mg_data = vapor_pressure_data["metals"]["Mg"]
    mg_coeff = mg_data["pure_component_antoine"]
    assert mg_coeff["source_certified_range_K"] == [701, 1361]
    assert mg_coeff["valid_range_K"] == [701, 1361]
    gas_rail = mg_data["gas_rail_standard_reaction"]
    # The gas rail remains dormant provenance; the bridge upper is Pref_GF.
    assert gas_rail.get("status") == "dormant_non_authoritative"
    assert gas_rail["source_certified_range_K"] == [1366, 2273.15]
    segment = mg_data["reconstructed_vapor_pressure_segment"]
    assert segment["authority_status"] == (
        VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_STATUS
    )
    assert segment["authority_flag"] == (
        VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG
    )
    assert segment["range_K"] == [1361, 1366]
    assert "DECLARED RECONSTRUCTION" in segment["provenance"]
    assert "REF-033 CRC.b/Stull" in segment["provenance"]
    assert "1361 K, 100000 Pa endpoint" in segment["provenance"]
    assert "pin at 1366 K" in segment["provenance"]

    lower = reconstructed_vapor_pressure_authority_limit(
        "Mg", mg_data, 1361.0, consumer="test"
    )
    upper = reconstructed_vapor_pressure_authority_limit(
        "Mg", mg_data, 1366.0, consumer="test"
    )
    assert lower is not None
    assert upper is not None
    assert lower["pressure_Pa"] == pytest.approx(100000.0)
    # Upper anchor is Pref_GF at 1366 K (not dormant TE Pref_GR).
    expected_upper = 6.020045850530698e-13
    assert upper["pressure_Pa"] == pytest.approx(expected_upper, rel=1e-14)
    assert "Pref_GF" in segment["provenance"]


@pytest.mark.parametrize("temperature_K", [1361.0, 1361.171])
def test_mg_reconstructed_bridge_emits_typed_provider_diagnostic(
    vapor_pressure_data,
    temperature_K,
):
    """Bridge applies on the condensed rail below boil (≤1361 K certified side).

    Above Mg boil (1363.15 K), Builtin uses gas_fugacity; reconstructed-segment
    diagnostics are therefore condensed-rail only.
    """
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)

    result = provider.dispatch(_mg_vapor_request_at_T_K(temperature_K))

    assert result.status == "ok"
    assert result.diagnostic["vapor_pressures_Pa"]["Mg"] > 0.0
    assert "Mg" not in result.diagnostic["extrapolated_beyond_valid_range_K"]
    assert "reconstructed_vapor_pressure_segment" in (
        result.diagnostic["vapor_pressures_source"]["Mg"]
    )
    authority = result.diagnostic["vapor_pressure_authority"]
    assert authority["status"] == "authority_limited"
    assert authority[VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG] is True
    limit = authority["authority_limits"]["Mg"]
    assert limit["authority_status"] == (
        VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_STATUS
    )
    assert limit[VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG] is True
    assert tuple(limit["segment_range_K"]) == (1361.0, 1366.0)
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["Mg"]
    assert provenance[VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG] is True
    assert provenance["P_reference_Antoine_Pa"] == pytest.approx(
        limit["pressure_Pa"]
    )


@pytest.mark.parametrize("temperature_K", [1363.15, 1366.0])
def test_mg_above_boil_uses_gas_fugacity_not_reconstructed_bridge(
    vapor_pressure_data,
    temperature_K,
):
    """b-147: at/above boil the demoted gas_rail falls through to gas_fugacity."""
    result = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(
        _mg_vapor_request_at_T_K(temperature_K)
    )
    assert result.status == "ok"
    assert result.diagnostic["vapor_pressures_Pa"]["Mg"] > 0.0
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["Mg"]
    assert provenance["pressure_rail"] == "gas_fugacity"
    assert "gas_standard_fugacity" in result.diagnostic["vapor_pressures_source"][
        "Mg"
    ]


@pytest.mark.parametrize("temperature_K", [1360.999, 1366.001])
def test_mg_reconstructed_bridge_flag_absent_outside_segment(
    vapor_pressure_data,
    temperature_K,
):
    result = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(
        _mg_vapor_request_at_T_K(temperature_K)
    )

    authority = result.diagnostic["vapor_pressure_authority"]
    assert authority["status"] == "authoritative"
    assert authority[VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG] is False
    assert authority["authority_limits"] == {}
    assert "reconstructed_vapor_pressure_segment" not in (
        result.diagnostic["vapor_pressures_source"]["Mg"]
    )


@pytest.mark.parametrize("temperature_K", [2273.151])
def test_mg_provider_accepts_process_cap_under_gas_fugacity(
    vapor_pressure_data,
    temperature_K,
):
    """b-147: with TE gas_rail dormant, high-T uses JANAF gas_fugacity.

    Ellingham gas-metal segments cover to 2600 K, so the historical
    gas_rail upper bound 2273.15 is no longer a hard refuse for the live
    high-T path. Process-cap T just above 2273.15 remains OK.
    """
    result = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(
        _mg_vapor_request_at_T_K(temperature_K)
    )
    assert result.status == "ok"
    assert result.diagnostic["vapor_pressures_Pa"]["Mg"] > 0.0
    assert (
        result.diagnostic["vapor_pressure_numerator_provenance"]["Mg"][
            "pressure_rail"
        ]
        == "gas_fugacity"
    )


def test_mg_source_range_guard_refuses_below_total_certified_envelope(
    vapor_pressure_data,
):
    with pytest.raises(
        VaporPressureRangeError,
        match=r"source_certified_range_K=\[701, 2273\.15\]",
    ):
        require_antoine_source_certified_temperature(
            "Mg",
            vapor_pressure_data["metals"]["Mg"],
            "pure_component_antoine",
            700.0,
            consumer="test",
        )


@pytest.mark.parametrize("temperature_K", [701.0, 2273.15])
def test_mg_provider_accepts_total_certified_envelope_endpoints(
    vapor_pressure_data,
    temperature_K,
):
    result = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(
        _mg_vapor_request_at_T_K(temperature_K)
    )

    assert result.status == "ok"
    assert result.diagnostic["vapor_pressure_authority"][
        VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG
    ] is False


@pytest.mark.parametrize("temperature_K", [1366.001, 1873.0])
def test_mg_gas_fugacity_is_independent_of_antoine_coefficients(
    vapor_pressure_data,
    temperature_K,
):
    """b-147: high-T gas_fugacity is independent of pure-component Antoine."""
    baseline_data = copy.deepcopy(vapor_pressure_data)
    no_antoine_data = copy.deepcopy(vapor_pressure_data)
    no_antoine_data["metals"]["Mg"].pop("pure_component_antoine")

    baseline = BuiltinVaporPressureProvider(baseline_data).dispatch(
        _mg_vapor_request_at_T_K(temperature_K)
    )
    without_antoine = BuiltinVaporPressureProvider(no_antoine_data).dispatch(
        _mg_vapor_request_at_T_K(temperature_K)
    )

    assert without_antoine.status == "ok"
    assert without_antoine.diagnostic["vapor_pressures_Pa"]["Mg"] == pytest.approx(
        baseline.diagnostic["vapor_pressures_Pa"]["Mg"]
    )
    provenance = without_antoine.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Mg"]
    assert provenance["pressure_rail"] == "gas_fugacity"
    assert "P_reference_Antoine_Pa" not in provenance
    assert "gas_standard_fugacity" in provenance["source_label"]

    graph_pressure = ellingham_graph.effective_equilibrium_pressure_Pa(
        "Mg",
        temperature_K,
        1e-9,
        vapor_pressure_data=no_antoine_data,
        a_oxide=1.0,
    )
    baseline_graph_pressure = ellingham_graph.effective_equilibrium_pressure_Pa(
        "Mg",
        temperature_K,
        1e-9,
        vapor_pressure_data=baseline_data,
        a_oxide=1.0,
    )
    assert graph_pressure == pytest.approx(baseline_graph_pressure)


def test_legacy_mg_rails_use_reconstructed_bridge_and_ignore_gas_antoine(
    vapor_pressure_data,
):
    # Condensed-rail bridge band (certified pure-comp upper 1361 K side).
    for temperature_K in (1361.0, 1361.171):
        result = _LegacyInternalAnalyticalModel(
            vapor_pressure_data,
            melt=_MgOnlyMelt(temperature_K),
        )._internal_analytical_equilibrium()
        assert result.vapor_pressures_Pa["Mg"] > 0.0
        authority = result.diagnostics["vapor_pressure_authority"]
        assert authority[VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG] is True
        assert authority["authority_limits"]["Mg"]["authority_status"] == (
            VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_STATUS
        )

    # b-147: at/above boil, demoted gas_rail falls through to gas_fugacity
    # (no reconstructed-segment flag on the gas path).
    for temperature_K in (1363.15, 1366.0, 1366.001):
        result = _LegacyInternalAnalyticalModel(
            vapor_pressure_data,
            melt=_MgOnlyMelt(temperature_K),
        )._internal_analytical_equilibrium()
        assert result.vapor_pressures_Pa["Mg"] > 0.0
        assert result.diagnostics["vapor_pressure_authority"][
            VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG
        ] is False
        assert "gas_standard_fugacity" in result.vapor_pressures_source["Mg"]

    # Just below the reconstructed segment remains pure-comp without bridge flag.
    result = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_MgOnlyMelt(1360.999),
    )._internal_analytical_equilibrium()
    assert result.vapor_pressures_Pa["Mg"].hex() == "0x1.10315b6351d19p-26"
    assert result.diagnostics["vapor_pressure_authority"][
        VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG
    ] is False

    below_range = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_MgOnlyMelt(700.0),
    )._internal_analytical_equilibrium()
    assert "Mg" not in below_range.vapor_pressures_Pa
    assert any(
        "species=Mg consumer=legacy_condensed_rail" in warning
        for warning in below_range.warnings
    )

    # High-T process-cap under gas_fugacity remains live (Ellingham to 2600 K).
    high = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_MgOnlyMelt(2273.151),
    )._internal_analytical_equilibrium()
    assert high.vapor_pressures_Pa["Mg"] > 0.0
    assert "gas_standard_fugacity" in high.vapor_pressures_source["Mg"]

    baseline = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_MgOnlyMelt(1873.0),
    )._internal_analytical_equilibrium()
    no_antoine_data = copy.deepcopy(vapor_pressure_data)
    no_antoine_data["metals"]["Mg"].pop("pure_component_antoine")
    without_antoine = _LegacyInternalAnalyticalModel(
        no_antoine_data,
        melt=_MgOnlyMelt(1873.0),
    )._internal_analytical_equilibrium()

    assert without_antoine.vapor_pressures_Pa["Mg"] == pytest.approx(
        baseline.vapor_pressures_Pa["Mg"]
    )
    # b-147: high-T path is gas_fugacity (TE gas_rail dormant).
    assert "gas_standard_fugacity" in without_antoine.vapor_pressures_source["Mg"]


def test_sio_source_validated_domain_covers_process_envelope(
    vapor_pressure_data,
):
    """Branch (a): 1400-2273.15 K is source-validated, not diagnostic-limited."""
    sio_data = vapor_pressure_data["oxide_vapors"]["SiO"]
    assert sio_data["valid_range_K"] == [1400, 2273.15]
    assert "extrapolation_allowed_range_K" not in sio_data
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)

    in_range = provider.dispatch(_si_only_vapor_request_at_T_K(1900.0))
    mid_envelope = provider.dispatch(_si_only_vapor_request_at_T_K(2023.15))
    process_cap = provider.dispatch(_si_only_vapor_request_at_T_K(2273.15))

    assert in_range.status == "ok"
    assert mid_envelope.status == "ok"
    assert process_cap.status == "ok"
    # Pre-pilot hex captures at clean HEAD 1daa41b0; these pin arithmetic,
    # not empirical accuracy (the source-grounded anchors below still apply).
    assert in_range.diagnostic["vapor_pressures_Pa"]["SiO"].hex() == (
        "0x1.6adedc06bbbddp+2"
    )
    assert process_cap.diagnostic["vapor_pressures_Pa"]["SiO"].hex() == (
        "0x1.06962f1845780p+14"
    )
    for result in (in_range, mid_envelope, process_cap):
        assert result.diagnostic["vapor_pressures_Pa"]["SiO"] > 0.0
        assert "SiO" not in result.diagnostic["extrapolated_beyond_valid_range_K"]
        sio_source = result.diagnostic["vapor_pressures_source"]["SiO"]
        assert sio_source == "builtin_authoritative:standard_reaction_term"
        assert "extrapolated_beyond_valid_range_K" not in sio_source


def test_sio_hard_vacuum_anchor_restored_without_weight_fraction_proxy(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    lunar_mare_mol = {
        "FeO": 0.13531878,
        "MgO": 0.13157064,
        "SiO2": 0.43638096,
        "CaO": 0.29672962,
    }
    request = replace(
        _si_only_vapor_request_at_T_K(2023.15),
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": lunar_mare_mol},
            species_formula_registry={},
        ),
    )

    result = provider.dispatch(request)
    pressure = result.diagnostic["vapor_pressures_Pa"]["SiO"]
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["SiO"]

    assert 45.0 <= pressure <= 50.0
    assert provenance["melt_oxide_activity"] == pytest.approx(0.43638096)
    assert provenance["melt_oxide_activity"] != pytest.approx(0.45805455)
    # In-domain after branch (a) domain extension — ledger-eligible uncertified.
    sio_source = result.diagnostic["vapor_pressures_source"]["SiO"]
    assert sio_source == "builtin_authoritative:standard_reaction_term"
    assert "SiO" not in result.diagnostic["extrapolated_beyond_valid_range_K"]


def test_absent_metals_do_not_emit_range_warnings(vapor_pressure_data):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    request = _si_only_vapor_request_at_T_K(1923.15)

    result = provider.dispatch(request)

    assert result.status == "ok"
    metal_species = set(vapor_pressure_data["metals"])
    assert metal_species.isdisjoint(
        result.diagnostic["extrapolated_beyond_valid_range_K"]
    )
    assert metal_species.isdisjoint(
        result.diagnostic["ellingham_extrapolated_beyond_fit_range_K"]
    )
    assert all(
        not any(warning.startswith(f"{species} ") for warning in result.warnings)
        for species in metal_species
    )

    present_k = provider.dispatch(
        replace(
            request,
            account_view=ProviderAccountView(
                accounts={
                    "process.cleaned_melt": {"SiO2": 1.0, "K2O": 0.1},
                },
                species_formula_registry={},
            ),
        )
    )
    assert any(
        warning.startswith("K ") and "extrapolated" in warning
        for warning in present_k.warnings
    )


def test_builtin_provider_marks_sio_standard_reaction_source_authoritative(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(_si_only_vapor_request_at_T_K(1899.0))

    source = result.diagnostic["vapor_pressures_source"]["SiO"]
    assert source == "builtin_authoritative:standard_reaction_term"


@pytest.mark.parametrize("temperature_K", [2273.16, 2473.15])
def test_sio_oxide_vapor_extrapolation_predicts_with_certified_band(
    vapor_pressure_data,
    temperature_K,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(_si_only_vapor_request_at_T_K(temperature_K))
    diagnostic = result.diagnostic
    notice = diagnostic["extrapolated_beyond_valid_range_K"]["SiO"]

    assert result.status == "ok"
    expected_pressure_hex = {
        2273.16: "0x1.06a22b824f7d9p+14",
        2473.15: "0x1.b07b42f1a89aep+18",
    }
    assert diagnostic["vapor_pressures_Pa"]["SiO"].hex() == (
        expected_pressure_hex[temperature_K]
    )
    assert notice == {
        "temperature_K": temperature_K,
        "valid_range_K": (1400.0, 2273.15),
        "authority_level": "extrapolated",
        "certified_band": {
            "temperature_K": (1400.0, 2273.15),
        },
        "reason": "oxide_vapor_pressure_out_of_validated_range",
    }
    assert diagnostic["vapor_pressure_numerator_provenance"]["SiO"][
        "extrapolation_notice"
    ] == notice
    source = diagnostic["vapor_pressures_source"]["SiO"]
    assert source == (
        "builtin_extrapolation_limited:standard_reaction_term:"
        "extrapolated_beyond_valid_range_K"
    )
    from simulator.grind_preflight import _is_noncertifying_vapor_extrapolation

    assert _is_noncertifying_vapor_extrapolation("SiO", source)


def test_ca2_compiled_oxide_extrapolation_keeps_source_reason_and_certified_band(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(_request_for_oxide_at_T_K("CaO", 1638.15))
    evaluator = provider._vapour_rail_catalog.evaluator_for_hot_train(
        "Ca2",
        process_phase=None,
    )

    assert result.status == "ok"
    assert evaluator is not None
    notice = result.diagnostic["extrapolated_beyond_valid_range_K"]["Ca2"]
    # Mutation pinned: using the evaluator's out_of_range_status as the reason
    # replaces the source-domain reason while the predicted pressure stays finite.
    assert result.diagnostic["vapor_pressures_Pa"]["Ca2"] > 0.0
    assert notice["reason"] == "oxide_vapor_pressure_out_of_validated_range"
    assert notice["reason"] != notice["status"]
    assert notice["status"] == evaluator.out_of_range_status
    assert notice["authority_level"] == "extrapolated"
    assert tuple(notice["certified_band"]["temperature_K"]) == (
        evaluator.valid_temperature_K
    )
    assert result.diagnostic["vapor_pressure_numerator_provenance"]["Ca2"][
        "extrapolation_notice"
    ] == notice


def test_compiled_source_activity_floor_is_reported_without_changing_pressure(
    vapor_pressure_data, monkeypatch
):
    activity = {"value": 1.0e-310}

    def with_activity(*args, **kwargs):
        from simulator.chemistry.melt_activity import MeltOxideActivity

        parent = args[0]
        return MeltOxideActivity(
            parent_oxide=parent,
            single_cation_component=parent,
            gamma=1.0,
            x_single_cation=activity["value"],
            activity=activity["value"],
            citation="test activity injection",
        )

    monkeypatch.setattr(
        vapor_pressure_module, "_high_t_activity_for_parent", with_activity
    )
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    out_of_band_temperature = 1300.0
    out_of_band = provider.dispatch(
        _request_for_oxide_at_T_K("Al2O3", out_of_band_temperature)
    )
    assert out_of_band.status == "ok"
    out_of_band_notice = out_of_band.diagnostic[
        "extrapolated_beyond_valid_range_K"
    ]["AlO"]
    assert out_of_band_notice["reason"] == (
        "oxide_vapor_pressure_out_of_validated_range"
    )
    assert tuple(out_of_band_notice["certified_band"]["temperature_K"]) == (
        1400.0,
        2273.15,
    )
    out_of_band_provenance = out_of_band.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["AlO"]
    assert out_of_band_provenance["source_activity_floor_notice"]["reason"] == (
        vapor_pressure_module.COMPILED_SOURCE_ACTIVITY_FLOOR_REASON
    )
    assert out_of_band_provenance["extrapolation_notice"] == out_of_band_notice

    in_band_temperature = 1836.58
    activity["value"] = 1.0e-310
    in_band = provider.dispatch(
        _request_for_oxide_at_T_K("Al2O3", in_band_temperature)
    )
    assert in_band.status == "ok"
    in_band_provenance = in_band.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["AlO"]
    floor_notice = in_band_provenance["source_activity_floor_notice"]
    threshold = vapor_pressure_module.COMPILED_SOURCE_ACTIVITY_FLOOR
    assert floor_notice == {
        "authority_level": "extrapolated",
        "reason": vapor_pressure_module.COMPILED_SOURCE_ACTIVITY_FLOOR_REASON,
        "certified_band": {"source_activity": (threshold, 1.0)},
        "source_activity_used": 1.0e-310,
    }
    assert in_band_provenance["extrapolation_notice"] == floor_notice
    evaluator = provider._vapour_rail_catalog.evaluator_for_hot_train(
        "AlO", process_phase=None
    )
    assert evaluator is not None
    floor_pressure = evaluator.evaluate(
        in_band_temperature, source_activity=threshold, pO2_bar=1.0e-9
    ).pressure_pa
    raw_pressure = evaluator.evaluate(
        in_band_temperature, source_activity=activity["value"], pO2_bar=1.0e-9
    ).pressure_pa
    provider_pressure = in_band.diagnostic["vapor_pressures_Pa"]["AlO"]
    assert provider_pressure.hex() == floor_pressure.hex()
    assert provider_pressure.hex() != raw_pressure.hex()
    source = in_band.diagnostic["vapor_pressures_source"]["AlO"]
    assert source.endswith(":" + floor_notice["reason"])
    from simulator.grind_preflight import _is_noncertifying_vapor_extrapolation

    assert _is_noncertifying_vapor_extrapolation("AlO", source)

    activity["value"] = 2.0e-300
    above = provider.dispatch(
        _request_for_oxide_at_T_K("Al2O3", in_band_temperature)
    )
    above_provenance = above.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["AlO"]
    assert "source_activity_floor_notice" not in above_provenance
    assert not above.diagnostic["vapor_pressures_source"]["AlO"].endswith(
        ":" + vapor_pressure_module.COMPILED_SOURCE_ACTIVITY_FLOOR_REASON
    )


def test_sio_extrapolation_notice_reaches_public_numeric_answer(vapor_pressure_data):
    import json
    from simulator.vapour_rail.batch import (
        FLUX_ACTIVATION_EPOCH_RG_MANIFEST,
        FluxActivationContext,
        PressureValue,
    )
    from simulator.vapour_rail.instrumentation import serialize_vapour_answer
    from simulator.vapour_rail.request import VapourResolveState

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(_si_only_vapor_request_at_T_K(2473.15))
    diagnostic = result.diagnostic
    catalog = provider._vapour_rail_catalog
    state = VapourResolveState(
        temperature_K=2473.15,
        process_phase="pyrolysis",
        total_pressure_Pa=0.1,
        fO2_bar=diagnostic["pO2_bar"],
        source_reaction_activities=diagnostic["activities"],
        source_reaction_activity_provider=diagnostic["activities_provider"],
        source_reaction_activity_evidence_refs={"SiO": "t838-provider-replay"},
        source_reaction_activity_standard_states={
            "SiO": catalog.species["SiO"].source_reaction_activity.standard_state,
        },
        source_reaction_activity_provenance=diagnostic[
            "vapor_pressure_numerator_provenance"
        ],
    )
    answer = catalog.resolve_batch(
        {"process.cleaned_melt": {"SiO2": 1.0}},
        state,
        flux_activation_context=FluxActivationContext(
            epoch=FLUX_ACTIVATION_EPOCH_RG_MANIFEST
        ),
    ).channel("SiO")
    assert isinstance(answer.pressure, PressureValue)
    assert answer.pressure.pa > 0.0
    assert answer.is_flux_active
    assert answer.certification_ceiling == "never"
    assert answer.verdict_status == "status_bearing_non_authoritative"
    public = json.loads(json.dumps(serialize_vapour_answer(answer), allow_nan=False))
    assert public["extra"]["extrapolation_notice"] == {
        "temperature_K": 2473.15,
        "valid_range_K": [1400.0, 2273.15],
        "authority_level": "extrapolated",
        "certified_band": {"temperature_K": [1400.0, 2273.15]},
        "reason": "oxide_vapor_pressure_out_of_validated_range",
    }


@pytest.mark.parametrize("temperature_K", [1900.0, 2473.15])
def test_sio_prediction_still_refuses_missing_or_invalid_inputs(
    vapor_pressure_data, temperature_K,
):
    from simulator.vapour_rail.catalog import CatalogCompileError

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    evaluator = provider._vapour_rail_catalog.evaluator_for_hot_train("SiO")
    with pytest.raises(CatalogCompileError, match="explicit source_activity"):
        evaluator.evaluate(temperature_K, pO2_bar=1.0e-9)
    with pytest.raises(CatalogCompileError, match="explicit transport_headspace"):
        evaluator.evaluate(temperature_K, source_activity=1.0)
    for invalid in (-1.0, float("nan")):
        with pytest.raises(CatalogCompileError, match="source_activity"):
            evaluator.evaluate(temperature_K, source_activity=invalid, pO2_bar=1.0e-9)
    with pytest.raises(
        CatalogCompileError, match="pO2_bar",
    ):
        evaluator.evaluate(temperature_K, source_activity=1.0, pO2_bar=float("nan"))


def test_ellingham_fit_band_extrapolation_is_diagnostic(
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
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"FeO": 1.0}},
        species_formula_registry=sim.species_formula_registry,
    )
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=view,
        temperature_C=800.0,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    extrapolation = result.diagnostic[
        "ellingham_extrapolated_beyond_fit_range_K"
    ]["Fe"]
    assert extrapolation["temperature_K"] == pytest.approx(1073.15)
    assert tuple(extrapolation["fit_range_K"]) == ellingham_fit_range_K("Fe")
    assert any(
        "Fe Ellingham JANAF high-T fit extrapolated beyond fit_range_K"
        in warning
        for warning in result.warnings
    )


def test_low_confidence_fe_pseudo_vaporock_fallback_is_omitted_outside_range(
    vapor_pressure_data,
):
    data = copy.deepcopy(vapor_pressure_data)
    assert "pure_component_antoine" in data["metals"]["Fe"]
    data["metals"]["Fe"].pop("pure_component_antoine")
    assert data["metals"]["Fe"]["fit_target"] == "pseudo_psat_backsolved_from_vaporock"
    assert data["metals"]["Fe"]["confidence_tier"] == "low"
    provider = BuiltinVaporPressureProvider(data)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"FeO": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1800.0,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    assert "Fe" not in result.diagnostic["vapor_pressures_Pa"]
    assert any(
        "non_certifying_vapor_pressure_fallback_omitted: species=Fe"
        in warning
        for warning in result.warnings
    )


def test_low_confidence_k_pseudo_vaporock_gas_rail_ignores_condensed_fallback(
    vapor_pressure_data,
):
    data = copy.deepcopy(vapor_pressure_data)
    data["metals"]["K"]["fit_target"] = "pseudo_psat_backsolved_from_vaporock"
    data["metals"]["K"]["confidence_tier"] = "low"
    provider = BuiltinVaporPressureProvider(data)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"K2O": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1800.0,
        pressure_bar=1e-6,
        # Pin legacy gamma for this pseudo-fit fixture; omitted now selects OpenIMCC above the cap.
        control_inputs={"pO2_bar": 1e-9, "high_t_melt_activity": "constant_gamma"},
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    assert result.diagnostic["vapor_pressures_Pa"]["K"] > 0.0
    assert not any(
        "non_certifying_vapor_pressure_fallback_omitted: species=K" in warning
        for warning in result.warnings
    )
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["K"]
    assert provenance["pressure_rail"] == "gas_fugacity"
    assert provenance["metal_standard_state"] == "gas"
    assert "P_reference_Antoine_Pa" not in provenance
    assert provenance["source_label"].startswith(
        "builtin_extrapolation_limited:gas_standard_fugacity"
    )
    assert provenance["source_label"].endswith(
        "extrapolated_beyond_ellingham_fit_range_K"
    )


def test_default_in_range_builtin_provider_keeps_fe_and_adds_status_bearing_feo(
    vapor_pressure_data, monkeypatch
):
    def reject_only_interval_rows(species, row, coefficient_block):
        if not bool((row or {}).get("interval_required")):
            raise AssertionError(
                f"non-interval row was screened for certification: {species}"
            )

    monkeypatch.setattr(
        vapor_pressure_module,
        "reject_noncertifying_vapor_pressure_row",
        reject_only_interval_rows,
    )
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"FeO": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=_FeOnlyHighTMelt.temperature_C,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )

    provider_result = provider.dispatch(request)
    legacy_result = _LegacyInternalAnalyticalModel(
        vapor_pressure_data, melt=_FeOnlyHighTMelt()
    )._internal_analytical_equilibrium()
    provider_vp = dict(
        (provider_result.diagnostic or {}).get("vapor_pressures_Pa") or {}
    )

    assert set(provider_vp) == set(legacy_result.vapor_pressures_Pa) | {
        "FeO_association_gas"
    }
    assert "Fe" in provider_vp
    assert provider_vp["FeO_association_gas"] > 0.0
    feo_provenance = provider_result.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["FeO_association_gas"]
    assert feo_provenance["authority_class"] == "analytical_non_authoritative"
    assert provider_result.diagnostic["species_authority"]["FeO_association_gas"][
        "authority_class"
    ] == "analytical_non_authoritative"
    for species, pressure in legacy_result.vapor_pressures_Pa.items():
        assert provider_vp[species] == pytest.approx(
            pressure, rel=_VP_TOLERANCE_REL, abs=_VP_TOLERANCE_ABS_PA
        )
    assert not any(
        "non_certifying_vapor_pressure_fallback_omitted" in warning
        for warning in provider_result.warnings
    )


def test_request_level_fo2_below_transport_floor_is_flagged(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"SiO2": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=-20.0,
        control_inputs={},
    )

    result = provider.dispatch(request)
    assert result.status == 'ok'
    assert result.diagnostic['pO2_bar'] == 1e-20
    assert result.diagnostic['vapor_pressures_Pa']['SiO'] > 0
    assert any('authority_level=extrapolated' in note and 'below transport model floor' in note
               for note in result.control_audit.notes)


def test_interval_required_foulant_vapor_row_is_not_certifying(
    vapor_pressure_data,
):
    naf = copy.deepcopy(vapor_pressure_data["foulant_vapor"]["NaF"])
    assert naf["interval_required"] is True
    assert naf["certified_point"] is None
    data = {"metals": {}, "oxide_vapors": {"NaF": naf}}
    provider = BuiltinVaporPressureProvider(data)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"NaF": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )

    with pytest.raises(
        VaporPressureComputationError,
        match="non_certifying_interval_vapor_pressure: species=NaF",
    ):
        provider.dispatch(request)


def test_sio_row_peq_matches_hand_antoine_lunar_low_ti_floor_po2(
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
    account_view = ProviderAccountView(
        accounts={
            "process.cleaned_melt": sim.atom_ledger.mol_by_account(
                "process.cleaned_melt"
            )
        },
        species_formula_registry=sim.species_formula_registry,
    )
    temperature_C = 1650.0
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=account_view,
        temperature_C=temperature_C,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(request)

    sio_row = vapor_pressure_data["oxide_vapors"]["SiO"]
    # P_ref is pinned from the production resolver; floor pO2 is the row
    # reference, so suppression is unity and P_eq = P_ref * a_SiO2.
    p_reference = float.fromhex("0x1.46d98958d96ccp+3")
    oxide_activity = melt_oxide_activity(
        "SiO2",
        account_view.accounts["process.cleaned_melt"],
    )
    assert oxide_activity is not None
    activity = oxide_activity.activity ** float(
        sio_row.get("oxide_activity_exponent", 1.0)
    )
    expected_p_eq = p_reference * activity
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["SiO"]

    # The exact production reference pins the Antoine output for this row.
    assert provenance["P_reference_Antoine_Pa"].hex() == (
        "0x1.46d98958d96ccp+3"
    )
    assert 1.0 < expected_p_eq < 10.0
    assert provenance["activity_factor"] == pytest.approx(activity)
    assert provenance["pO2_bar"] == pytest.approx(1.0e-9)
    assert result.diagnostic["vapor_pressures_Pa"]["SiO"] == pytest.approx(
        expected_p_eq
    )


def test_al2o_provider_applies_single_cation_activity_square_once(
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
    # Controlled two-component melt keeps Al2O above the provider's negligible
    # pressure cutoff while retaining a non-unity activity.
    melt_mol = {"Al2O3": 1.0, "SiO2": 1.0}
    account_view = ProviderAccountView(
        accounts={"process.cleaned_melt": melt_mol},
        species_formula_registry=sim.species_formula_registry,
    )
    production_payload = yaml.safe_load(
        (
            Path(__file__).resolve().parents[2]
            / "data"
            / "vapor_pressures.yaml"
        ).read_text()
    )
    provider = BuiltinVaporPressureProvider(production_payload)
    result = provider.dispatch(
        IntentRequest(
            intent=ChemistryIntent.VAPOR_PRESSURE,
            account_view=account_view,
            temperature_C=1650.0,
            pressure_bar=1.0e-6,
            control_inputs={"pO2_bar": 1.0e-9, "intrinsic_fO2_log": -9.0},
        )
    )
    oxide_activity = melt_oxide_activity("Al2O3", melt_mol)
    assert oxide_activity is not None
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["Al2O"]

    # 2 AlO1.5(l) -> Al2O(g)+O2 gives p proportional to a_AlO1.5^2.
    # Activity is dimensionless. Halving activity would quarter pressure; the
    # provider must not take sqrt(a) before the compiled evaluator squares it.
    assert provenance["activity_factor"] == pytest.approx(
        oxide_activity.activity**2
    )
    evaluator = provider._vapour_rail_catalog.evaluator_for("Al2O")
    expected = evaluator.evaluate(
        1923.15,
        source_activity=oxide_activity.activity,
        pO2_bar=1.0e-9,
    ).pressure_pa
    assert result.diagnostic["vapor_pressures_Pa"]["Al2O"] == pytest.approx(
        expected
    )


@pytest.mark.parametrize("pO2_bar", [-1.0, 0.0])
def test_explicit_transport_po2_rejects_invalid_values(
    vapor_pressure_data,
    pO2_bar,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"SiO2": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": pO2_bar},
    )

    with pytest.raises(ValueError, match="pO2_bar"):
        provider.dispatch(request)


def test_builtin_provider_marks_pure_component_range_extrapolation(
    vapor_pressure_data,
):
    assert vapor_pressure_data["metals"]["Ca"]["valid_range_K"] == [1115, 1757]
    result = _LegacyInternalAnalyticalModel(vapor_pressure_data)._internal_analytical_equilibrium()

    assert result.vapor_pressures_Pa["Ca"] > 0.0
    assert result.vapor_pressures_source["Ca"] == (
        "builtin_authoritative:pure_component_source_equation_fit:"
        "extrapolated_beyond_valid_range_K"
    )
    assert any(
        "Ca metal Antoine fit extrapolated beyond valid_range_K" in warning
        for warning in result.warnings
    )


def test_builtin_provider_exposes_consumable_ellingham_authority_flag(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(_ca_range_extrapolation_request())

    authority = result.diagnostic["ellingham_authority"]
    assert authority["consumer"] == "builtin-vapor-pressure"
    assert authority["status"] == "authoritative"
    assert authority[ELLINGHAM_AUTHORITY_LIMIT_FLAG] is False
    assert authority["extrapolated_beyond_fit_range_K"] == {}
    source_label = result.diagnostic["vapor_pressures_source"]["Ca"]
    assert source_label.startswith("builtin_authoritative:")
    assert source_label.endswith(
        "extrapolated_beyond_valid_range_K"
    )


def test_legacy_fallback_keeps_fe_pure_sidecar_above_pseudo_fit_range(
    vapor_pressure_data,
):
    fe_data = vapor_pressure_data["metals"]["Fe"]
    coefficients, coefficient_block = (
        vapor_pressure_module.vapor_pressure_antoine_coefficients(
            fe_data,
            temperature_K=2250.0,
        )
    )
    assert coefficients is fe_data["pure_component_antoine"]
    assert coefficient_block == vapor_pressure_module.COEFF_BLOCK_PURE_COMPONENT
    assert (
        vapor_pressure_module.vapor_pressure_valid_range_K(
            fe_data,
            coefficient_block,
            temperature_K=2250.0,
        )
        is None
    )

    result = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_FeBeyondEllinghamMelt(),
    )._internal_analytical_equilibrium()

    assert result.vapor_pressures_Pa["Fe"] > 0.0
    assert result.vapor_pressures_source["Fe"] == (
        "builtin_authoritative:pure_component_derived_from_evaluation"
    )
    assert not any(
        warning.startswith("antoine_species_skipped: ")
        and "species=Fe " in warning
        for warning in result.warnings
    )
    # Token match, not substring: "species=Fe" is a prefix of
    # "species=FeO_association_gas", whose skip notice is genuine.
    assert not any(
        "species=Fe" in warning.split()
        for warning in result.warnings
    )


def test_legacy_fallback_grounds_mn_liquid_oxide_standard_reaction(
    vapor_pressure_data,
):
    legacy_model = _LegacyInternalAnalyticalModel(vapor_pressure_data, melt=_MnOnlyMelt())

    result = legacy_model._internal_analytical_equilibrium()

    assert result.vapor_pressures_Pa["Mn"].hex() == "0x1.26b81ca1c9120p+6"
    # Pairing fix: Mn oxide-coupled path is liquid_oxide_standard_reaction.
    # Pure-component Mn sidecars remain NBP/NIST ground-truth only.
    assert "liquid_oxide_standard_reaction" in result.vapor_pressures_source["Mn"]


def test_legacy_and_provider_al_liquid_oxide_antoine_pins(vapor_pressure_data):
    legacy = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_AlOnlyMelt(),
    )._internal_analytical_equilibrium()
    assert legacy.vapor_pressures_Pa["Al"].hex() == "0x1.e236290345d19p-24"

    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"Al2O3": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=_AlOnlyMelt.temperature_C,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )
    provider = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(request)
    provenance = provider.diagnostic["vapor_pressure_numerator_provenance"]["Al"]
    assert provenance["P_reference_Antoine_Pa"].hex() == (
        "0x1.67aa1a079e89bp-46"
    )
    assert provenance["P_eq_Pa"].hex() == "0x1.e236290345d19p-24"


def test_active_provider_labels_mn_liquid_oxide_standard_reaction_end_to_end(
    vapor_pressure_data,
):
    result = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(
        _mn_vapor_request_at_T_K(1873.15)
    )

    assert result.status == "ok"
    source = result.diagnostic["vapor_pressures_source"]["Mn"]
    assert source == "builtin_authoritative:liquid_oxide_standard_reaction"
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["Mn"]
    assert provenance["pressure_rail"] == "liquid_oxide_standard_reaction"
    assert provenance["oxide_standard_state"] == "liquid"
    assert provenance["P_reference_Antoine_Pa"].hex() == (
        "0x1.847691c6a80f5p-13"
    )
    assert provenance["P_eq_Pa"].hex() == "0x1.76e2f79240944p+2"


def test_legacy_fallback_distinguishes_pseudo_fit_from_standard_reaction_source(
    vapor_pressure_data,
):
    class _FeOnlyMelt:
        temperature_C = 1600.0
        p_total_mbar = 1e-3
        melt_fO2_log = -9.0

        def composition_wt_pct(self):
            return {"FeO": 100.0}

    metal_data = {
        "metals": {
            "Fe": {
                "parent_oxide": "FeO",
                "fit_target": "pseudo_psat_backsolved_from_vaporock",
                "residual_dex": 1.4,
                "confidence_tier": "low",
                "antoine": {"A": 5.0, "B": 0.0, "C": 0.0},
            }
        },
        "oxide_vapors": {},
    }
    metal_result = _LegacyInternalAnalyticalModel(
        metal_data,
        # t-006 rail-aware refusals: the condensed-phase pseudo case uses Fe;
        # the K gas-phase pseudo regression lives in its own test below.
        melt=_FeOnlyMelt(),
    )._internal_analytical_equilibrium()
    oxide_result = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_SiOnlyMelt(),
    )._internal_analytical_equilibrium()

    fe_source = metal_result.vapor_pressures_source["Fe"]
    assert fe_source == (
        "vaporock_backsolved_curve_fit:backsolved_vaporock_curve_fit"
    )
    assert "builtin_authoritative" not in fe_source

    assert oxide_result.vapor_pressures_source["SiO"] == (
        "builtin_authoritative:standard_reaction_term"
    )


def test_builtin_provider_marks_mn_above_liquid_oxide_fit_range_extrapolation(
    vapor_pressure_data,
):
    legacy_model = _LegacyInternalAnalyticalModel(
        vapor_pressure_data,
        melt=_MnAboveNbpMelt(),
    )

    result = legacy_model._internal_analytical_equilibrium()

    assert result.vapor_pressures_Pa["Mn"] > 0.0
    # Above liquid_oxide_standard_reaction valid_range_K upper edge, label
    # still names the liquid-oxide rail (not pure-component Ellingham).
    assert "liquid_oxide_standard_reaction" in result.vapor_pressures_source["Mn"]
    assert "extrapolated_beyond_valid_range_K" in result.vapor_pressures_source["Mn"]


def test_active_si_composite_supersedes_legacy_pure_component_sidecar(
    vapor_pressure_data,
):
    assert (
        vapor_pressure_data["metals"]["Si"]["consumer_status"].lower()
        == "active"
    )
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={"process.cleaned_melt": {"SiO2": 1.0}},
            species_formula_registry={},
        ),
        temperature_C=_SiOnlyMelt.temperature_C,
        pressure_bar=1e-6,
        control_inputs={"pO2_bar": 1e-9},
    )

    kernel_vp = dict(
        (provider.dispatch(request).diagnostic or {}).get("vapor_pressures_Pa")
        or {}
    )
    legacy_vp = dict(
        _LegacyInternalAnalyticalModel(
            vapor_pressure_data,
            melt=_SiOnlyMelt(),
        )._internal_analytical_equilibrium().vapor_pressures_Pa
        or {}
    )

    assert "SiO" in kernel_vp
    assert kernel_vp["Si"] > 0.0
    assert legacy_vp["Si"] == kernel_vp["Si"]
    assert kernel_vp["Si"] == pytest.approx(2.9468548936088294e-07)
    assert set(legacy_vp) <= set(kernel_vp)
    assert set(kernel_vp) - set(legacy_vp) == {"Si2", "Si3", "SiO2_gas"}


def test_transport_po2_and_intrinsic_melt_fo2_are_independent(
    vapor_pressure_data,
):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    reduced_redox = _si_only_transport_redox_request(
        transport_pO2_bar=1e-6,
        intrinsic_fO2_log=-12.0,
    )
    oxidized_redox = _si_only_transport_redox_request(
        transport_pO2_bar=1e-6,
        intrinsic_fO2_log=-4.0,
    )

    assert provider._resolve_transport_pO2_bar(reduced_redox) == pytest.approx(
        1e-6
    )
    assert provider._resolve_transport_pO2_bar(oxidized_redox) == pytest.approx(
        1e-6
    )
    assert provider._resolve_intrinsic_melt_fO2_log(
        reduced_redox
    ) == pytest.approx(-12.0)
    assert provider._resolve_intrinsic_melt_fO2_log(
        oxidized_redox
    ) == pytest.approx(-4.0)

    reduced_result = provider.dispatch(reduced_redox)
    oxidized_result = provider.dispatch(oxidized_redox)
    reduced_diag = dict(reduced_result.diagnostic or {})
    oxidized_diag = dict(oxidized_result.diagnostic or {})
    reduced_vp = dict(reduced_diag.get("vapor_pressures_Pa") or {})
    oxidized_vp = dict(oxidized_diag.get("vapor_pressures_Pa") or {})

    assert reduced_diag["pO2_bar"] == pytest.approx(1e-6)
    assert oxidized_diag["pO2_bar"] == pytest.approx(1e-6)
    assert reduced_vp["SiO"] == pytest.approx(oxidized_vp["SiO"])

    lower_transport = _si_only_transport_redox_request(
        transport_pO2_bar=1e-9,
        intrinsic_fO2_log=-12.0,
    )
    assert provider._resolve_intrinsic_melt_fO2_log(
        lower_transport
    ) == pytest.approx(
        provider._resolve_intrinsic_melt_fO2_log(reduced_redox)
    )
    lower_transport_result = provider.dispatch(lower_transport)
    lower_transport_diag = dict(lower_transport_result.diagnostic or {})
    lower_transport_vp = dict(
        lower_transport_diag.get("vapor_pressures_Pa") or {}
    )

    assert lower_transport_diag["pO2_bar"] == pytest.approx(1e-9)
    assert lower_transport_vp["SiO"] > reduced_vp["SiO"]


def test_fe_activity_uses_kress91_only_with_explicit_intrinsic_channel(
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
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    no_channel = _fe_redox_request(
        species_formula_registry=sim.species_formula_registry,
        intrinsic_fO2_log=None,
        fO2_log=-4.0,
    )
    reduced = _fe_redox_request(
        species_formula_registry=sim.species_formula_registry,
        intrinsic_fO2_log=-12.0,
    )
    oxidized = _fe_redox_request(
        species_formula_registry=sim.species_formula_registry,
        intrinsic_fO2_log=-4.0,
    )

    no_channel_result = provider.dispatch(no_channel)
    reduced_result = provider.dispatch(reduced)
    oxidized_result = provider.dispatch(oxidized)
    comp_wt = composition_wt_pct_from_account_view(
        reduced.account_view,
        "process.cleaned_melt",
    )
    static_activity = comp_wt["FeO"] / 100.0
    reduced_activity = reduced_result.diagnostic["activities"]["Fe"]
    oxidized_activity = oxidized_result.diagnostic["activities"]["Fe"]

    # Documented degraded public-caller path: wt-frac remains reachable when
    # intrinsic_fO2_log is absent, but must be typed (not silent).
    no_channel_prov = no_channel_result.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]
    assert no_channel_result.diagnostic["activities"]["Fe"] == pytest.approx(
        static_activity
    )
    assert no_channel_prov["degraded_activity_basis"] == "feo_weight_fraction"
    assert no_channel_prov["activity_basis"] == "feo_weight_fraction"
    assert any(
        "degraded_activity_basis=feo_weight_fraction" in warning
        for warning in no_channel_result.warnings
    )
    assert reduced_activity == pytest.approx(
        kress91_ferrous_feo_activity(
            comp_wt=comp_wt,
            fO2_log=-12.0,
            T_K=1773.15,
            pressure_bar=reduced.pressure_bar,
        )
    )
    assert oxidized_activity == pytest.approx(
        kress91_ferrous_feo_activity(
            comp_wt=comp_wt,
            fO2_log=-4.0,
            T_K=1773.15,
            pressure_bar=oxidized.pressure_bar,
        )
    )
    reduced_prov = reduced_result.diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]
    assert reduced_prov["activity_basis"] == "kress91_ferrous"
    assert reduced_prov["degraded_activity_basis"] is None
    assert reduced_activity > static_activity
    assert oxidized_activity < reduced_activity


def test_kress91_ferrous_feo_activity_no_iron_guards() -> None:
    assert kress91_ferrous_feo_activity(
        comp_wt={},
        fO2_log=-9.0,
        T_K=1773.15,
        pressure_bar=1e-6,
    ) == 0.0
    assert kress91_ferrous_feo_activity(
        comp_wt={"SiO2": 100.0},
        fO2_log=-9.0,
        T_K=1773.15,
        pressure_bar=1e-6,
    ) == 0.0


# ---------------------------------------------------------------------------
# 2. Kernel filter scopes the account view
# ---------------------------------------------------------------------------


def test_kernel_filters_provider_to_cleaned_melt_only(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Even when other accounts hold material, the provider must see only
    ``process.cleaned_melt`` — the kernel account filter is the enforcer."""

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    # Seed an unrelated account so the filter has something to drop.
    sim.atom_ledger.load_external(
        "process.metal_phase", {"Fe": 0.5}, source="test seed",
        material_origin="feedstock",
    )

    seen_accounts: list[frozenset[str]] = []
    original_dispatch = BuiltinVaporPressureProvider.dispatch

    def _spying_dispatch(self, request):
        seen_accounts.append(frozenset(request.account_view.accounts))
        return original_dispatch(self, request)

    BuiltinVaporPressureProvider.dispatch = _spying_dispatch
    try:
        sim._chem_kernel.dispatch(
            ChemistryIntent.VAPOR_PRESSURE,
            temperature_C=1400.0,
            pressure_bar=1e-6,
            control_inputs={"pO2_bar": 1e-9},
        )
    finally:
        BuiltinVaporPressureProvider.dispatch = original_dispatch

    assert seen_accounts, "provider was never dispatched"
    for accounts in seen_accounts:
        assert accounts == frozenset({"process.cleaned_melt"}), (
            "kernel filter leaked an undeclared account into the provider"
        )


# ---------------------------------------------------------------------------
# 3. Provider returns the same values as the legacy stub for a known input
# ---------------------------------------------------------------------------


def test_provider_matches_legacy_internal_analytical_for_known_lunar_composition(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Direct unit-level parity: build a simulator, advance into a campaign
    where the melt has been heated above the 400 K early-exit, then assert
    every species emitted by the legacy path is reproduced by the kernel
    within tolerance."""

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.start_campaign(CampaignPhase.C0)
    # Step a few hours to heat the melt; both paths short-circuit below
    # 400 K, so an exact match before the ramp is uninteresting.
    decision_choice = {
        DecisionType.ROOT_BRANCH: "pyrolysis",
        DecisionType.PATH_AB: "A",
        DecisionType.BRANCH_ONE_TWO: "two",
        DecisionType.C6_PROCEED: "yes",
    }
    while sim.melt.temperature_C < 600.0:
        if sim.paused_for_decision:
            decision = sim.pending_decision
            choice = decision_choice.get(decision.decision_type)
            if choice not in (decision.options or []):
                choice = (decision.options or [None])[0]
            sim.apply_decision(decision.decision_type, choice)
            continue
        sim.step()

    legacy_result = sim._internal_analytical_equilibrium()
    kernel_result = sim._chem_kernel.dispatch(
        ChemistryIntent.VAPOR_PRESSURE,
        temperature_C=sim.melt.temperature_C,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
        control_inputs={
            "pO2_bar": sim._headspace_transport_pO2_bar(),
            "intrinsic_fO2_log": sim.melt.melt_fO2_log,
            "process_phase": "stage0",
        },
    )
    kernel_vp = dict(
        (kernel_result.diagnostic or {}).get("vapor_pressures_Pa") or {}
    )

    assert legacy_result.vapor_pressures_Pa, (
        "legacy stub returned no vapor pressures — the test fixture is not "
        "exercising the path it claims to cover"
    )
    for species, legacy_value in legacy_result.vapor_pressures_Pa.items():
        if species in _REVIEWED_ADDITIVE_CARRIERS:
            continue
        kernel_value = kernel_vp.get(species, 0.0)
        tol = max(
            _VP_TOLERANCE_ABS_PA,
            _VP_TOLERANCE_REL * max(abs(legacy_value), abs(kernel_value)),
        )
        assert abs(kernel_value - legacy_value) <= tol, (
            f"vapor pressure for {species!r} disagrees: legacy={legacy_value:.6g} Pa "
            f"kernel={kernel_value:.6g} Pa (tol={tol:.3g} Pa)"
        )

    # The compiled rail now owns additive NASA carrier rows that the frozen
    # pre-rail stub cannot evaluate. Si is also a reviewed replacement: MC-4b
    # supersedes its pure-component sidecar with the SiO-composed melt-source
    # reaction. All unreviewed existing-species parity remains exact.
    legacy_species = set(legacy_result.vapor_pressures_Pa)
    kernel_species = set(kernel_vp)
    assert legacy_species <= kernel_species
    assert kernel_species - legacy_species <= _REVIEWED_ADDITIVE_CARRIERS
    phosphorus_carriers = {
        "PO",
        "PO2",
        "P2",
        "P4",
        "P4O6",
        "P4O10",
        # 2026-08-05 b-133 adjudication: P2O5_gas tombstone RESTORED (the
        # wave-1B reactivation was wrong) -- it is no longer a kernel carrier.
    }
    assert phosphorus_carriers <= kernel_species
    assert all(kernel_vp[species] > 0.0 for species in phosphorus_carriers)


# ---------------------------------------------------------------------------
# 4. Shadow-parity smoke run across lunar + Mars + asteroid feedstocks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "feedstock_key, additives_kg",
    [
        ("lunar_mare_low_ti", None),
        ("mars_basalt", {"C": 60.0}),
        ("s_type_asteroid_silicate", None),
    ],
)
def test_shadow_parity_across_short_simulation_run(
    feedstock_key,
    additives_kg,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    """For each feedstock, drive the simulator through the C0-into-C2A
    handoff and assert the legacy stub and the kernel dispatch agree at
    every step within tolerance.

    This is the parity gate that justified flipping the VAPOR_PRESSURE
    intent. Keeping it in the suite catches future regressions if a
    later intent flip changes the kernel call shape.
    """

    sim = _build_sim(
        feedstock_key,
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg=additives_kg,
    )
    sim.start_campaign(CampaignPhase.C0)
    decision_choice = {
        DecisionType.ROOT_BRANCH: "pyrolysis",
        DecisionType.PATH_AB: "A",
        DecisionType.BRANCH_ONE_TWO: "two",
        DecisionType.C6_PROCEED: "yes",
    }
    steps = 0
    worst_delta_pa = 0.0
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

        # Compare the legacy and kernel paths at this tick.
        T_C = sim.melt.temperature_C
        if T_C + 273.15 < 400:
            continue
        legacy_result = sim._internal_analytical_equilibrium()
        kernel_result = sim._chem_kernel.dispatch(
            ChemistryIntent.VAPOR_PRESSURE,
            temperature_C=T_C,
            pressure_bar=sim.melt.p_total_mbar / 1000.0,
            control_inputs={
                "pO2_bar": sim._headspace_transport_pO2_bar(),
                "intrinsic_fO2_log": sim.melt.melt_fO2_log,
            },
        )
        kernel_vp = dict(
            (kernel_result.diagnostic or {}).get("vapor_pressures_Pa") or {}
        )
        legacy_vp = dict(legacy_result.vapor_pressures_Pa or {})
        kernel_only = set(kernel_vp) - set(legacy_vp)
        assert kernel_only <= _REVIEWED_ADDITIVE_CARRIERS
        parity_species = (set(legacy_vp) | set(kernel_vp)) - (
            _REVIEWED_ADDITIVE_CARRIERS
        )
        for species in parity_species:
            legacy_value = float(legacy_vp.get(species, 0.0))
            kernel_value = float(kernel_vp.get(species, 0.0))
            delta = abs(legacy_value - kernel_value)
            tol = max(
                _VP_TOLERANCE_ABS_PA,
                _VP_TOLERANCE_REL * max(abs(legacy_value), abs(kernel_value)),
            )
            worst_delta_pa = max(worst_delta_pa, delta)
            assert delta <= tol, (
                f"parity broke for {species!r} at step {steps} "
                f"(T={T_C:.1f} C, feedstock={feedstock_key}): "
                f"legacy={legacy_value:.6g} Pa kernel={kernel_value:.6g} Pa "
                f"delta={delta:.6g} Pa tol={tol:.6g} Pa"
            )

    assert steps > 0, f"smoke run for {feedstock_key} executed zero steps"
    # Sanity: the worst-case observed delta must be at most the largest
    # tolerance band the loop allowed. This is implied by the per-tick
    # assertion but pinned explicitly so the test is self-documenting
    # about what "parity" meant numerically.
    assert worst_delta_pa <= 1.0, (
        f"worst observed parity delta {worst_delta_pa:.6g} Pa is "
        f"suspiciously large for a refactor-only change"
    )


# ---------------------------------------------------------------------------
# 5. The flip is wired: result.vapor_pressures_Pa traces back to the kernel
# ---------------------------------------------------------------------------


def test_get_equilibrium_returns_kernel_vapor_pressures(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """After a successful equilibrium call, the EquilibriumResult's
    vapor_pressures_Pa must match what the kernel dispatch would return.

    Belt-and-braces: catches a future refactor that bypasses the kernel
    in the legacy path."""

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
    while sim.melt.temperature_C < 700.0:
        if sim.paused_for_decision:
            decision = sim.pending_decision
            choice = decision_choice.get(decision.decision_type)
            if choice not in (decision.options or []):
                choice = (decision.options or [None])[0]
            sim.apply_decision(decision.decision_type, choice)
            continue
        sim.step()

    result = sim._get_equilibrium()
    kernel_dispatch = sim._chem_kernel.dispatch(
        ChemistryIntent.VAPOR_PRESSURE,
        temperature_C=sim.melt.temperature_C,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
        control_inputs={
            "pO2_bar": sim._headspace_transport_pO2_bar(),
            "intrinsic_fO2_log": sim.melt.melt_fO2_log,
            "process_phase": "stage0",
        },
    )
    kernel_vp = dict(
        (kernel_dispatch.diagnostic or {}).get("vapor_pressures_Pa") or {}
    )

    # If the kernel produced any vapor pressures, the equilibrium result
    # must mirror them — this is exactly the flip.
    if kernel_vp:
        assert set(result.vapor_pressures_Pa) == set(kernel_vp)
        for species, kernel_value in kernel_vp.items():
            assert result.vapor_pressures_Pa[species] == pytest.approx(
                kernel_value
            )


# ---------------------------------------------------------------------------
# 6. The provider returns transition=None (VAPOR_PRESSURE is diagnostic)
# ---------------------------------------------------------------------------


def test_provider_emits_no_ledger_transition(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """VAPOR_PRESSURE owns no ledger mutation — that belongs to
    EVAPORATION_TRANSITION. The provider must always leave the result
    transition None."""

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
    # Heat the melt and dispatch.
    while sim.melt.temperature_C < 700.0:
        if sim.paused_for_decision:
            decision = sim.pending_decision
            choice = decision_choice.get(decision.decision_type)
            if choice not in (decision.options or []):
                choice = (decision.options or [None])[0]
            sim.apply_decision(decision.decision_type, choice)
            continue
        sim.step()

    result = sim._chem_kernel.dispatch(
        ChemistryIntent.VAPOR_PRESSURE,
        temperature_C=sim.melt.temperature_C,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
        control_inputs={"pO2_bar": sim._commanded_pO2_bar()},
    )
    assert result.transition is None, (
        "VAPOR_PRESSURE is diagnostic per binding spec §3 — provider must "
        "never emit a LedgerTransitionProposal"
    )


# ---------------------------------------------------------------------------
# 7. Below 400 K, both paths return an empty vapor-pressure dict
# ---------------------------------------------------------------------------


def test_provider_short_circuits_below_400_k(vapor_pressure_data):
    """The legacy stub returns an empty result below 400 K (no
    significant evaporation). The provider must do the same so the
    pre-heat hours of every batch stay numerically identical."""

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"SiO2": 10.0, "FeO": 1.0}},
        species_formula_registry={},
    )
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=view,
        temperature_C=25.0,  # Well below 400 K
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={"pO2_bar": 1e-9},
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    assert (result.diagnostic or {}).get("vapor_pressures_Pa") == {}
    assert (result.diagnostic or {}).get("below_reporting_threshold_omissions") == {}


def test_inactive_metal_consumer_status_suppresses_builtin_fallback(
    vapor_pressure_data,
):
    data = copy.deepcopy(vapor_pressure_data)
    data["metals"]["Si"]["consumer_status"] = "inactive"
    provider = BuiltinVaporPressureProvider(data)
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"SiO2": 10.0}},
        species_formula_registry={},
    )
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=view,
        temperature_C=1700.0,
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={"pO2_bar": 1e-9},
    )

    inactive_result = provider.dispatch(request)
    inactive_vp = dict(
        (inactive_result.diagnostic or {}).get("vapor_pressures_Pa") or {}
    )
    assert "SiO" in inactive_vp
    assert "Si" not in inactive_vp

    data["metals"]["Si"].pop("consumer_status", None)
    active_result = BuiltinVaporPressureProvider(data).dispatch(request)
    active_vp = dict(
        (active_result.diagnostic or {}).get("vapor_pressures_Pa") or {}
    )
    assert active_vp.get("Si", 0.0) > 1e-15


# ---------------------------------------------------------------------------
# 8. Fail-closed on an unregistered species in process.cleaned_melt
# ---------------------------------------------------------------------------


def test_vapor_pressure_provider_raises_on_unregistered_species_in_view(
    vapor_pressure_data,
):
    """An unresolvable species in ``process.cleaned_melt`` must raise.

    The legacy provider used to ``continue`` past species whose formula
    could not be resolved, silently biasing the activity proxy by
    dropping their mass from ``total_kg``. The fail-closed behaviour
    aligns the provider with :meth:`PyrolysisSimulator._load_ledger_account`,
    which already raises :class:`AccountingError` on the same condition
    at Stage 0. Both paths into the ledger now have the same surface.
    """

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    # registry is intentionally empty so even SiO2 has no resolvable
    # formula -- the provider must reject the view, not silently drop
    # the unknown species and emit an activity-biased result.
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"SiO2": 10.0, "UNOBTAINIUM": 1.0}},
        species_formula_registry={},
    )
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=view,
        temperature_C=1500.0,  # Above the 400 K early-exit
        pressure_bar=1e-6,
        fO2_log=None,
        control_inputs={"pO2_bar": 1e-9},
    )

    with pytest.raises(AccountingError):
        provider.dispatch(request)
_REVIEWED_ADDITIVE_CARRIERS = {
    "Al2",
    "Al2O2",
    "Al2O3_gas",
    "AlO2",
    "Ca2",
    "CrO",
    "CrO2",
    "TiO",
    "TiO2_gas",
    "CaO_gas",
    "AlO",
    "Al2O",
    "CrO3",
    "FeO_association_gas",
    "PO",
    "PO2",
    "P2",
    "P4",
    "P4O6",
    "P4O10",
    # 2026-08-05 MC-4b: exact gas-exchange compositions on the landed
    # K/Mg/Na/Si standard-reaction rows.  (P2O5 phase transfer was dropped
    # again by the 2026-08-05 b-133 adjudication: the P2O5_gas tombstone
    # is RESTORED, so P2O5_gas is not an additive carrier.)
    "K2",
    "K2O_gas",
    "Mg2",
    "MgO_gas",
    "MnO_gas",
    "Na2",
    "Na2O_gas",
    "NiO_gas",
    "Si",
    "Si2",
    "Si3",
    "SiO2_gas",
}


@pytest.mark.parametrize('temperature_K', [650., 700.])
def test_cold_mg_source_continues_with_original_source_band_notice(vapor_pressure_data, temperature_K):
    result = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(_mg_vapor_request_at_T_K(temperature_K))
    assert result.status == 'ok'
    notice = result.diagnostic['extrapolated_beyond_valid_range_K']['Mg']
    assert notice['computed_pressure_Pa'] > 0
    assert notice['computed_pressure_Pa'] == result.diagnostic['below_reporting_threshold_omissions']['Mg']['computed_pressure_Pa']
    assert 'metal_vapor_pressure_out_of_source_certified_range' in notice['reason']
    assert notice['authority_level'] == 'extrapolated'
    assert notice['certified_band']['temperature_K'] == (701., 1361.)


def test_cold_mg_invalid_fit_still_refuses(vapor_pressure_data):
    import copy
    payload = copy.deepcopy(vapor_pressure_data)
    payload['metals']['Mg']['pure_component_antoine']['B'] = 'invalid'
    with pytest.raises(VaporPressureComputationError):
        BuiltinVaporPressureProvider(payload).dispatch(_mg_vapor_request_at_T_K(650.))


def test_legacy_cold_mg_preserves_flagged_subthreshold_value(vapor_pressure_data):
    result = _LegacyInternalAnalyticalModel(vapor_pressure_data, melt=_MgOnlyMelt(650.))._internal_analytical_equilibrium()
    notice = result.diagnostics['extrapolated_beyond_valid_range_K']['Mg']
    assert notice['computed_pressure_Pa'] > 0
    assert 'metal_vapor_pressure_out_of_source_certified_range' in notice['reason']
    assert notice['authority_level'] == 'extrapolated'


@pytest.mark.parametrize("temperature_K", [1000., 2500.])
def test_uncompiled_oxide_fit_continues_on_both_sides_with_notice(temperature_K):
    row = {"antoine": {"A": 10., "B": 10000., "C": 0.},
           "valid_range_K": [1400., 2273.15]}
    provider = BuiltinVaporPressureProvider({"metals": {}, "oxide_vapors": {"SiO": row}})
    provider._vapour_rail_catalog = None
    result = provider.dispatch(_request_for_oxide_at_T_K("SiO2", temperature_K))
    assert result.diagnostic["vapor_pressures_Pa"]["SiO"] > 0
    notice = result.diagnostic["extrapolated_beyond_valid_range_K"]["SiO"]
    assert notice["reason"] == "oxide_vapor_pressure_out_of_validated_range"
    assert notice["authority_level"] == "extrapolated"
    assert notice["certified_band"] == {"temperature_K": (1400., 2273.15)}


def test_uncompiled_oxide_continuation_keeps_invalid_coefficient_refusal():
    row = {"antoine": {"A": 10., "B": "invalid", "C": 0.},
           "valid_range_K": [1400., 2273.15]}
    provider = BuiltinVaporPressureProvider({"metals": {}, "oxide_vapors": {"SiO": row}})
    provider._vapour_rail_catalog = None
    with pytest.raises(VaporPressureComputationError):
        provider.dispatch(_request_for_oxide_at_T_K("SiO2", 1000.))


@pytest.mark.parametrize("species", ["K", "SiO"])
def test_provider_oxygen_reference_admission_order(
    vapor_pressure_data, monkeypatch, species
):
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    monkeypatch.setattr(vapor_pressure_module, "_high_t_activity_for_parent", _half_activity)
    section = "metals" if species == "K" else "oxide_vapors"
    row = copy.deepcopy(vapor_pressure_legacy_view(vapor_pressure_data)[section][species])
    row["pO2_reference_bar"] = math.inf
    if species == "K":
        # The standard reaction admits the oxygen channel before 0.5 ** -2000.
        row["fit_target"] = "standard_reaction_term"
        row["antoine"] = {"A": 2.0, "B": 0.0, "C": 0.0}
        row["oxide_activity_exponent"] = -2000.0
        row["pO2_exponent"] = -1.0
    else:
        # The legacy square root still consumes a validated channel.
        row.pop("pO2_exponent", None)
    data = {"metals": {}, "oxide_vapors": {}}
    data[section][species] = row
    with pytest.raises(ValueError) as error:
        BuiltinVaporPressureProvider(data).dispatch(
            _request_for_oxide_at_T_K(row["parent_oxide"], 1800.0)
        )
    assert type(error.value) is ValueError
    assert str(error.value) == "pO2_reference_bar must be finite and positive; got inf"


@pytest.mark.parametrize("oxygen", [0.0, -1.0, math.inf, math.nan])
def test_equilibrium_sio_retains_ellingham_oxygen_refusal(oxygen, monkeypatch):
    from simulator import equilibrium

    monkeypatch.setattr(equilibrium, "melt_oxide_activity", _half_activity)
    row = {"parent_oxide": "SiO2", "antoine": {"A": 2.0, "B": 0.0, "C": 0.0}}
    model = _LegacyInternalAnalyticalModel(
        {"metals": {}, "oxide_vapors": {"SiO": row}},
        melt=_SingleOxideMelt("SiO2", temperature_K=1800.0),
    )
    monkeypatch.setattr(model, "_commanded_pO2_bar", lambda: oxygen)
    with pytest.raises(ellingham_graph.EllinghamPressureRefusal) as error:
        model._internal_analytical_equilibrium()
    assert type(error.value) is ellingham_graph.EllinghamPressureRefusal
    assert str(error.value) == f"pO2_bar must be finite and positive; got {oxygen!r}"


def test_equilibrium_complex_oxygen_product_retains_field_and_value(monkeypatch):
    from simulator import equilibrium

    def unit_activity(*args, **kwargs):
        return replace(_half_activity(*args, **kwargs), activity=1.0)

    monkeypatch.setattr(equilibrium, "melt_oxide_activity", unit_activity)
    row = {
        "parent_oxide": "CaO",
        "antoine": {"A": 300.0, "B": 0.0, "C": 0.0},
        "pO2_exponent": "0.5",
        "pO2_reference_bar": 1e-300,
    }
    model = _LegacyInternalAnalyticalModel(
        {"metals": {}, "oxide_vapors": {"CaO": row}},
        melt=_SingleOxideMelt("CaO", temperature_K=1800.0),
    )
    monkeypatch.setattr(model, "_commanded_pO2_bar", lambda: -1.0)
    with pytest.raises(vapor_pressure_module.VaporPressureComputationError) as error:
        model._internal_analytical_equilibrium()
    assert type(error.value) is vapor_pressure_module.VaporPressureComputationError
    assert str(error.value) == (
        "vapor_pressure_nonfinite: species=CaO field=P_sat_pO2 "
        "value=(6.123233995736767e+298+infj)"
    )


def test_compiled_zero_power_preserves_transport_notice(vapor_pressure_data):
    from simulator.chemistry.openvapour import evaluate_gas_row_Pa

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    row = provider._vapour_rail_catalog.evaluator_for("CaO_gas")
    assert row.oxygen_fugacity_channel is None
    temperature = sum(row.valid_temperature_K) / 2
    oxygen = 1e-300
    with pytest.warns(UserWarning, match="Physical pO2 evaluation notice") as expected:
        row.evaluate(temperature, source_activity=1.0, pO2_bar=oxygen)
    with pytest.warns(UserWarning, match="Physical pO2 evaluation notice") as actual:
        evaluate_gas_row_Pa(
            row,
            temperature,
            activity_callback=lambda: 1.0,
            oxygen_channels_bar={"transport_headspace": oxygen, "intrinsic_melt": 1.0},
            reference_pressure_kind="compiled_catalog",
            activity_factor_activity=1.0,
        )
    assert [str(item.message) for item in actual] == [str(item.message) for item in expected]


def test_feo_association_publishes_diagnostic_admission(vapor_pressure_data):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(_request_for_oxide_at_T_K("FeO", 1873.15))
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]
    assert provenance["FeO_association_gas"]["diagnostic_admission_notice"]


def test_all_compiled_notices_reach_provenance(vapor_pressure_data, monkeypatch):
    from simulator.vapour_rail.catalog import CompiledPressureEvaluator
    from simulator.vapour_rail.instrumentation import public_carrier_notices

    evaluate = CompiledPressureEvaluator.evaluate
    expected = {}

    def with_notices(self, *args, **kwargs):
        evaluation = evaluate(self, *args, **kwargs)
        if self.species_id == "FeO_association_gas":
            # Notice names are open-ended. Exercise both shapes alongside
            # every notice the real evaluator supplies at the live point.
            object.__setattr__(evaluation, "future_notice", {"reason": "new"})
            object.__setattr__(evaluation, "future_notices", [{"reason": "another"}])
            object.__setattr__(evaluation, "extrapolation_notice", {"reason": "first"})
            object.__setattr__(evaluation, "extrapolation_notices", [{"reason": "second"}])
            expected.update(public_carrier_notices(evaluation))
        return evaluation

    monkeypatch.setattr(CompiledPressureEvaluator, "evaluate", with_notices)
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    result = provider.dispatch(_request_for_oxide_at_T_K("FeO", 1873.15))
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["FeO_association_gas"]
    published = public_carrier_notices(provenance)
    assert expected
    for key, items in expected.items():
        for item in items:
            assert item in published[key]
